"""firered-battle-bot: AI-vs-AI Pokémon battles you can watch.

Two AI trainers draft Level 100 teams (species, natures, movesets chosen
by the draft algorithm below), then fight a mediated duel in the real
FireRed engine. Each AI picks moves / switches / items turn by turn
from its fog-of-war state; a live window shows the battle by default.

    FIRERED_ROM=/path/to/FireRed.gba firered-battle-bot --watch
    firered-battle-bot --seed 7 --ai-a strategic --ai-b chaos --no-watch
"""
import argparse
import os
import random
import sys

from .arena import DuelArena
from .data import ITEM_NAMES, MOVE_INFO, MOVE_NAMES, SPECIES, SPECIES_STATS, TYPE_NAMES
from .emulator import Emulator
from .gen3 import effectiveness, move_by_name

PHYSICAL_TYPES = {0, 1, 2, 3, 4, 5, 6, 7, 8}   # Normal..Steel (Gen III)
SPECIAL_TYPES = {10, 11, 12, 13, 14, 15, 16, 17}

_EXCLUDE_MOVE_NAMES = {
    "EXPLOSION", "SELFDESTRUCT",  # user faints
    "FLY", "DIG", "DIVE", "BOUNCE", "SKYATTACK", "SOLARBEAM", "RAZORWIND",  # two-turn
    "HYPERBEAM", "HYDRO CANNON", "BLAST BURN", "FRENZY PLANT",  # recharge
    "FOCUS PUNCH",  # needs a focus turn
    "PERISHSONG", "DESTINY BOND", "COUNTER", "MIRRORCOAT", "ENDEAVOR",
    "PAINSPLIT", "SUBSTITUTE", "FALSE SWIPE",
    "SPIT UP", "STOCKPILE", "SWALLOW",  # Stockpile-chain: useless without setup
}
SETUP_MOVES = {"Swords Dance": ("atk",), "Dragon Dance": ("atk", "spe"),
               "Calm Mind": ("spa", "spd"), "Agility": ("spe",),
               "Bulk Up": ("atk", "def"), "Cosmic Power": ("def", "spd")}
STATUS_MOVES = {"Toxic", "Will-O-Wisp", "Thunder Wave", "Leech Seed", "Sleep Powder"}


def _move_name(move_id: int) -> str:
    return MOVE_NAMES.get(move_id, f"move#{move_id}")


def _draft_score(move_id: int, species_id: int, rng: random.Random) -> float:
    info = MOVE_INFO.get(move_id, {})
    power = info.get("power", 0)
    if power <= 0 or info.get("acc", 0) < 70 or info.get("pp", 0) < 5:
        return -1.0
    name = _move_name(move_id).upper()
    if name in _EXCLUDE_MOVE_NAMES or "".join(name.split()) in {"".join(x.split()) for x in _EXCLUDE_MOVE_NAMES}:
        return -1.0
    stats = SPECIES_STATS[species_id]
    types = list(dict.fromkeys(stats["types"]))
    mtype = info.get("type", 0)
    score = power * (info.get("acc", 100) / 100.0)
    if mtype in types:
        score *= 1.5  # STAB
    # category fit: reward moves matching the species' stronger offense
    atk, spa = stats["base"][1], stats["base"][4]
    if (mtype in PHYSICAL_TYPES and atk < spa) or (mtype in SPECIAL_TYPES and spa < atk):
        score *= 0.55
    return score * rng.uniform(0.85, 1.15)


