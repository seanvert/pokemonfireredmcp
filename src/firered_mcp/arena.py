"""DuelArena: two AI seats fight one mediated battle in a single emulator.

How it works (v1, lead-only duels):
  * Setup loads a battle-template savestate (captured at a battle intro),
    then overwrites both parties and both active BattleMons with custom
    encoded Pokemon. Seat A is the player battler; seat B is the foe.
  * Each seat only ever sees its own fog-of-war state (state_for).
  * On a turn, both seats submit an action. The arena injects seat B's
    chosen move into its BattleMon moveset (the wild/trainer engine then
    "chooses" it), navigates seat A's real menu with button presses,
    fast-forwards the execution while harvesting the battle text as a
    transcript, then restores B's moveset.
  * No items/switches in v1 (1v1 leads; foe-side item/switch injection in
    a wild-style battle isn't possible without trainer-battle setup).
    Forfeit ends the duel by fiat.

Known cosmetic caveat: sprites belong to the template battle's original
species (battle init already happened). Agents never see pixels, so this
only affects human screenshots.
"""
import os
import struct
import sys

from .data import SPECIES_STATS, TYPE_NAMES

DEBUG = bool(os.environ.get("ARENA_DEBUG"))


def _dbg(*args):
    if DEBUG:
        print("[arena]", *args, file=sys.stderr)
from .emulator import Emulator
from .gen3 import (
    NATURES, decode_battle_mon, decode_mon, effectiveness, encode_battle_mon,
    encode_mon, move_by_name, species_by_name,
    decode_string,
)
from .emulator import G_BATTLE_MONS, G_ENEMY_PARTY, G_PLAYER_PARTY

ENEMY_COUNT_BYTE = 0x02024028  # observed: [enemy_count, player_count, 0, 0]
PLAYER_COUNT_BYTE = 0x02024029


def _resolve_spec(spec: dict) -> dict:
    moves = [move_by_name(m) for m in spec["moves"]]
    nature = spec.get("nature", "Hardy")
    nature_idx = NATURES.index(nature) if isinstance(nature, str) else int(nature)
    return {
        "species_id": species_by_name(spec["species"]),
        "level": int(spec.get("level", 10)),
        "moves": moves,
        "nickname": spec.get("nickname"),
        "iv": int(spec.get("iv", 31)),
        "nature_idx": nature_idx,
        "ability_slot": int(spec.get("ability_slot", 0)),
        "held_item": int(spec.get("held_item", 0)),
    }


