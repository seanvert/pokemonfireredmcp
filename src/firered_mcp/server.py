"""MCP server: play Pokemon FireRed from RAM state, not screenshots.

Tool surface (the whole point):
  get_state()      decoded structs: position, party, enemy, money, badges...
  press(...)       tap/hold buttons, returns what changed (events + new state)
  wait_until(...)  advance frames until a *state* condition happens
                   (battle started, hp changed, map changed, ...) so the
                   agent never polls frame-by-frame or stares at pixels
  read_memory()    raw RAM escape hatch
  write_memory()   raw RAM writes (warp yourself home, why not)
  save_state()/load_state()/list_states(), reset(), screenshot() (file only)
"""
import os
import sys
import threading
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .arena import DuelArena
from .emulator import KEYS, Emulator, diff_snapshots

mcp = FastMCP("firered")

_lock = threading.Lock()
_game: Emulator | None = None
_last_signature: tuple | None = None
_arena: DuelArena | None = None


def _get_game() -> Emulator:
    global _game
    if _game is None:
        rom = os.environ.get("FIRERED_ROM") or "rom.gba"
        runtime = os.environ.get("FIRERED_RUNTIME") or "runtime"
        _game = Emulator(rom, runtime)
    return _game


def _signature(state: dict) -> tuple:
    pos = state.get("position") or {}
    return (
        state.get("game_started"),
        state.get("in_battle"),
        (pos.get("map_group"), pos.get("map_num"), pos.get("x"), pos.get("y")),
        tuple((m["nickname"], m["hp"], m["level"], m.get("status")) for m in state.get("party", [])),
        tuple(m["species_name"] for m in state.get("enemy_party", [])),
        state.get("player", {}).get("money"),
        state.get("party_count"),
    )


def _compact(state: dict) -> dict:
    """Drop fields an agent rarely needs (ivs/evs/personality/experience)."""
    out = dict(state)
    for key in ("party", "enemy_party"):
        if key in out:
            out[key] = [
                {k: v for k, v in m.items() if k not in ("ivs", "evs", "personality", "experience")}
                for m in out[key]
            ]
    return out


def _snapshot() -> tuple[dict, tuple]:
    state = _get_game().get_state()
    return state, _signature(state)


CONDITIONS = [
    "any_change", "position_changed", "map_changed", "battle_started",
    "battle_ended", "hp_changed", "party_changed", "money_changed",
]


def _condition_met(cond: str, before: dict, now: dict) -> bool:
    if cond == "any_change":
        return _signature(before) != _signature(now)
    if cond == "position_changed":
        b, a = before.get("position") or {}, now.get("position") or {}
        return (b.get("x"), b.get("y")) != (a.get("x"), a.get("y"))
    if cond == "map_changed":
        b, a = before.get("position") or {}, now.get("position") or {}
        return (b.get("map_group"), b.get("map_num")) != (a.get("map_group"), a.get("map_num"))
    if cond == "battle_started":
        return now.get("in_battle") and not before.get("in_battle")
    if cond == "battle_ended":
        return before.get("in_battle") and not now.get("in_battle")
    if cond == "hp_changed":
        b = {m["nickname"]: m["hp"] for m in before.get("party", [])}
        return any(b.get(m["nickname"]) != m["hp"] for m in now.get("party", []))
    if cond == "party_changed":
        b = [(m["nickname"], m["level"]) for m in before.get("party", [])]
        a = [(m["nickname"], m["level"]) for m in now.get("party", [])]
        return b != a
    if cond == "money_changed":
        return before.get("player", {}).get("money") != now.get("player", {}).get("money")
    return False


@mcp.tool()
def get_state(compact: bool = True) -> dict:
    """Full decoded game state from RAM: player, position, party (species,
    level, HP, moves+PP, status, held item, nature), enemy party when in
    battle, money, badges, playtime, frame counter. No pixels involved."""
    with _lock:
        state, _ = _snapshot()
    return _compact(state) if compact else state