def draft_moveset(species_id: int, rng: random.Random) -> list[int]:
    stats = SPECIES_STATS[species_id]
    types = list(dict.fromkeys(stats["types"]))
    scored = []
    for mid in MOVE_INFO:
        s = _draft_score(mid, species_id, rng)
        if s > 0:
            scored.append((s, mid))
    scored.sort(reverse=True)
    picks: list[int] = []

    def take(pred) -> int | None:
        for s, mid in scored:
            if mid not in picks and pred(mid):
                picks.append(mid)
                return mid
        return None

    # 1-2: best STAB moves (one per own type when possible)
    for t in types:
        take(lambda mid, t=t: MOVE_INFO[mid]["type"] == t)
    # 3: best coverage (different type than existing picks)
    take(lambda mid: MOVE_INFO[mid]["type"] not in {MOVE_INFO[p]["type"] for p in picks})
    # 4: utility by profile
    base = stats["base"]
    utility = None
    if base[3] >= 90 and max(base[1], base[4]) >= 90:
        utility = "Dragon Dance" if base[1] >= base[4] else "Calm Mind"
    elif base[1] >= 90 and base[1] >= base[4]:
        utility = "Swords Dance"
    elif base[4] >= 90 and base[4] > base[1]:
        utility = "Calm Mind"
    elif 12 in types:  # Grass
        utility = "Leech Seed"
    elif 3 in types:   # Poison
        utility = "Toxic"
    elif 10 in types:  # Fire
        utility = "Will-O-Wisp"
    elif 13 in types:  # Electric
        utility = "Thunder Wave"
    elif base[0] >= 90 and base[2] >= 90 and base[5] >= 90:
        utility = "Recover"
    if utility:
        try:
            umid = move_by_name(utility)
            if umid not in picks:
                picks.append(umid)
        except ValueError:
            pass
    # fill to 4 with best remaining damaging moves
    for s, mid in scored:
        if len(picks) >= 4:
            break
        if mid not in picks:
            picks.append(mid)
    return picks[:4]


def _nature_for(species_id: int) -> str:
    base = SPECIES_STATS[species_id]["base"]  # hp atk def spe spa spd
    atk, def_, spe, spa, spd = base[1], base[2], base[3], base[4], base[5]
    if spe >= 100 and atk >= 90 and atk >= spa:
        return "Jolly"
    if spe >= 100 and spa >= 90 and spa > atk:
        return "Timid"
    if atk >= spa + 15:
        return "Adamant"
    if spa >= atk + 15:
        return "Modest"
    if def_ >= 100 and spd >= 100:
        return "Calm"
    if def_ >= 100:
        return "Bold"
    return "Hardy"


def draft_team(rng: random.Random, level: int = 100, size: int = 6) -> list[dict]:
    pool = [sid for sid in range(1, 387) if sid in SPECIES_STATS]
    weights = []
    for sid in pool:
        b = SPECIES_STATS[sid]["base"]
        bst = sum(b)
        weights.append(max(1.0, bst - 320) ** 1.3 * (1.0 + b[3] / 200.0))
    team: list[dict] = []
    used: set[int] = set()
    primary_count: dict[int, int] = {}
    attempts = 0
    while len(team) < size and attempts < 500:
        attempts += 1
        sid = rng.choices(pool, weights=weights, k=1)[0]
        if sid in used:
            continue
        primary = SPECIES_STATS[sid]["types"][0]
        if primary_count.get(primary, 0) >= 2:
            continue
        used.add(sid)
        primary_count[primary] = primary_count.get(primary, 0) + 1
        moves = draft_moveset(sid, rng)
        team.append({
            "species": SPECIES[sid]["name"].title(),
            "level": level,
            "moves": [_move_name(m) for m in moves],
            "nature": _nature_for(sid),
        })
    return team


def generate_teams(seed: int, level: int = 100, team_size: int = 6) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    return draft_team(rng, level, team_size), draft_team(rng, level, team_size)


# --- AI policies ---------------------------------------------------------------------

def _policy_score(move: dict, own_species: int, own_types: list[str], foe_species: int) -> float:
    if not move["id"] or move["pp"] <= 0:
        return -1.0
    info = MOVE_INFO.get(move["id"], {})
    power = info.get("power", 0)
    s = effectiveness(move["id"], foe_species) * power * (info.get("acc", 100) / 100.0)
    mtype_name = TYPE_NAMES.get(info.get("type", 0), "")
    if any(t.lower() == mtype_name.lower() for t in own_types):
        s *= 1.5
    base = SPECIES_STATS[own_species]["base"]
    if info.get("type", 0) in PHYSICAL_TYPES and base[1] < base[4]:
        s *= 0.8
    if info.get("type", 0) in SPECIAL_TYPES and base[4] < base[1]:
        s *= 0.8
    return s


