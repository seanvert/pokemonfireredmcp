#!/usr/bin/env python3
"""Demo AI-vs-AI duel: greedy policy (seat A) vs random (seat B), 3v3
with switches and forced replacements.

Usage:
    FIRERED_ROM=/path/to/FireRed.gba python scripts/duel_demo.py [template_state]

Requires a battle-template savestate in runtime/states/<template_state>.state
(a state captured during a trainer battle intro). ARENA_DEBUG=1 for tracing.
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from firered_mcp.arena import DuelArena
from firered_mcp.data import MOVE_INFO, TYPE_NAMES
from firered_mcp.emulator import Emulator
from firered_mcp.gen3 import effectiveness


def _score(move: dict, own_types: list[str], foe_species: int) -> float:
    if not move["id"] or move["pp"] <= 0:
        return -1.0
    s = effectiveness(move["id"], foe_species) * MOVE_INFO.get(move["id"], {}).get("power", 0)
    mtype = TYPE_NAMES.get(MOVE_INFO.get(move["id"], {}).get("type", 0), "")
    if any(t.lower() == mtype.lower() for t in own_types):
        s *= 1.5  # STAB
    return s


def _best_bench_slot(state: dict) -> tuple[int | None, float]:
    foe_sp = state["foe_active"]["species_id"]
    best_slot, best = None, -1.0
    for b in state["bench"]:
        if not b["alive"] or b["is_active"]:
            continue
        from firered_mcp.data import SPECIES_STATS
        b_types = [TYPE_NAMES.get(t, "") for t in SPECIES_STATS[b["species_id"]]["types"]]
        for mv in b["moves"]:
            s = _score(mv, b_types, foe_sp)
            if s > best:
                best, best_slot = s, b["slot"]
    return best_slot, best


def greedy_policy(state: dict) -> dict:
    if state["phase"] == "replacement":
        slot, _ = _best_bench_slot(state)
        return {"type": "switch", "index": slot}
    if state["phase"] == "trainer_prompt":
        own_best = max((_score(m, state["you"]["types"], state["foe_active"]["species_id"])
                        for m in state["you"]["moves"]), default=0)
        slot, bench_best = _best_bench_slot(state)
        if slot is not None and bench_best > own_best * 1.25 and bench_best > 0:
            return {"type": "switch", "index": slot}
        return {"type": "stay"}
    # heal when hurt and a Potion is in stock
    active_slot = next(b["slot"] for b in state["bench"] if b["is_active"])
    if state["you"]["hp"] <= state["you"]["max_hp"] * 0.35 and \
            any(it["name"].upper() == "POTION" for it in state.get("items", [])):
        return {"type": "item", "item": "Potion", "target_slot": active_slot}
    own_types = state["you"]["types"]
    foe_sp = state["foe_active"]["species_id"]
    best_i, best = 0, -1.0
    for i, mv in enumerate(state["you"]["moves"]):
        s = _score(mv, own_types, foe_sp)
        if s > best:
            best, best_i = s, i
    bench_slot, bench_best = _best_bench_slot(state)
    if bench_slot is not None and bench_best > best * 1.25 and bench_best > 0:
        print(f"[greedy] switch {state['you']['species_name']}->{bench_slot} "
              f"(own best {best} vs bench {bench_best})", file=sys.stderr)
        return {"type": "switch", "index": bench_slot}
    return {"type": "move", "index": best_i}


def random_policy(rng: random.Random):
    def pick(state: dict) -> dict:
        bench = [b["slot"] for b in state["bench"] if b["alive"] and not b["is_active"]]
        if state["phase"] == "replacement":
            return {"type": "switch", "index": rng.choice(bench)}
        if state["phase"] == "trainer_prompt":
            if bench and rng.random() < 0.3:
                return {"type": "switch", "index": rng.choice(bench)}
            return {"type": "stay"}
        if bench and rng.random() < 0.2:
            return {"type": "switch", "index": rng.choice(bench)}
        active_slot = next(b["slot"] for b in state["bench"] if b["is_active"])
        if state["you"]["hp"] < state["you"]["max_hp"] * 0.6 and rng.random() < 0.3 and \
                any(it["name"].upper() == "POTION" for it in state.get("items", [])):
            return {"type": "item", "item": "Potion", "target_slot": active_slot}
        legal = [i for i, m in enumerate(state["you"]["moves"]) if m["id"] and m["pp"] > 0]
        return {"type": "move", "index": rng.choice(legal)}
    return pick


def make_viewer(emu):
    """Live tkinter window showing the framebuffer (RGBX -> PPM, no PIL)."""
    import time
    import tkinter as tk

    root = tk.Tk()
    root.title("firered-mcp duel (live)")
    label = tk.Label(root)
    label.pack()
    state = {"next": 0.0, "closed": False}

    def tick():
        now = time.time()
        if state["closed"] or now < state["next"]:
            return
        state["next"] = now + 0.05
        try:
            w, h, raw = emu.video_rgba_bytes()
            rgb = bytearray(w * h * 3)
            rgb[0::3] = raw[0::4]
            rgb[1::3] = raw[1::4]
            rgb[2::3] = raw[2::4]
            ppm = f"P6\n{w} {h}\n255\n".encode() + bytes(rgb)
            img = tk.PhotoImage(data=ppm, format="PPM").zoom(2, 2)
            label.configure(image=img)
            label.image = img
            root.update()
        except Exception:
            state["closed"] = True

    def on_close():
        state["closed"] = True
        try:
            root.destroy()
        except Exception:
            pass

    root.protocol("WM_DELETE_WINDOW", on_close)
    return tick


def main() -> int:
    # mGBA's C logger writes to stdout; park fd 1 and print via a dup.
    real_stdout = os.dup(1)
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    sys.stdout = os.fdopen(real_stdout, "w", buffering=1)
    watch = "--watch" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--watch"]
    template = args[0] if args else "duel-pret"
    rom = os.environ.get("FIRERED_ROM")
    if not rom:
        print("set FIRERED_ROM to your FireRed ROM", file=sys.stderr)
        return 2
    runtime = os.environ.get("FIRERED_RUNTIME", "runtime")
    emu = Emulator(rom, runtime, autoload_save=False)
    if watch:
        emu.frame_callback = make_viewer(emu)
        print("[watch] live window open")
    arena = DuelArena(emu, template)

    starters = [
        {"species": "Charmander", "level": 10, "moves": ["Scratch", "Ember", "Growl"]},
        {"species": "Squirtle", "level": 10, "moves": ["Tackle", "Water Gun", "Tail Whip"]},
        {"species": "Bulbasaur", "level": 10, "moves": ["Tackle", "Vine Whip", "Growl"]},
    ]
    arena.setup(starters, [dict(s) for s in starters],
                items_a={"Potion": 2}, items_b={"Potion": 1})
    print("=== Duel 3v3: A=greedy vs B=random (mirror starters Lv10) ===")

    rng = random.Random(42)
    policies = {"A": greedy_policy, "B": random_policy(rng)}
    printed_turn = -1
    steps = 0
    while not arena.over and steps < 200:
        steps += 1
        if arena.phase in ("replacement", "trainer_prompt"):
            seat = arena.replacement_for
            result = arena.act(seat, policies[seat](arena.state_for(seat)))
        else:
            states = {s: arena.state_for(s) for s in ("A", "B")}
            arena.act("A", policies["A"](states["A"]))
            if arena.over:
                break
            result = arena.act("B", policies["B"](states["B"]))
        if isinstance(result, dict) and result.get("transcript") is not None:
            turn = result.get("turn", arena.turn)
            if turn != printed_turn or result.get("over") or result.get("needs_replacement") or result.get("trainer_prompt"):
                sa, sb = arena.state_for("A"), arena.state_for("B")
                a_bench = ",".join(f"{b['species_name']}:{b['hp']}" for b in sa["bench"])
                b_bench = ",".join(f"{b['species_name']}:{b['hp']}" for b in sb["bench"])
                print(f"-- turn {turn} [{arena.phase}] A[{a_bench}] B[{b_bench}]")
                for line in result["transcript"]:
                    print(f"   {line.replace(chr(10), ' / ')}")
                printed_turn = turn

    print(f"=== over: winner={arena.winner} turns={arena.turn} ===")
    print("screenshot:", emu.screenshot())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