@mcp.tool()
def press(buttons: list[str] | str, hold_frames: int = 8, settle_frames: int = 24,
          compact: bool = True) -> dict:
    """Press button(s) for hold_frames, release, run settle_frames more.
    buttons: any of A B START SELECT UP DOWN LEFT RIGHT L R (a list for combos).
    Returns events (what changed in the decoded state) + the new state."""
    if isinstance(buttons, str):
        buttons = [buttons]
    with _lock:
        game = _get_game()
        before, _ = _snapshot()
        game.press(buttons, hold_frames=hold_frames, settle_frames=settle_frames)
        state, _ = _snapshot()
    return {
        "pressed": buttons,
        "events": diff_snapshots(before, state),
        "state": _compact(state) if compact else state,
    }


@mcp.tool()
def advance(frames: int = 60, compact: bool = True) -> dict:
    """Run `frames` frames with no input (let text print, animations finish).
    Returns events + state, same shape as press()."""
    with _lock:
        game = _get_game()
        before, _ = _snapshot()
        game.run_frames(frames)
        state, _ = _snapshot()
    return {"events": diff_snapshots(before, state), "state": _compact(state) if compact else state}


@mcp.tool()
def wait_until(condition: str = "any_change", timeout_frames: int = 3600, compact: bool = True) -> dict:
    """Run frames (no input) until a RAM-state condition occurs, then return
    events + state. This replaces polling screenshots every frame.
    condition: any_change | position_changed | map_changed | battle_started |
    battle_ended | hp_changed | party_changed | money_changed.
    Returns timed_out=True if the condition never fired within timeout_frames."""
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r}; valid: {', '.join(CONDITIONS)}")
    with _lock:
        game = _get_game()
        before, _ = _snapshot()
        state = before
        elapsed = 0
        while elapsed < timeout_frames:
            game.run_frames(4)
            elapsed += 4
            state, _ = _snapshot()
            if _condition_met(condition, before, state):
                break
    return {
        "condition": condition,
        "timed_out": not _condition_met(condition, before, state),
        "frames_waited": elapsed,
        "events": diff_snapshots(before, state),
        "state": _compact(state) if compact else state,
    }


@mcp.tool()
def navigate(direction: str, tiles: int = 1, compact: bool = True) -> dict:
    """Walk in a direction (UP/DOWN/LEFT/RIGHT) for a number of *tiles*
    (not frames — distance is measured from RAM position each step).
    Stops early if blocked or the map changes. Returns events + state."""
    with _lock:
        game = _get_game()
        before, _ = _snapshot()
        result = game.navigate(direction, tiles)
        state, _ = _snapshot()
    return {**result, "events": diff_snapshots(before, state), "state": _compact(state) if compact else state}


@mcp.tool()
def advance_dialogue(timeout_frames: int = 2400) -> dict:
    """Mash A through the current conversation until the text box closes,
    returning every distinct message page seen (field or battle text,
    read from RAM). Ends at timeout or when dialogue is gone."""
    with _lock:
        result = _get_game().advance_dialogue(timeout_frames)
        state, _ = _snapshot()
    return {**result, "state": _compact(state)}


@mcp.tool()
def read_memory(address: int, length: int = 64) -> dict:
    """Raw RAM read. Address is a GBA bus address, e.g. 0x02024284 (player
    party) or 0x03005008 (SaveBlock1 pointer). length is capped at 4096."""
    length = max(1, min(length, 4096))
    with _lock:
        data = _get_game().read_bytes(address, length)
    return {"address": hex(address), "length": length, "hex": data.hex()}


@mcp.tool()
def write_memory(address: int, hex_value: str) -> dict:
    """Raw RAM write from a hex string, e.g. write_memory(0x02025570, '0700')
    to poke 2 bytes. Powerful and fragile: you can warp, heal, corrupt."""
    data = bytes.fromhex(hex_value)
    with _lock:
        _get_game().write_bytes(address, data)
    return {"address": hex(address), "written": data.hex()}


@mcp.tool()
def save_state(name: str) -> dict:
    """Save an emulator savestate (full machine state) under `name`."""
    with _lock:
        path = _get_game().save_state(name)
    return {"saved": path.name, "path": str(path)}