class BotPolicy:
    """Heuristic battle AI. Styles: strategic / aggressive / chaos."""

    def __init__(self, style: str = "strategic", seed: int = 0):
        self.style = style
        self.rng = random.Random(seed)

    def _best_bench(self, state: dict) -> tuple[int | None, float]:
        foe_sp = state["foe_active"]["species_id"]
        best_slot, best = None, -1.0
        for b in state["bench"]:
            if not b["alive"] or b["is_active"]:
                continue
            b_types = [TYPE_NAMES.get(t, "") for t in dict.fromkeys(SPECIES_STATS[b["species_id"]]["types"])]
            for mv in b["moves"]:
                s = _policy_score(mv, b["species_id"], b_types, foe_sp)
                if s > best:
                    best, best_slot = s, b["slot"]
        return best_slot, best

    def _heal_action(self, state: dict) -> dict | None:
        active_slot = next(b["slot"] for b in state["bench"] if b["is_active"])
        missing = state["you"]["max_hp"] - state["you"]["hp"]
        want_status_cure = state["you"].get("status") is not None
        for item, heal in (("Full Restore", 9999), ("Hyper Potion", 200),
                           ("Super Potion", 50), ("Potion", 20)):
            if any(it["name"].upper() == item.upper() for it in state.get("items", [])):
                if want_status_cure and item == "Full Restore":
                    return {"type": "item", "item": item, "target_slot": active_slot}
                if missing >= min(heal, 40):
                    return {"type": "item", "item": item, "target_slot": active_slot}
        return None

    def decide(self, state: dict) -> dict:
        if state["phase"] == "replacement":
            slot, _ = self._best_bench(state)
            if slot is None:
                slot = next(b["slot"] for b in state["bench"] if b["alive"] and not b["is_active"])
            return {"type": "switch", "index": slot}
        if state["phase"] == "trainer_prompt":
            own_best = max((_policy_score(m, state["you"]["species_id"], state["you"]["types"],
                                         state["foe_active"]["species_id"])
                            for m in state["you"]["moves"]), default=0)
            slot, bench_best = self._best_bench(state)
            threshold = 2.0 if self.style == "aggressive" else 1.3
            if slot is not None and bench_best > own_best * threshold and bench_best > 0:
                return {"type": "switch", "index": slot}
            if self.style == "chaos" and slot is not None and self.rng.random() < 0.3:
                return {"type": "switch", "index": slot}
            return {"type": "stay"}

        active_slot = next(b["slot"] for b in state["bench"] if b["is_active"])
        hp_frac = state["you"]["hp"] / max(1, state["you"]["max_hp"])
        heal_threshold = 0.25 if self.style == "aggressive" else 0.35
        if hp_frac <= heal_threshold:
            heal = self._heal_action(state)
            if heal:
                return heal

        foe_sp = state["foe_active"]["species_id"]
        scored = []
        for i, mv in enumerate(state["you"]["moves"]):
            if mv["id"] and mv["pp"] > 0:
                scored.append((_policy_score(mv, state["you"]["species_id"],
                                             state["you"]["types"], foe_sp), i, mv))
        scored.sort(key=lambda t: t[0], reverse=True)
        best_score, best_i, _best_mv = scored[0] if scored else (0.0, 0, None)

        if self.style == "strategic":
            # setup moves when healthy and not lethal this turn
            stages = state["you"].get("stat_stages", {})
            for s, i, mv in scored:
                if mv["name"].title() in SETUP_MOVES or mv["name"] in SETUP_MOVES:
                    keys = SETUP_MOVES.get(mv["name"].title(), SETUP_MOVES.get(mv["name"], ()))
                    if keys and all(stages.get(k, 0) <= 0 for k in keys) \
                            and hp_frac >= 0.55 and best_score < state["foe_active"]["hp"] \
                            and self.rng.random() < 0.65:
                        return {"type": "move", "index": i}
            # status moves when the damage isn't stellar
            if state["foe_active"].get("status") is None and hp_frac >= 0.5 and best_score < 90:
                for s, i, mv in scored:
                    if mv["name"].title() in STATUS_MOVES and self.rng.random() < 0.5:
                        return {"type": "move", "index": i}

        bench_slot, bench_best = self._best_bench(state)
        switch_factor = {"strategic": 1.6, "aggressive": 2.2, "chaos": 1.4}[self.style]
        if bench_slot is not None and bench_best > best_score * switch_factor and bench_best > 0:
            return {"type": "switch", "index": bench_slot}

        if self.style == "chaos":
            if self.rng.random() < 0.25:
                legal = [i for _, i, _mv in scored]
                return {"type": "move", "index": self.rng.choice(legal)}
            top = [i for s, i, _mv in scored[:3]]
            return {"type": "move", "index": self.rng.choice(top)}
        return {"type": "move", "index": best_i}


