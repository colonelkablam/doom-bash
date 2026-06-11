#!/usr/bin/env python3
"""
Terminal raycaster -- walk around an editable map in fake-3D.

This is the WOLFENSTEIN/DOOM trick (raycasting), not raytracing: a 2D
grid of walls, one ray fired per screen COLUMN, each wall drawn taller
the closer it is. It runs on the exact no-flicker idea from the start
of all this -- build the whole frame as text, then blit it once.

Architecture, kept the same way as the snake game so it transfers:

    MODEL   World          -- the map + player position. No curses.
    RENDER  render_frame    -- pure Python: world -> a list of text rows.
                              NO curses in here, so it is testable and
                              is exactly what you'd send over a socket
                              later for multiplayer.
    VIEW    run             -- curses: blit the rows, read input, repeat.

The map lives in an EXTERNAL FILE (default: level1.map) so you can edit
levels without touching code.

Run it:
    python3 raycaster.py [mapfile]          # play (needs a real terminal)
    python3 raycaster.py --frame [mapfile]  # print one frame as text & exit
                                            # (handy for debugging, no TTY needed)

Controls:  W/S move, A/D strafe, <- -> turn, M minimap, Q/Esc quit.
"""

import sys
import math
import curses
import locale

locale.setlocale(locale.LC_ALL, "")   # let curses emit Unicode block chars

FOV = 0.66            # camera-plane half-width; ~66deg field of view
MOVE_SPEED = 0.12     # cells per frame
ROT_SPEED = 0.09      # radians per frame
MAX_DDA_STEPS = 64    # ray giving up distance (also guards unsealed maps)
FLOOR_CHARS = {".", " "}

# Distance shading ramp: dense -> sparse. Index by how far the wall is.
GRAD = ["█", "▓", "▒", "░", "·", " "]
# ASCII fallback if your terminal mangles the blocks -- swap GRAD = GRAD_ASCII:
GRAD_ASCII = ["#", "%", "*", ":", ".", " "]

FACINGS = {">": (1, 0), "<": (-1, 0), "^": (0, -1), "v": (0, 1), "@": (1, 0)}


# --------------------------------------------------------------------------
# MODEL
# --------------------------------------------------------------------------
class World:
    def __init__(self, grid, px, py, dirx, diry):
        self.grid = grid
        self.h = len(grid)
        self.w = len(grid[0]) if grid else 0
        self.px, self.py = px, py
        self.dirx, self.diry = dirx, diry
        # Camera plane is perpendicular to the direction, scaled to the FOV.
        self.planex, self.planey = -diry * FOV, dirx * FOV

    def is_wall(self, mx, my):
        if my < 0 or my >= self.h or mx < 0 or mx >= self.w:
            return True   # out of bounds counts as wall: rays terminate
        return self.grid[my][mx] not in FLOOR_CHARS

    def rotate(self, a):
        # y points down (screen/grid coords), so +a turns clockwise on screen.
        cos, sin = math.cos(a), math.sin(a)
        self.dirx, self.diry = (self.dirx * cos - self.diry * sin,
                                self.dirx * sin + self.diry * cos)
        self.planex, self.planey = (self.planex * cos - self.planey * sin,
                                    self.planex * sin + self.planey * cos)

    def try_move(self, dx, dy):
        # Move on each axis independently so you slide along walls instead
        # of sticking. A small margin keeps you from clipping into a wall.
        m = 0.15
        nx = self.px + dx
        if not self.is_wall(int(nx + math.copysign(m, dx)), int(self.py)):
            self.px = nx
        ny = self.py + dy
        if not self.is_wall(int(self.px), int(ny + math.copysign(m, dy))):
            self.py = ny


