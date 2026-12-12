#!/usr/bin/env python3
"""Demo AI-vs-AI duel: greedy-effectiveness policy (seat A) vs random (seat B).

Usage:
    FIRERED_ROM=/path/to/FireRed.gba python scripts/duel_demo.py [template_state]

Requires a battle-template savestate in runtime/states/<template_state>.state
(a state captured during a battle intro, e.g. the rival battle in Oak's lab).
Set ARENA_DEBUG=1 for mediator tracing on stderr.
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from firered_mcp.arena import DuelArena
from firered_mcp.emulator import Emulator


def greedy_policy(state: dict) -> dict:
    own_types = set(state["you"]["types"])
    best, best_score = None, -1.0
    for i, mv in enumerate(state["you"]["moves"]):
        if not mv["id"] or mv["pp"] <= 0:
            continue
        score = mv["effectiveness_vs_foe"] * mv["power"]
        # STAB proxy: move type in own types (names compared case-insensitively)
        if any(t.lower() == _move_type_name(mv["id"]).lower() for t in own_types):
            score *= 1.5
        if score > best_score:
            best, best_score = i, score
    return {"type": "move", "index": best if best is not None else 0}


def _move_type_name(move_id: int) -> str:
    from firered_mcp.data import MOVE_INFO, TYPE_NAMES
    return TYPE_NAMES.get(MOVE_INFO.get(move_id, {}).get("type", 0), "")


def random_policy(rng: random.Random):
    def pick(state: dict) -> dict:
        legal = [i for i, m in enumerate(state["you"]["moves"]) if m["id"] and m["pp"] > 0]
        return {"type": "move", "index": rng.choice(legal)}
    return pick


def main() -> int:
    # mGBA's C logger writes to stdout; park fd 1 and print via a dup.
    real_stdout = os.dup(1)
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    sys.stdout = os.fdopen(real_stdout, "w", buffering=1)
    template = sys.argv[1] if len(sys.argv) > 1 else "duel-template"
    rom = os.environ.get("FIRERED_ROM")
    if not rom:
        print("set FIRERED_ROM to your FireRed ROM", file=sys.stderr)
        return 2
    runtime = os.environ.get("FIRERED_RUNTIME", "runtime")
    emu = Emulator(rom, runtime, autoload_save=False)
    arena = DuelArena(emu, template)

    team_a = [{"species": "Charmander", "level": 10, "moves": ["Scratch", "Ember", "Growl"]}]
    team_b = [{"species": "Squirtle", "level": 10, "moves": ["Tackle", "Water Gun", "Tail Whip"]}]
    arena.setup(team_a, team_b)
    print("=== Duel: A=Charmander (greedy) vs B=Squirtle (random) ===")

    rng = random.Random(42)
    policies = {"A": greedy_policy, "B": random_policy(rng)}
    for _ in range(30):
        if arena.over:
            break
        states = {side: arena.state_for(side) for side in ("A", "B")}
        for side in ("A", "B"):
            arena.submit(side, policies[side](states[side]))
        result = arena.resolve_turn()
        sa, sb = arena.state_for("A"), arena.state_for("B")
        print(f"-- turn {result['turn']}: A {sa['you']['hp']}/{sa['you']['max_hp']} HP | "
              f"B {sb['you']['hp']}/{sb['you']['max_hp']} HP")
        for line in result["transcript"]:
            print(f"   {line.replace(chr(10), ' / ')}")
        if result["over"]:
            break

    print(f"=== over: winner={arena.winner} turns={arena.turn} ===")
    print("screenshot:", emu.screenshot())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