@mcp.tool()
def load_state(name: str) -> dict:
    """Load a savestate saved with save_state(). Returns the restored state."""
    with _lock:
        _get_game().load_state(name)
        state, _ = _snapshot()
    return _compact(state)


@mcp.tool()
def list_states() -> dict:
    """List savestate names available in the runtime states directory."""
    with _lock:
        return {"states": _get_game().list_states()}


@mcp.tool()
def reset() -> dict:
    """Reset the emulator to power-on (title screen)."""
    with _lock:
        _get_game().reset()
        state, _ = _snapshot()
    return _compact(state)


@mcp.tool()
def duel_draft_teams(seed: int = 0, level: int = 100, team_size: int = 6) -> dict:
    """Let the bot draft two Level 100 teams (species, natures, movesets).

    Returns {"team_a": [...], "team_b": [...]} in duel_start spec format,
    so an external AI can take a drafted team and fight with duel_act —
    or just pass the result straight to duel_start."""
    from .battle_bot import generate_teams
    team_a, team_b = generate_teams(seed, level, team_size)
    return {"seed": seed, "level": level, "team_a": team_a, "team_b": team_b}


@mcp.tool()
def duel_start(team_a: list[dict], team_b: list[dict], template_state: str = "duel-template",
               items_a: dict | None = None, items_b: dict | None = None) -> dict:
    """Start a mediated AI-vs-AI lead duel (1 mon per side) in the emulator.

    team_a/team_b: [{"species": "Charmander", "level": 10,
                      "moves": ["Scratch", "Ember"], "nature": "Adamant"}]
    (species/moves by name or id; nature optional). Requires a battle
    template savestate `<template_state>` in runtime/states (pre-battle
    capture preferred for correct sprites — see README). Use
    duel_draft_teams for AI-drafted Level 100 teams. Returns seat A's
    fog-of-war state.
    Seats are honor-system: duel_act(seat=...) trusts the caller."""
    global _arena
    with _lock:
        _arena = DuelArena(_get_game(), template_state)
        return _arena.setup(team_a, team_b, items_a=items_a, items_b=items_b)


@mcp.tool()
def duel_state(seat: str) -> dict:
    """Fog-of-war battle state for one seat ('A' or 'B'): own active mon
    (moves with PP, server-computed effectiveness vs foe, stat stages),
    foe active (species/level/HP/types only), seen species, transcript."""
    with _lock:
        if _arena is None:
            raise ValueError("no duel running; call duel_start first")
        return _arena.state_for(seat)


@mcp.tool()
def duel_act(seat: str, action: dict) -> dict:
    """Submit one seat's action: {"type": "move", "index": 0},
    {"type": "switch", "index": <party slot>},
    {"type": "item", "item": "Potion", "target_slot": <slot>}, or
    {"type": "forfeit"}.
    When both seats have acted, the turn resolves (transcript returned).
    If a mon fainted, the result contains needs_replacement=<seat> and
    that seat must answer with a switch action next. If the foe is about
    to send out a new mon, the result contains trainer_prompt=True and
    seat A answers {"type": "stay"} or a switch."""
    with _lock:
        if _arena is None:
            raise ValueError("no duel running; call duel_start first")
        result = _arena.act(seat, action)
        if result.get("accepted"):
            return result
        return {**result, "state": _arena.state_for(seat)}


@mcp.tool()
def screenshot() -> dict:
    """Save a PNG frame next to the server and return its path.

    Deliberately NOT returned as image content: the point of this server is
    that the agent plays from RAM state. The file is for the human watching."""
    with _lock:
        path = _get_game().screenshot()
    return {"path": str(Path(path).resolve())}


def main() -> None:
    # mGBA's C logger writes straight to stdout (fd 1) — which is the MCP
    # stdio transport. Park fd 1 on /dev/null and hand the transport the
    # original fd via a fresh Python stdout object.
    saved = os.dup(1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    sys.stdout = os.fdopen(saved, "w", buffering=1)
    mcp.run()


if __name__ == "__main__":
    main()