def load_map(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n").rstrip("\r")
            if line.startswith(";"):
                continue
            rows.append(line)
    while rows and rows[-1].strip() == "":
        rows.pop()
    if not rows:
        raise ValueError("Map is empty.")

    width = max(len(r) for r in rows)
    rows = [r.ljust(width, "#") for r in rows]   # pad ragged lines with wall

    px = py = None
    dirx, diry = 1.0, 0.0
    grid = []
    for y, row in enumerate(rows):
        chars = list(row)
        for x, c in enumerate(chars):
            if c in FACINGS:
                px, py = x + 0.5, y + 0.5
                dirx, diry = FACINGS[c]
                chars[x] = "."          # spawn cell becomes floor
        grid.append("".join(chars))

    if px is None:   # no spawn marker: drop the player on the first floor cell
        for y, row in enumerate(grid):
            for x, c in enumerate(row):
                if c in FLOOR_CHARS:
                    px, py = x + 0.5, y + 0.5
                    break
            if px is not None:
                break
    if px is None:
        raise ValueError("Map has no floor to spawn on.")

    return World(grid, px, py, float(dirx), float(diry))


# --------------------------------------------------------------------------
# RENDER  (pure -- no curses, so it is testable and network-ready)
# --------------------------------------------------------------------------
def shade(perp, side):
    if perp < 1.5:   i = 0
    elif perp < 3:   i = 1
    elif perp < 6:   i = 2
    elif perp < 10:  i = 3
    elif perp < 16:  i = 4
    else:            i = 5
    if side == 1:                 # walls hit on a Y-grid-line: one shade
        i = min(i + 1, len(GRAD) - 1)   # lighter, so corners read as edges
    return GRAD[i]


def render_frame(world, W, H):
    """Return H strings of width W: the whole view, ready to blit."""
    horizon = H // 2
    rows = [[" "] * W for _ in range(H)]   # ceiling defaults to blank

    for x in range(W):
        camera = 2 * x / W - 1
        rx = world.dirx + world.planex * camera
        ry = world.diry + world.planey * camera

        mx, my = int(world.px), int(world.py)
        ddx = abs(1 / rx) if rx else math.inf
        ddy = abs(1 / ry) if ry else math.inf

        if rx < 0:
            stepx, sdx = -1, (world.px - mx) * ddx
        else:
            stepx, sdx = 1, (mx + 1 - world.px) * ddx
        if ry < 0:
            stepy, sdy = -1, (world.py - my) * ddy
        else:
            stepy, sdy = 1, (my + 1 - world.py) * ddy

        # DDA: step grid line to grid line until we hit a wall.
        side = 0
        for _ in range(MAX_DDA_STEPS):
            if sdx < sdy:
                sdx += ddx; mx += stepx; side = 0
            else:
                sdy += ddy; my += stepy; side = 1
            if world.is_wall(mx, my):
                break

        perp = (sdx - ddx) if side == 0 else (sdy - ddy)
        if perp <= 0:
            perp = 1e-6

        line_h = int(H / perp)
        start = max(0, horizon - line_h // 2)
        end = min(H - 1, horizon + line_h // 2)

        ch = shade(perp, side)
        for y in range(start, end + 1):
            rows[y][x] = ch
        for y in range(end + 1, H):     # floor: simple texture by depth
            rows[y][x] = "." if (y - horizon) % 3 else ":"

    return ["".join(r) for r in rows]


# --------------------------------------------------------------------------
# VIEW  (curses)
# --------------------------------------------------------------------------
def overlay_minimap(stdscr, world):
    arrow = ">" if abs(world.dirx) >= abs(world.diry) and world.dirx > 0 else \
            "<" if abs(world.dirx) >= abs(world.diry) else \
            "v" if world.diry > 0 else "^"
    for y, row in enumerate(world.grid):
        cells = []
        for x, c in enumerate(row):
            if int(world.px) == x and int(world.py) == y:
                cells.append(arrow)
            else:
                cells.append("#" if c not in FLOOR_CHARS else " ")
        try:
            stdscr.addstr(y, 0, "".join(cells), curses.A_REVERSE)
        except curses.error:
            pass


def run(stdscr):
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(40)                 # ~25 fps; also the input poll interval
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_GREEN, -1)   # retro phosphor look
    view_attr = curses.color_pair(1)

    world = load_map(run.map_path)
    show_map = False

    while True:
        sh, sw = stdscr.getmaxyx()
        if sh < 5 or sw < 10:
            stdscr.erase()
            stdscr.addstr(0, 0, "Terminal too small.")
            stdscr.refresh()
            stdscr.getch()
            continue

        key = stdscr.getch()
        if key in (ord("q"), 27):              # q or Esc
            break
        elif key in (ord("w"), curses.KEY_UP):
            world.try_move(world.dirx * MOVE_SPEED, world.diry * MOVE_SPEED)
        elif key in (ord("s"), curses.KEY_DOWN):
            world.try_move(-world.dirx * MOVE_SPEED, -world.diry * MOVE_SPEED)
        elif key == ord("a"):                  # strafe left
            world.try_move(world.diry * MOVE_SPEED, -world.dirx * MOVE_SPEED)
        elif key == ord("d"):                  # strafe right
            world.try_move(-world.diry * MOVE_SPEED, world.dirx * MOVE_SPEED)
        elif key == curses.KEY_LEFT:
            world.rotate(-ROT_SPEED)
        elif key == curses.KEY_RIGHT:
            world.rotate(ROT_SPEED)
        elif key == ord("m"):
            show_map = not show_map

        # The 3D view fills all rows but the last, which holds a HUD line.
        view_h, view_w = sh - 1, sw
        frame = render_frame(world, view_w, view_h)

        stdscr.erase()
        for y, line in enumerate(frame):
            stdscr.addstr(y, 0, line, view_attr)
        if show_map:
            overlay_minimap(stdscr, world)
        hud = f" x={world.px:4.1f} y={world.py:4.1f}  WASD move  <- -> turn  M map  Q quit "
        stdscr.addstr(sh - 1, 0, hud[:sw - 1], curses.A_BOLD)
        stdscr.refresh()


def main():
    args = [a for a in sys.argv[1:]]
    frame_mode = "--frame" in args
    args = [a for a in args if a != "--frame"]
    map_path = args[0] if args else "level1.map"

    if frame_mode:
        # Render one frame to stdout as plain text -- no terminal needed.
        world = load_map(map_path)
        for line in render_frame(world, 80, 24):
            print(line)
        print(f"spawn x={world.px:.1f} y={world.py:.1f} "
              f"dir=({world.dirx:.0f},{world.diry:.0f})  "
              f"map {world.w}x{world.h}")
        return

    run.map_path = map_path
    curses.wrapper(run)


if __name__ == "__main__":
    main()