class DuelArena:
    def __init__(self, emulator: Emulator, template_state: str):
        self.emu = emulator
        self.template_state = template_state
        self.specs: dict[str, dict] = {}
        self.turn = 0
        self.over = False
        self.winner: str | None = None
        self.last_transcript: list[str] = []
        self.pending: dict[str, dict] = {}
        self.seen_species: dict[str, list[str]] = {"A": [], "B": []}

    # --- setup -------------------------------------------------------------------
    def setup(self, team_a: list[dict], team_b: list[dict]) -> dict:
        if len(team_a) != 1 or len(team_b) != 1:
            raise ValueError("v1 arena is lead-only: exactly 1 mon per side")
        self.emu.load_state(self.template_state)
        self.specs = {"A": _resolve_spec(team_a[0]), "B": _resolve_spec(team_b[0])}
        self.turn = 0
        self.over = False
        self.winner = None
        self.last_transcript = []
        self.pending = {}
        self.seen_species = {"A": [], "B": []}

        # Real trainer identity for seat A (cosmetic but keeps OT consistent).
        sb1, sb2 = self.emu.saveblock_ptrs()
        ot_id = struct.unpack("<I", self.emu.read_bytes(sb2 + 0x0A, 4))[0]
        ot_name = decode_string(self.emu.read_bytes(sb2, 8))

        def write_party(base, spec, otid, sname):
            self.emu.write_bytes(base, encode_mon(
                spec["species_id"], spec["level"], spec["moves"],
                nickname=spec["nickname"], ot_id=otid, ot_name=sname,
                iv=spec["iv"], nature_idx=spec["nature_idx"],
                ability_slot=spec["ability_slot"], held_item=spec["held_item"]))
            for slot in range(1, 6):
                self.emu.write_bytes(base + slot * 100, bytes(100))

        def write_battlemon(slot, spec):
            self.emu.write_bytes(G_BATTLE_MONS + slot * 0x58, encode_battle_mon(
                spec["species_id"], spec["level"], spec["moves"],
                nickname=spec["nickname"], iv=spec["iv"], nature_idx=spec["nature_idx"],
                ability_slot=spec["ability_slot"], held_item=spec["held_item"]))

        write_party(G_PLAYER_PARTY, self.specs["A"], ot_id, ot_name)
        write_party(G_ENEMY_PARTY, self.specs["B"], 0x87654321, "RIVAL")
        write_battlemon(0, self.specs["A"])
        write_battlemon(1, self.specs["B"])
        self.emu.write_bytes(ENEMY_COUNT_BYTE, bytes([1, 1, 0, 0]))
        # Clear lingering battle outcome from the template battle.
        self.emu.write_bytes(0x02023E8A, b"\x00")

        for side, spec in self.specs.items():
            foe = "B" if side == "A" else "A"
            self.seen_species[foe].append(_species_label(spec["species_id"]))

        # Prime: chew through template intro/tutorial texts (e.g. Oak's
        # rival-battle tutorial) so turn 1 is a real turn.
        self.emu.advance_dialogue(timeout_frames=2400)
        self._wait_for_menu()
        self.last_transcript = []
        return self.state_for("A")

    # --- observation (fog of war) ----------------------------------------------
    def _active(self, slot: int) -> dict:
        raw = self.emu.read_bytes(G_BATTLE_MONS + slot * 0x58, 0x58)
        mon = decode_battle_mon(raw)
        stats = SPECIES_STATS.get(mon["species_id"], {})
        mon["types"] = [TYPE_NAMES.get(t, str(t)) for t in stats.get("types", [])]
        return mon

    def state_for(self, side: str) -> dict:
        if side not in ("A", "B"):
            raise ValueError("side must be 'A' or 'B'")
        own_slot = 0 if side == "A" else 1
        foe_slot = 1 - own_slot
        own = self._active(own_slot)
        foe = self._active(foe_slot)
        # Server-computed hints (symmetric: both seats get them).
        for mv in own["moves"]:
            mv["effectiveness_vs_foe"] = effectiveness(mv["id"], foe["species_id"])
            mv["power"] = _move_power(mv["id"])
        return {
            "side": side,
            "turn": self.turn,
            "phase": "over" if self.over else "awaiting_action",
            "winner": self.winner,
            "you": own,
            "foe_active": {k: foe[k] for k in ("species_id", "species_name", "national_dex",
                                                "nickname", "level", "hp", "max_hp", "types", "status1")},
            "foe_seen_species": list(self.seen_species[side]),
            "last_transcript": list(self.last_transcript),
            "battle_outcome": self.emu.get_state().get("battle_outcome"),
        }

    # --- actions -------------------------------------------------------------------
    def submit(self, side: str, action: dict) -> dict:
        if self.over:
            raise ValueError("duel is over")
        if action.get("type") == "forfeit":
            self.over = True
            self.winner = "B" if side == "A" else "A"
            self.last_transcript = [f"Seat {side} forfeited."]
            return self.state_for(side)
        if action.get("type") != "move":
            raise ValueError(f"unsupported action {action.get('type')!r} (v1: move/forfeit)")
        own = self._active(0 if side == "A" else 1)
        moves = [m for m in own["moves"] if m["id"]]
        idx = int(action.get("index", 0))
        if not (0 <= idx < len(moves)):
            raise ValueError(f"move index {idx} out of range (0..{len(moves)-1})")
        if moves[idx]["pp"] <= 0:
            raise ValueError("that move has no PP left")
        self.pending[side] = {"move_id": moves[idx]["id"], "index": idx}
        return {"seat": side, "accepted": True, "waiting_for": [s for s in ("A", "B") if s not in self.pending]}

    def resolve_turn(self) -> dict:
        if set(self.pending) != {"A", "B"}:
            raise ValueError(f"both seats must act first (pending: {sorted(self.pending)})")
        action_a, action_b = self.pending["A"], self.pending["B"]
        self.pending = {}
        self._wait_for_menu()
        transcript = self._collect_transcript_start()

        # Inject B's move: single-move moveset with its current PP.
        b_raw = self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58)
        b_moves_orig = b_raw[0x0C:0x14]
        b_pp_orig = b_raw[0x24:0x28]
        bmove = action_b["move_id"]
        # find pp of the chosen move in B's original set
        chosen_pp = 0
        orig_ids = [struct.unpack_from("<H", b_raw, 0x0C + i * 2)[0] for i in range(4)]
        if bmove in orig_ids:
            chosen_pp = b_pp_orig[orig_ids.index(bmove)]
        inj = bytearray(b_raw)
        struct.pack_into("<4H", inj, 0x0C, bmove, 0, 0, 0)
        inj[0x24:0x28] = bytes([chosen_pp, 0, 0, 0])
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(inj))

        # Navigate A's menu: FIGHT, then move index.
        self.emu.press(["A"], hold_frames=6, settle_frames=30)
        _dbg("after FIGHT press, moveCursor:", self.emu.read_u32(0x02023FFC))
        for _ in range(action_a["index"]):
            self.emu.press(["DOWN"], hold_frames=6, settle_frames=18)
            _dbg("  after DOWN, moveCursor:", self.emu.read_u32(0x02023FFC))
        self.emu.press(["A"], hold_frames=6, settle_frames=30)

        transcript += self._run_execution()
        # Restore B moveset (keep engine-updated PP for the used move).
        cur = bytearray(self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58))
        used_pp = cur[0x24] if cur[0x24] else chosen_pp
        if not self.over:
            cur[0x0C:0x14] = b_moves_orig
            cur[0x24:0x28] = b_pp_orig
            if bmove in orig_ids:
                cur[0x24 + orig_ids.index(bmove)] = used_pp
            self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(cur))

        self.turn += 1
        self.last_transcript = transcript
        self._update_over()
        return {"turn": self.turn, "transcript": transcript, "over": self.over, "winner": self.winner}

    # --- internal helpers ----------------------------------------------------------
    def _update_over(self):
        st = self.emu.get_state()
        if self.over:
            return
        outcome = st.get("battle_outcome") or 0
        a_hp = self._active(0)["hp"]
        b_hp = self._active(1)["hp"]
        if outcome or st["mode"] not in ("battle", "battle_starting", "battle_ending"):
            self.over = True
            if a_hp > 0 and b_hp == 0:
                self.winner = "A"
            elif b_hp > 0 and a_hp == 0:
                self.winner = "B"
            elif outcome == 1:
                self.winner = "A"
            elif outcome == 2:
                self.winner = "B"
            return
        if a_hp == 0 and b_hp == 0:
            self.over, self.winner = True, "draw"
        elif a_hp == 0:
            self.over, self.winner = True, "B"
        elif b_hp == 0:
            self.over, self.winner = True, "A"

    def _wait_for_menu(self, max_frames: int = 3600):
        """Advance frames (pressing A through text) until the battle menu
        is up: no active dialogue for a sustained window."""
        idle = 0
        frames = 0
        while frames < max_frames and not self.over:
            dlg = self.emu.read_dialogue()
            if dlg is None:
                self.emu.run_frames(15)
                frames += 15
                idle += 15
                if idle >= 90:
                    _dbg(f"menu detected after {frames} frames; moveCursor={self.emu.read_u32(0x02023FFC)}")
                    return
            else:
                idle = 0
                _dbg(f"  text: {dlg['text'][:60]!r}")
                self.emu.press(["A"], hold_frames=5, settle_frames=20)
                frames += 25

    def _collect_transcript_start(self) -> list[str]:
        return []

    def _run_execution(self) -> list[str]:
        """Fast-forward execution, harvesting distinct battle texts.
        A turn is complete once both sides have announced a move
        ('X used Y!') and the text box has gone quiet — or the battle
        ends. NEVER presses A while no dialogue is active: at the menu,
        a blind A would select FIGHT and auto-play extra turns."""
        texts: list[str] = []
        last_text = None
        used_count = 0
        idle = 0
        frames = 0
        while frames < 7200:
            self.emu.run_frames(10)
            frames += 10
            self._update_over()
            if self.over:
                break
            dlg = self.emu.read_dialogue()
            if dlg:
                idle = 0
                if dlg["text"] != last_text:
                    last_text = dlg["text"]
                    texts.append(dlg["text"])
                    if " used " in dlg["text"]:
                        used_count += 1
                # speed up text printing (only while a box is actually up)
                self.emu.press(["A"], hold_frames=3, settle_frames=7)
                frames += 10
            else:
                idle += 10
                if used_count >= 2 and idle >= 60:
                    break
        return texts


def _species_label(species_id: int) -> str:
    from .data import SPECIES
    sp = SPECIES.get(species_id)
    return sp["name"].title() if sp else f"species#{species_id}"


def _move_power(move_id: int) -> int:
    from .data import MOVE_INFO
    return MOVE_INFO.get(move_id, {}).get("power", 0)