def suppress_stdout():
    real = os.dup(1)
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    sys.stdout = os.fdopen(real, "w", buffering=1)
    return sys.stdout


def run_battle(rom: str, runtime: str, template: str, seed: int, level: int,
               team_size: int, style_a: str, style_b: str, watch: bool,
               max_steps: int = 400) -> int:
    suppress_stdout()
    team_a, team_b = generate_teams(seed, level, team_size)
    items = {"Potion": 2, "Full Restore": 1}
    print(f"=== AI draft (seed={seed}, Lv{level}) ===")
    for side, team in (("A", team_a), ("B", team_b)):
        print(f"Team {side}:")
        for m in team:
            print(f"  {m['species']} ({m['nature']}) — {', '.join(m['moves'])}")
    emu = Emulator(rom, runtime, autoload_save=False)
    if watch:
        try:
            from .viewer import make_viewer
            emu.frame_callback = make_viewer(emu, title=f"firered-battle-bot Lv{level} (live)")
            print("[watch] live window open")
        except Exception as e:
            print(f"[watch] viewer unavailable ({e}) — continuing headless")
    arena = DuelArena(emu, template)
    arena.setup(team_a, team_b, items_a=dict(items), items_b=dict(items))
    print(f"=== Battle: A={style_a} vs B={style_b} (Lv{level}, {team_size}v{team_size}) ===")

    policies = {"A": BotPolicy(style_a, seed + 1), "B": BotPolicy(style_b, seed + 2)}
    printed_turn = -1
    steps = 0
    replacement_stalls = 0
    while not arena.over and steps < max_steps:
        steps += 1
        if arena.phase in ("replacement", "trainer_prompt"):
            seat = arena.replacement_for
            result = arena.act(seat, policies[seat].decide(arena.state_for(seat)))
        else:
            states = {s: arena.state_for(s) for s in ("A", "B")}
            arena.act("A", policies["A"].decide(states["A"]))
            if arena.over:
                break
            result = arena.act("B", policies["B"].decide(states["B"]))
        if isinstance(result, dict) and result.get("needs_replacement"):
            replacement_stalls += 1
            if replacement_stalls > 10:
                print(f"=== aborted: replacement for seat {result['needs_replacement']} "
                      f"failed {replacement_stalls} times at turn {arena.turn} ===")
                break
        else:
            replacement_stalls = 0
        if isinstance(result, dict) and result.get("transcript") is not None:
            turn = result.get("turn", arena.turn)
            if turn != printed_turn or result.get("over") or result.get("needs_replacement") \
                    or result.get("trainer_prompt"):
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="firered-battle-bot",
                                description="Watch two AIs draft Lv100 teams and battle in FireRed.")
    p.add_argument("--rom", default=os.environ.get("FIRERED_ROM", ""),
                   help="FireRed ROM path (default: $FIRERED_ROM)")
    p.add_argument("--runtime", default=os.environ.get("FIRERED_RUNTIME", "runtime"))
    p.add_argument("--template", default="duel-pret",
                   help="pre-battle template savestate name (default: duel-pret)")
    p.add_argument("--seed", type=int, default=None, help="draft/RNG seed (default: random)")
    p.add_argument("--level", type=int, default=100)
    p.add_argument("--team-size", type=int, default=6)
    p.add_argument("--ai-a", default="strategic", choices=["strategic", "aggressive", "chaos"])
    p.add_argument("--ai-b", default="aggressive", choices=["strategic", "aggressive", "chaos"])
    p.add_argument("--max-steps", type=int, default=400)
    p.add_argument("--watch", action=argparse.BooleanOptionalAction, default=True,
                   help="show the live battle window (default: on; --no-watch to disable)")
    args = p.parse_args(argv)
    if not args.rom:
        print("set FIRERED_ROM or pass --rom", file=sys.stderr)
        return 2
    seed = args.seed if args.seed is not None else random.Random().randint(0, 2**31 - 1)
    return run_battle(args.rom, args.runtime, args.template, seed, args.level,
                      args.team_size, args.ai_a, args.ai_b, args.watch, args.max_steps)


if __name__ == "__main__":
    raise SystemExit(main())
