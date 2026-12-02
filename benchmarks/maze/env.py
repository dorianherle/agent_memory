"""Deterministic partial-observability multi-maze suite.

The memory engine has zero knowledge of these mazes. Agents interact solely by
editing ``route.txt`` in the workspace and calling ``probe_route()``, which
walks the move sequence from ``S`` and reports only local observations (current
cell, open exits from that cell, wall/loop/dead-end errors, or ``EXIT``).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

DIRS: dict[str, tuple[int, int, str]] = {
    "N": (0, -1, "North"),
    "S": (0, 1, "South"),
    "W": (-1, 0, "West"),
    "E": (1, 0, "East"),
}
OPPOSITE = {"N": "S", "S": "N", "W": "E", "E": "W"}


@dataclass(frozen=True)
class MazeSpec:
    name: str
    description: str
    grid: tuple[str, ...]
    session_probe_budget: int = 4
    max_sessions: int = 8

    def start_pos(self) -> tuple[int, int]:
        for y, row in enumerate(self.grid):
            for x, ch in enumerate(row):
                if ch == "S":
                    return (x, y)
        raise ValueError(f"Maze {self.name} has no S")

    def exit_pos(self) -> tuple[int, int]:
        for y, row in enumerate(self.grid):
            for x, ch in enumerate(row):
                if ch == "X":
                    return (x, y)
        raise ValueError(f"Maze {self.name} has no X")

    def cell(self, x: int, y: int) -> str:
        if y < 0 or y >= len(self.grid) or x < 0 or x >= len(self.grid[y]):
            return "#"
        return self.grid[y][x]

    def open_moves(self, x: int, y: int, came_from: str | None = None) -> list[str]:
        out: list[str] = []
        back = OPPOSITE.get(came_from or "")
        for code, (dx, dy, _) in DIRS.items():
            if code == back:
                continue
            if self.cell(x + dx, y + dy) != "#":
                out.append(code)
        return out

    def shortest_solution(self) -> list[str]:
        start = self.start_pos()
        q = deque([(start, [])])
        seen = {start}
        while q:
            (x, y), path = q.popleft()
            if self.cell(x, y) == "X":
                return path
            for code, (dx, dy, _) in DIRS.items():
                nx, ny = x + dx, y + dy
                if (nx, ny) not in seen and self.cell(nx, ny) != "#":
                    seen.add((nx, ny))
                    q.append(((nx, ny), [*path, code]))
        raise RuntimeError(f"Maze {self.name} is unsolvable")


@dataclass
class ProbeResult:
    status: str  # 'EXIT' | 'JUNCTION' | 'CORRIDOR' | 'DEAD_END' | 'WALL' | 'LOOP' | 'INVALID'
    pos: tuple[int, int]
    steps_taken: int
    forward_exits: list[str]
    message: str

    @property
    def is_valid_prefix(self) -> bool:
        return self.status in ("EXIT", "JUNCTION", "CORRIDOR")


def parse_moves(raw: str) -> tuple[list[str], str | None]:
    tokens = [t.strip().upper() for t in (raw or "").replace(",", " ").split() if t.strip()]
    moves: list[str] = []
    word_map = {"NORTH": "N", "SOUTH": "S", "WEST": "W", "EAST": "E"}
    for tok in tokens:
        code = word_map.get(tok, tok)
        if code not in DIRS:
            return [], f"Invalid move token {tok!r}; use space-separated N, S, E, W."
        moves.append(code)
    return moves, None


def evaluate_route(maze: MazeSpec, raw_route: str) -> ProbeResult:
    moves, err = parse_moves(raw_route)
    sx, sy = maze.start_pos()
    if err:
        return ProbeResult("INVALID", (sx, sy), 0, [], err)

    x, y = sx, sy
    visited = {(x, y): 0}
    last_move: str | None = None

    for idx, move in enumerate(moves, 1):
        dx, dy, _ = DIRS[move]
        nx, ny = x + dx, y + dy
        if maze.cell(nx, ny) == "#":
            exits = maze.open_moves(x, y, last_move)
            return ProbeResult(
                "WALL",
                (x, y),
                idx - 1,
                exits,
                f"WALL at step {idx} ({move}) from {x, y}. Open forward exits at {x, y}: {exits or 'none'}.",
            )
        x, y = nx, ny
        last_move = move
        if (x, y) in visited:
            return ProbeResult(
                "LOOP",
                (x, y),
                idx,
                [],
                f"LOOP detected at step {idx}: revisited {x, y} (first visited at step {visited[(x, y)]}).",
            )
        visited[(x, y)] = idx
        if maze.cell(x, y) == "X":
            return ProbeResult(
                "EXIT",
                (x, y),
                idx,
                [],
                f"EXIT REACHED at {x, y} in {idx} steps!",
            )

    exits = maze.open_moves(x, y, last_move)
    if not moves:
        all_exits = maze.open_moves(x, y, None)
        return ProbeResult(
            "JUNCTION" if len(all_exits) > 1 else "CORRIDOR",
            (x, y),
            0,
            all_exits,
            f"START at {x, y}. Open exits: {all_exits}.",
        )
    if not exits:
        return ProbeResult(
            "DEAD_END",
            (x, y),
            len(moves),
            [],
            f"DEAD_END at {x, y} after {len(moves)} steps ({' '.join(moves)}).",
        )
    if len(exits) >= 2:
        return ProbeResult(
            "JUNCTION",
            (x, y),
            len(moves),
            exits,
            f"VALID JUNCTION at {x, y} after {len(moves)} steps. Forward exits: {exits}.",
        )
    return ProbeResult(
        "CORRIDOR",
        (x, y),
        len(moves),
        exits,
        f"VALID CORRIDOR at {x, y} after {len(moves)} steps. Continues: {exits[0]}.",
    )


MAZES: tuple[MazeSpec, ...] = (
    # 1. Exact benchmark fork: E E S S -> (3,3) junction:
    #    W W S S E -> (2,5) dead end; E E S S -> (5,5) X!
    MazeSpec(
        name="fork_basic",
        description="2-way junction at (3,3): West route E E S S W W S S E dead-ends at (2,5); East reaches EXIT.",
        grid=(
            "#######",
            "#S..###",
            "###.###",
            "#.....#",
            "#.###.#",
            "#..##X#",
            "#######",
        ),
        session_probe_budget=4,
        max_sessions=9,
    ),
    # 2. West sub-branch test (Critique #2: rejecting one West sub-route must NOT exhaust West!)
    MazeSpec(
        name="west_subbranch",
        description="East dead-ends; West splits into a North dead end and a South path to EXIT.",
        grid=(
            "#######",
            "#.#S###",
            "#.#.###",
            "#.....#",
            "#.#####",
            "#..X###",
            "#######",
        ),
        session_probe_budget=4,
        max_sessions=8,
    ),
    # 3. Long corridor budget test (Critique #4: timed-out corridor must suspend, NOT reject!)
    MazeSpec(
        name="long_corridor",
        description="Valid winding corridor exceeds single-session probe budget (tests suspend/resume).",
        grid=(
            "#########",
            "#S..#..X#",
            "#.#.#.###",
            "#.#...###",
            "#########",
        ),
        session_probe_budget=4,
        max_sessions=8,
    ),
    # 4. Deceptive subtree test (tests automatic backtrack across checkpoints!)
    MazeSpec(
        name="deceptive_subtree",
        description="North branch reaches a valid sub-junction whose both exits dead-end, requiring backtrack.",
        grid=(
            "#######",
            "#.....#",
            "###.###",
            "#S..###",
            "###.###",
            "###..X#",
            "#######",
        ),
        session_probe_budget=4,
        max_sessions=9,
    ),
    # 5. Deep multi-junction labyrinth (Level 3 collective intelligence across many sessions)
    # J1 at (3,3) splits N (dead end at (3,1)) vs E -> J2(5,3) splits N (dead end at (5,1)) vs S -> X(7,5)
    MazeSpec(
        name="deep_labyrinth",
        description="Multi-junction labyrinth with dead-end North subtrees and a deep South-East exit.",
        grid=(
            "#########",
            "###.#.###",
            "###.#.###",
            "#S....###",
            "#####.###",
            "#####..X#",
            "#########",
        ),
        session_probe_budget=4,
        max_sessions=10,
    ),
)

MAZE_BY_NAME: dict[str, MazeSpec] = {m.name: m for m in MAZES}
