#!/usr/bin/env python3
"""
High-resolution terminal raycaster -- truecolor, half-block pixels.

Same world and same raycasting math as raycaster.py (imported, not copied),
but a completely new RENDER + VIEW layer that trades curses for raw ANSI to
get two upgrades:

  1. HALF-BLOCK PIXELS.  Each character cell is the glyph U+2580 '▀'.
     Its FOREGROUND color paints the top half, its BACKGROUND color paints
     the bottom half -- so one cell is TWO vertically-stacked pixels. That
     doubles vertical resolution for free.

  2. 24-BIT COLOR.  Instead of an ASCII shading ramp (█▓▒░), walls are real
     RGB, dimmed smoothly by distance, with sky and floor gradients. Walls
     are also tinted by their map character, so '1'..'4' give colored walls.

This is the no-flicker idea from the very start of all this, now doing real
work: enter the alternate screen buffer, hide the cursor, and every frame
jump the cursor home and write the entire screen in ONE string. No clear,
no tearing. The terminal teardown (restore cursor, leave alt buffer, restore
keyboard mode) is the cleanup curses.wrapper used to do for us -- here it's
explicit, in a finally block.

Run it (Linux/macOS terminal; on Windows use WSL):
    python3 raycaster_hires.py [mapfile]
    python3 raycaster_hires.py --selftest [mapfile]   # headless pipeline check

Controls:  W/S move, A/D strafe, <- -> turn, Q/Esc quit.
"""

import os
import sys
import select

# Reuse the MODEL + math unchanged. Importing is safe: raycaster.py only
# touches curses inside its own __main__ path.
from raycaster import (World, load_map, FOV,
                       MOVE_SPEED, ROT_SPEED, MAX_DDA_STEPS, FLOOR_CHARS)

FRAME_DT = 0.033          # ~30 fps target; also the input poll interval

# Wall base colors keyed by map character. Edit your .map with 1..4 for
# colored walls; anything else uses DEFAULT_WALL.
WALL_RGB = {
    "#": (175, 178, 188),
    "1": (208, 78, 70),
    "2": (74, 188, 96),
    "3": (84, 124, 214),
    "4": (214, 188, 74),
}
DEFAULT_WALL = (160, 162, 172)


def _lerp(a, b, t):
    return (int(a[0] + (b[0] - a[0]) * t),
            int(a[1] + (b[1] - a[1]) * t),
            int(a[2] + (b[2] - a[2]) * t))


# --------------------------------------------------------------------------
# RENDER  (pure: world -> grid of RGB pixels; no I/O, network-ready)
# --------------------------------------------------------------------------
def render_pixels(world, cols, rows_px):
    """Return rows_px rows of `cols` (r,g,b) pixels. One ray per column."""
    horizon = rows_px // 2

    # Sky and floor gradients depend only on the row, so precompute them.
    bg = []
    for y in range(rows_px):
        if y < horizon:                              # ceiling: dark -> dusk
            bg.append(_lerp((10, 10, 16), (34, 34, 48), y / max(1, horizon)))
        else:                                        # floor: far -> near
            t = (y - horizon) / max(1, rows_px - horizon)
            bg.append(_lerp((44, 40, 34), (96, 90, 80), t))

    px = [[bg[y]] * cols for y in range(rows_px)]

    for x in range(cols):
        camera = 2 * x / cols - 1
        rx = world.dirx + world.planex * camera
        ry = world.diry + world.planey * camera

        mx, my = int(world.px), int(world.py)
        ddx = abs(1 / rx) if rx else float("inf")
        ddy = abs(1 / ry) if ry else float("inf")
        if rx < 0:
            stepx, sdx = -1, (world.px - mx) * ddx
        else:
            stepx, sdx = 1, (mx + 1 - world.px) * ddx
        if ry < 0:
            stepy, sdy = -1, (world.py - my) * ddy
        else:
            stepy, sdy = 1, (my + 1 - world.py) * ddy

        side = 0
        hit = False
        for _ in range(MAX_DDA_STEPS):
            if sdx < sdy:
                sdx += ddx; mx += stepx; side = 0
            else:
                sdy += ddy; my += stepy; side = 1
            if world.is_wall(mx, my):
                hit = True
                break
        if not hit:
            continue

        perp = (sdx - ddx) if side == 0 else (sdy - ddy)
        if perp <= 0:
            perp = 1e-6

        # Which wall char did we hit? -> its color.
        if 0 <= my < world.h and 0 <= mx < world.w:
            cell = world.grid[my][mx]
        else:
            cell = "#"
        base = WALL_RGB.get(cell, DEFAULT_WALL)

        # Smooth distance falloff; darken Y-side walls so corners read.
        f = max(0.12, min(1.0, 2.2 / (perp + 0.6)))
        if side == 1:
            f *= 0.65
        color = (int(base[0] * f), int(base[1] * f), int(base[2] * f))

        line_h = int(rows_px / perp)
        start = max(0, horizon - line_h // 2)
        end = min(rows_px - 1, horizon + line_h // 2)
        for y in range(start, end + 1):
            px[y][x] = color

    return px


def frame_to_ansi(px, cols, rows_px):
    """Pack the pixel grid into one ANSI string using '▀' half-blocks.

    Top pixel -> foreground color, bottom pixel -> background color.
    A color escape is emitted only when the color pair changes, which
    keeps the per-frame byte count down.
    """
    out = ["\x1b[H"]                       # cursor home (overwrite in place)
    char_rows = rows_px // 2
    for cr in range(char_rows):
        top, bot = px[cr * 2], px[cr * 2 + 1]
        last = None
        line = []
        for c in range(cols):
            pair = (top[c], bot[c])
            if pair != last:
                t, b = pair
                line.append(f"\x1b[38;2;{t[0]};{t[1]};{t[2]}"
                            f";48;2;{b[0]};{b[1]};{b[2]}m")
                last = pair
            line.append("▀")
        line.append("\x1b[0m")
        out.append("".join(line))
        if cr < char_rows - 1:
            out.append("\r\n")
    return "".join(out)


# --------------------------------------------------------------------------
# VIEW  (raw ANSI terminal: setup, input, loop, teardown)
# --------------------------------------------------------------------------
def drain_input(fd):
    """Read every byte waiting on the terminal right now, non-blocking.

    Draining fully each frame is what lets two held keys register together
    (their auto-repeat streams interleave in the buffer) AND stops a backlog
    of repeat bytes from making you drift after you let go.
    """
    data = b""
    while select.select([fd], [], [], 0)[0]:
        chunk = os.read(fd, 1024)
        if not chunk:
            break
        data += chunk
    return data


def parse_actions(data):
    """Turn a buffer of key bytes into the SET of actions pressed this frame.

    A set, so holding a key (which floods the buffer with repeats) still
    counts as one step per frame -- movement speed stays independent of your
    keyboard's repeat rate. Two different keys -> two entries -> both apply.
    """
    actions = set()
    i, n = 0, len(data)
    while i < n:
        b = data[i]
        if b == 0x1b:                                  # ESC: arrow key or quit
            if data[i + 1:i + 2] == b"[" and i + 2 < n:
                actions.add({65: "fwd", 66: "back",
                             67: "right", 68: "left"}.get(data[i + 2]))
                i += 3
                continue
            if n == 1:                                 # a lone ESC means quit
                actions.add("quit")
            i += 1
            continue
        c = chr(b).lower()
        actions.add({"w": "fwd", "s": "back", "a": "strafe_left",
                     "d": "strafe_right", "q": "quit"}.get(c))
        i += 1
    actions.discard(None)
    return actions


def apply_actions(actions, world):
    """Apply all pressed actions this frame. Returns False to quit.

    Forward/back, strafe, and turn are independent, so they compose: hold
    W and Left to walk while turning, W and A for a diagonal, etc.
    """
    if "quit" in actions:
        return False
    fwd = ("fwd" in actions) - ("back" in actions)
    if fwd:
        world.try_move(world.dirx * MOVE_SPEED * fwd,
                       world.diry * MOVE_SPEED * fwd)
    strafe = ("strafe_right" in actions) - ("strafe_left" in actions)
    if strafe:                                   # right strafe = (-diry, dirx)
        world.try_move(-world.diry * MOVE_SPEED * strafe,
                       world.dirx * MOVE_SPEED * strafe)
    turn = ("right" in actions) - ("left" in actions)
    if turn:
        world.rotate(ROT_SPEED * turn)
    return True


def play(map_path):
    import termios, tty

    world = load_map(map_path)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    write = sys.stdout.write

    try:
        tty.setcbreak(fd)                  # non-canonical, no echo, Ctrl-C live
        write("\x1b[?1049h\x1b[?25l\x1b[2J")   # alt buffer, hide cursor, clear
        sys.stdout.flush()

        running = True
        while running:
            tcols, trows = os.get_terminal_size()
            cols = max(10, tcols)
            rows_px = max(4, (trows - 1) * 2)   # last text row reserved for HUD

            px = render_pixels(world, cols, rows_px)
            frame = frame_to_ansi(px, cols, rows_px)

            hud = (f" x={world.px:4.1f} y={world.py:4.1f}   "
                   f"WASD move  <- -> turn  Q quit ")
            frame += (f"\x1b[{trows};1H\x1b[0m{hud[:tcols - 1]}\x1b[K")

            write(frame)
            sys.stdout.flush()

            # Wait up to one frame for input (this also paces the loop), then
            # drain EVERYTHING buffered and apply all keys pressed together.
            if select.select([fd], [], [], FRAME_DT)[0]:
                running = apply_actions(parse_actions(drain_input(fd)), world)

    except KeyboardInterrupt:
        pass
    finally:
        # The teardown curses used to do for us, now explicit.
        write("\x1b[0m\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def selftest(map_path):
    """Headless check: render a frame from an open pose, verify the pipeline."""
    world = load_map(map_path)
    world.px, world.py = 11.5, 11.5
    world.dirx, world.diry = 0.0, -1.0
    world.planex, world.planey = FOV, 0.0
    world.rotate(0.5)

    cols, rows_px = 80, 46
    px = render_pixels(world, cols, rows_px)
    assert len(px) == rows_px and len(px[0]) == cols
    ansi = frame_to_ansi(px, cols, rows_px)
    distinct = {p for row in px for p in row}
    print(f"OK: {cols}x{rows_px} pixels, {len(distinct)} distinct colors, "
          f"{len(ansi)} bytes/frame")
    # Tiny ASCII proof the geometry is sane (brightness -> char).
    ramp = " .:-=+*#%@"
    for ry in range(0, rows_px, 4):
        line = []
        for cx in range(0, cols, 2):
            r, g, b = px[ry][cx]
            line.append(ramp[min(len(ramp) - 1, (r + g + b) // 3 * len(ramp) // 256)])
        print("".join(line))


def main():
    args = sys.argv[1:]
    selftest_mode = "--selftest" in args
    args = [a for a in args if a != "--selftest"]
    map_path = args[0] if args else "level1.map"
    if selftest_mode:
        selftest(map_path)
    else:
        play(map_path)


if __name__ == "__main__":
    main()
