"""DuelArena: two AI seats fight one mediated battle in a single emulator.

v1.3: multi-mon teams (1..6 per side) with voluntary switches and
forced-switch (faint replacement) phases for both seats.

How it works:
  * Setup loads a battle-template savestate (captured at a trainer-battle
    intro), overwrites both parties + active BattleMons with custom
    encoded Pokemon, primes Oak's tutorial interruptions away.
  * Each seat only ever sees its own fog-of-war state (state_for).
  * Seat A (player battler) is driven through the real menus with
    closed-loop cursor navigation (cursors read from RAM, pokebot-gen3
    style). Seat B (foe battler) is injected: its chosen move is written
    into its moveset, its switch rewrites its BattleMon + party index
    (gBattlerPartyIndexes) after syncing the old active back to party.
  * Execution is fast-forwarded while battle text is harvested as a
    transcript. If a mon faints with bench alive, execution freezes and
    the arena enters a replacement phase for that seat.
  * No items yet (v1.4). Forfeit ends the duel by fiat.

Known cosmetic caveat: sprites belong to the template battle's original
species for mons switched in via injection (seat B) — agents never see
pixels, so only human screenshots lie.
"""
import os
import struct
import sys

from .data import ITEM_NAMES, SPECIES, SPECIES_STATS, TYPE_NAMES
from .emulator import G_BATTLE_MONS, G_ENEMY_PARTY, G_PLAYER_PARTY, Emulator
from .gen3 import (
    NATURES, _status_name, battle_mon_from_party, decode_battle_mon,
    decode_mon, decode_string, effectiveness, encode_mon, move_by_name,
    patch_party_mon, species_by_name,
)

DEBUG = bool(os.environ.get("ARENA_DEBUG"))


def _dbg(*args):
    if DEBUG:
        print("[arena]", *args, file=sys.stderr)


# RAM symbols (pret pokefirered rev0 sym table, via pokebot-gen3):
G_BATTLE_MAIN_FUNC = 0x03004F84        # fn ptr; == selection state at menu
HANDLE_TURN_ACTION_SELECTION = 0x08014041  # thumb-bit set value in memory
G_BATTLER_CONTROLLER_0 = 0x03004FE0    # fn ptr array per battler
HANDLE_INPUT_CHOOSE_ACTION = 0x080E763D
G_ACTION_CURSOR = 0x02023FF8           # 0=FIGHT 1=BAG 2=PKMN 3=RUN
G_MOVE_CURSOR = 0x02023FFC             # 2x2 grid index
G_PARTY_MENU = 0x0203B0A0              # cursor byte at +9
G_PALETTE_FADE = 0x02037AB8            # busy flag: byte+7 & 0x80
G_BATTLER_PARTY_INDEXES = 0x02023BCE   # u16[4]
G_BATTLE_PARTY_ORDER = 0x0203B0DC      # 3 bytes, nibble-packed party slots in battle display order
G_BATTLE_OUTCOME_ADDR = 0x02023E8A
G_INTRO_SLIDE_FLAGS = 0x02023F4C  # u16; bit0 gates SpriteCB_FaintSlideAnim (pret battle_main.c)
PLAYER_COUNT_BYTE = 0x02024029
ENEMY_COUNT_BYTE = 0x0202402A

ACTION_FIGHT, ACTION_BAG, ACTION_PKMN, ACTION_RUN = 0, 1, 2, 3
PARTY_BASE = {"A": G_PLAYER_PARTY, "B": G_ENEMY_PARTY}
BATTLER_OF = {"A": 0, "B": 1}

# Battle-usable items supported by the arena (healing / status / revive).
ITEM_HEAL = {"Potion": 20, "Super Potion": 50, "Hyper Potion": 200,
             "Max Potion": 9999, "Full Restore": 9999}
ITEM_CURE = {"Antidote": "poison", "Parlyz Heal": "paralysis", "Awakening": "sleep",
             "Burn Heal": "burn", "Ice Heal": "freeze", "Full Heal": "all",
             "Full Restore": "all"}
ITEM_REVIVE = {"Revive": 0.5, "Max Revive": 1.0}
ITEM_ID_BY_NAME = {v.upper(): k for k, v in ITEM_NAMES.items()}
# STATUS1 bits: sleep 0-2, poison 3, burn 4, freeze 5, paralysis 6, toxic 7,
# toxic counter 8-11 (pret constants/battle.h).
_CURE_MASK = {"poison": 0x08, "burn": 0x10, "freeze": 0x20, "paralysis": 0x40,
              "sleep": 0x07, "all": 0xFFF}

G_BAG_MENU_STATE = 0x0203ACFC  # open pocket +6; pocket0 cursor +8, scroll +14 (u16s)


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


def _species_label(species_id: int) -> str:
    sp = SPECIES.get(species_id)
    return sp["name"].title() if sp else f"species#{species_id}"


class DuelArena:
    def __init__(self, emulator: Emulator, template_state: str):
        self.emu = emulator
        self.template_state = template_state
        self.specs: dict[str, list[dict]] = {"A": [], "B": []}
        self.team_size = {"A": 0, "B": 0}
        self.turn = 0
        self.over = False
        self.winner: str | None = None
        self.phase = "action"  # action | replacement
        self.replacement_for: str | None = None
        self.last_transcript: list[str] = []
        self.pending: dict[str, dict] = {}
        # foe_seen[side][party_slot] = {"species": label, "fainted": bool}
        self.foe_seen: dict[str, dict[int, dict]] = {"A": {}, "B": {}}
        self._faint_handled: set[tuple[str, int, int]] = set()
        self._b_injection: dict | None = None  # snapshot for moveset restore
        self._expected_used_remaining = 0
        self._items_a_spec: dict = {}
        self._items_b_stock: dict[str, int] = {}

    # --- setup -------------------------------------------------------------------
    def setup(self, team_a: list[dict], team_b: list[dict],
              items_a: dict | None = None, items_b: dict | None = None) -> dict:
        if not (1 <= len(team_a) <= 6 and 1 <= len(team_b) <= 6):
            raise ValueError("team sizes must be 1..6")
        self._items_a_spec = dict(items_a or {})
        self._items_b_stock = {str(k).upper(): int(v) for k, v in (items_b or {}).items()}
        _supported = {k.upper() for k in ITEM_HEAL} | {k.upper() for k in ITEM_CURE} | {k.upper() for k in ITEM_REVIVE}
        for stock in (self._items_a_spec, self._items_b_stock):
            for name in stock:
                if name.upper() not in _supported:
                    raise ValueError(f"unsupported battle item {name!r} (v1.4: healing/status/revive)")
        self.emu.load_state(self.template_state)
        self.specs = {"A": [_resolve_spec(s) for s in team_a],
                      "B": [_resolve_spec(s) for s in team_b]}
        self.team_size = {"A": len(team_a), "B": len(team_b)}
        self.turn = 0
        self.over = False
        self.winner = None
        self.phase = "action"
        self.replacement_for = None
        self.last_transcript = []
        self.pending = {}
        self.foe_seen = {"A": {}, "B": {}}
        self._faint_handled = set()
        self._b_injection = None

        sb1, sb2 = self.emu.saveblock_ptrs()
        ot_id = struct.unpack("<I", self.emu.read_bytes(sb2 + 0x0A, 4))[0]
        ot_name = decode_string(self.emu.read_bytes(sb2, 8))

        pre_battle = self.emu.game_mode()[0] not in ("battle", "battle_starting", "battle_ending")
        _dbg(f"setup: pre_battle={pre_battle} mode={self.emu.game_mode()[0]}")
        party_raws: dict[str, list[bytes]] = {"A": [], "B": []}
        for side, base, otid, sname in (("A", G_PLAYER_PARTY, ot_id, ot_name),
                                        ("B", G_ENEMY_PARTY, 0x87654321, "RIVAL")):
            for slot, spec in enumerate(self.specs[side]):
                raw = encode_mon(spec["species_id"], spec["level"], spec["moves"],
                                 nickname=spec["nickname"], ot_id=otid, ot_name=sname,
                                 iv=spec["iv"], nature_idx=spec["nature_idx"],
                                 ability_slot=spec["ability_slot"], held_item=spec["held_item"])
                party_raws[side].append(raw)
                self.emu.write_bytes(base + slot * 100, raw)
                if slot == 0 and not pre_battle:
                    self.emu.write_bytes(G_BATTLE_MONS + BATTLER_OF[side] * 0x58,
                                         battle_mon_from_party(raw))
            for slot in range(len(self.specs[side]), 6):
                self.emu.write_bytes(base + slot * 100, bytes(100))
            foe = "B" if side == "A" else "A"
            self.foe_seen[foe][0] = {"species": _species_label(self.specs[side][0]["species_id"]),
                                     "fainted": False}

        self.emu.write_bytes(PLAYER_COUNT_BYTE, bytes([len(team_a)]))
        self.emu.write_bytes(ENEMY_COUNT_BYTE, bytes([len(team_b)]))
        # Seat A bag stock -> SB1 Items pocket (qty XOR encryptionKey).
        enc_key = self.emu.read_u32(sb2 + 0xF20)
        bag = bytearray(42 * 4)
        for i, (name, qty) in enumerate(self._items_a_spec.items()):
            item_id = ITEM_ID_BY_NAME[name.upper()]
            struct.pack_into("<HH", bag, i * 4, item_id, (int(qty) ^ enc_key) & 0xFFFF)
        self.emu.write_bytes(sb1 + 0x310, bytes(bag))
        self.emu.write_bytes(G_BATTLER_PARTY_INDEXES, struct.pack("<4H", 0, 0, 0, 0))
        self.emu.write_bytes(G_BATTLE_OUTCOME_ADDR, b"\x00")

        if pre_battle:
            self._enter_battle_from_template(party_raws)
        self._prime()
        return self.state_for("A")

    def _enter_battle_from_template(self, party_raws: dict):
        """Pre-battle template flow: parties are already written; advance
        the script into the battle. During battle_starting, rewrite the
        enemy party every frame (the trainer-party load happens inside
        battle init and would overwrite ours) so both the copied
        BattleMon and the loaded sprites come from our custom team."""
        frames = 0
        entered = False
        wrote = 0
        last_mode = None
        while frames < 30000:
            mode = self.emu.game_mode()[0]
            if mode != last_mode:
                _dbg(f"enter-battle: mode {last_mode} -> {mode} at frame {frames}")
                last_mode = mode
            if not entered:
                if self.emu.read_u32(0x02022B4C):  # gBattleTypeFlags != 0: battle init began
                    entered = True
                    continue
                dlg = self.emu.read_dialogue()
                if frames % 1000 == 0:
                    _dbg(f"enter-battle @{frames}: mode={mode} flags={self.emu.read_u32(0x02022B4C):#x} dlg={dlg}")
                # Mash A unconditionally: some script waits (message-box
                # page waits) have no active printer to detect.
                self.emu.press(["A"], hold_frames=5, settle_frames=15)
                frames += 20
            else:
                # Inside battle init: keep rewriting the enemy party every
                # frame (trainer-party load + BattleMon copy + sprite load
                # all happen somewhere in this window) until the menu is up,
                # chewing tutorial dialogue that blocks the menu state.
                for slot, raw in enumerate(party_raws["B"]):
                    self.emu.write_bytes(G_ENEMY_PARTY + slot * 100, raw)
                self.emu.write_bytes(ENEMY_COUNT_BYTE, bytes([len(party_raws["B"])]))
                if self.emu.read_dialogue():
                    self.emu.press(["A"], hold_frames=4, settle_frames=10)
                    frames += 14
                else:
                    self.emu.run_frames(1)
                    frames += 1
                wrote += 1
                if wrote >= 30 and self._menu_ready():
                    break
                if wrote > 4000:
                    break
        # Enemy BattleMon may have been copied from the template trainer
        # party before our writes landed; rebuild it from our party slot 0
        # with correct ability/type bytes for the custom species.
        from .data import ABILITIES
        rebuilt = bytearray(battle_mon_from_party(party_raws["B"][0]))
        lead = self.specs["B"][0]
        types = (SPECIES_STATS[lead["species_id"]]["types"] + [0, 0])[:2]
        rebuilt[0x21] = types[0]
        rebuilt[0x22] = types[1] if len(types) > 1 else types[0]
        rebuilt[0x20] = ABILITIES.get(lead["species_id"], [0])[lead["ability_slot"]]
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(rebuilt))
        _dbg(f"entered battle from pre-battle template after {frames} frames; "
             f"B battlemon species={struct.unpack_from('<H', rebuilt, 0)[0]}")

    def _prime(self):
        """Chew through template intro + Oak tutorial interruptions
        (first PKMN open triggers one) so real turns start clean."""
        self._wait_for_menu()
        if self.team_size["A"] > 1 or True:
            self._scroll_grid(G_ACTION_CURSOR, ACTION_PKMN)
            self.emu.press(["A"], hold_frames=6, settle_frames=40)
            self._wait_party_menu_ready()
            self.emu.advance_dialogue(timeout_frames=1500)
            # A presses during priming may have opened a submenu / closed
            # the party menu; reopen if needed just to press B out cleanly.
            for _ in range(40):
                if self.emu.game_mode()[0] != "party_menu":
                    break
                self.emu.press(["B"], hold_frames=5, settle_frames=15)
            self._wait_for_menu()
        self.last_transcript = []

    # --- low-level readers ---------------------------------------------------------
    def _party_raw(self, side: str, slot: int) -> bytes:
        return self.emu.read_bytes(PARTY_BASE[side] + slot * 100, 100)

    def _battle_order(self) -> list[int]:
        """gBattlePartyCurrentOrder nibbles: original party indices in
        current array order (engine swaps array entries on switch)."""
        order_bytes = self.emu.read_bytes(G_BATTLE_PARTY_ORDER, 3)
        nibbles = []
        for idx in range(6):
            byte = order_bytes[idx // 2]
            nibbles.append((byte >> 4) if idx % 2 == 0 else (byte & 0xF))
        return nibbles

    def _active_slot(self, side: str) -> int:
        """Current array position of the active mon.

        gBattlerPartyIndexes holds the mon's *original* party index;
        the engine swaps party array entries on switch, so convert
        identity -> array position via gBattlePartyCurrentOrder.
        (Enemy array is not swapped, identity == position there.)"""
        identity = struct.unpack_from("<H", self.emu.read_bytes(G_BATTLER_PARTY_INDEXES, 8),
                                      BATTLER_OF[side] * 2)[0]
        if side == "A":
            order = self._battle_order()[:self.team_size["A"]]
            if identity in order:
                return order.index(identity)
        return identity

    def _active(self, side: str) -> dict:
        raw = self.emu.read_bytes(G_BATTLE_MONS + BATTLER_OF[side] * 0x58, 0x58)
        mon = decode_battle_mon(raw)
        stats = SPECIES_STATS.get(mon["species_id"], {})
        mon["types"] = [TYPE_NAMES.get(t, str(t)) for t in stats.get("types", [])]
        mon["status"] = _status_name(mon["status1"] & 0xFF)
        return mon

    def _bench(self, side: str) -> list[dict]:
        active_slot = self._active_slot(side)
        active = self._active(side)
        out = []
        for slot in range(self.team_size[side]):
            if slot == active_slot:
                hp, status = active["hp"], active["status"]
            else:
                dec = decode_mon(self._party_raw(side, slot))
                hp, status = dec["hp"], dec["status"]
            out.append({"slot": slot, "hp": hp, "status": status, "alive": hp > 0,
                        "is_active": slot == active_slot})
        return out

    def _alive_bench_slots(self, side: str) -> list[int]:
        # Lightweight: HP u16s only (bench slots keep truth while benched;
        # the active slot's party HP may lag, so exclude it via index).
        active_slot = self._active_slot(side)
        out = []
        for slot in range(self.team_size[side]):
            if slot == active_slot:
                continue
            if self.emu.read_u16(PARTY_BASE[side] + slot * 100 + 0x56) > 0:
                out.append(slot)
        return out

    # --- observation (fog of war) ----------------------------------------------------
    def state_for(self, side: str) -> dict:
        if side not in ("A", "B"):
            raise ValueError("side must be 'A' or 'B'")
        own = self._active(side)
        foe_side = "B" if side == "A" else "A"
        foe = self._active(foe_side)
        for mv in own["moves"]:
            mv["effectiveness_vs_foe"] = effectiveness(mv["id"], foe["species_id"])
            from .data import MOVE_INFO
            mv["power"] = MOVE_INFO.get(mv["id"], {}).get("power", 0)
        bench = []
        for entry in self._bench(side):
            dec = decode_mon(self._party_raw(side, entry["slot"]))
            bench.append({
                "slot": entry["slot"], "species_id": dec["species_id"],
                "species_name": dec["species_name"], "level": dec["level"],
                "hp": entry["hp"], "max_hp": dec["max_hp"], "status": entry["status"],
                "alive": entry["alive"], "is_active": entry["is_active"],
                "moves": [{"id": m["id"], "name": m["name"], "pp": m["pp"]} for m in dec["moves"]],
            })
        return {
            "side": side,
            "turn": self.turn,
            "phase": self.phase,
            "replacement_for": self.replacement_for,
            "over": self.over,
            "winner": self.winner,
            "you": own,
            "bench": bench,
            "foe_active": {k: foe[k] for k in ("species_id", "species_name", "national_dex",
                                                "nickname", "level", "hp", "max_hp", "types", "status")},
            "foe_seen": [dict(v, slot=s) for s, v in sorted(self.foe_seen[side].items())],
            "foe_fainted_count": sum(1 for v in self.foe_seen[side].values() if v["fainted"]),
            "items": self._bag_items_a() if side == "A" else
                     [{"name": k.title(), "qty": v} for k, v in self._items_b_stock.items() if v > 0],
            "last_transcript": list(self.last_transcript),
        }

    def _bag_items_a(self) -> list[dict]:
        sb1, sb2 = self.emu.saveblock_ptrs()
        enc = self.emu.read_u32(sb2 + 0xF20)
        raw = self.emu.read_bytes(sb1 + 0x310, 42 * 4)
        out = []
        for i in range(42):
            iid, qty = struct.unpack_from("<HH", raw, i * 4)
            qty ^= enc
            if iid and qty:
                out.append({"name": ITEM_NAMES.get(iid, f"item#{iid}"), "qty": qty & 0xFFFF, "index": len(out)})
        return out

    # --- menu helpers (closed-loop, cursors from RAM) --------------------------------
    def _menu_ready(self) -> bool:
        return (self.emu.read_u32(G_BATTLE_MAIN_FUNC) == HANDLE_TURN_ACTION_SELECTION
                and self.emu.read_u32(G_BATTLER_CONTROLLER_0) == HANDLE_INPUT_CHOOSE_ACTION)

    def _wait_for_menu(self, max_frames: int = 7200):
        frames = 0
        # Clean leftovers from a previously failed menu excursion.
        # Never B out of a party menu while the active mon is fainted:
        # that's the forced send-out menu and cancelling it soft-locks.
        for _ in range(30):
            mode_now = self.emu.game_mode()[0]
            if mode_now == "bag_menu" or (mode_now == "party_menu" and self._active("A")["hp"] > 0):
                self.emu.press(["B"], hold_frames=5, settle_frames=20)
                frames += 25
            else:
                break
        while frames < max_frames and not self.over:
            if self._menu_ready():
                _dbg(f"menu ready after {frames} frames")
                return
            if self.emu.read_dialogue():
                self.emu.press(["A"], hold_frames=5, settle_frames=15)
                frames += 20
            else:
                # No dialogue detected: animations are playing. Don't mash
                # A here — skipping switch-in/faint animations can leave
                # gIntroSlideFlags set, which freezes the faint slide
                # (SpriteCB_FaintSlideAnim gates on it) forever.
                self.emu.run_frames(10)
                frames += 10

    def _scroll_grid(self, cursor_addr: int, target: int):
        """2x2 grid cursor navigation with homing.

        The cursor byte can be stale at menu open (previous menu's last
        value), which made the old closed-loop return instantly without
        moving the real cursor. Homing (UP,UP,LEFT,LEFT clamps to cell 0
        in these non-wrapping menus) re-syncs to a known position, then
        counted steps land on the target; verify by byte readback."""
        if target not in (0, 1, 2, 3):
            raise ValueError(f"grid target must be 0..3, got {target}")
        for _ in range(6):
            for btn in ("UP", "UP", "LEFT", "LEFT"):
                self.emu.press([btn], hold_frames=4, settle_frames=8)
            if self.emu.read_bytes(cursor_addr, 1)[0] == 0:
                break
            self.emu.run_frames(10)
        _dbg(f"grid homed addr={cursor_addr:#x} byte={self.emu.read_bytes(cursor_addr, 1)[0]} target={target}")
        steps = (["RIGHT"] if target % 2 == 1 else []) + (["DOWN"] if target >= 2 else [])
        for btn in steps:
            self.emu.press([btn], hold_frames=4, settle_frames=10)
        for _ in range(6):
            if self.emu.read_bytes(cursor_addr, 1)[0] == target:
                return
            # a step was eaten: re-press the missing axis steps
            cur = self.emu.read_bytes(cursor_addr, 1)[0]
            if cur in (0, 2) and target in (1, 3):
                self.emu.press(["RIGHT"], hold_frames=4, settle_frames=10)
            elif cur in (1, 3) and target in (0, 2):
                self.emu.press(["LEFT"], hold_frames=4, settle_frames=10)
            elif cur > 1 and target <= 1:
                self.emu.press(["UP"], hold_frames=4, settle_frames=10)
            elif cur < 2 and target >= 2:
                self.emu.press(["DOWN"], hold_frames=4, settle_frames=10)
            else:
                break

    def _clear_intro_slide_flag(self):
        """Clear gIntroSlideFlags bit0 if stuck set.

        SpriteCB_FaintSlideAnim won't move the fainting sprite while
        this bit is set, and FreeMonSpriteAfterFaintAnim waits for the
        sprite to slide off-screen — a stuck bit soft-locks the battle
        at the faint anim. The bit is set on send-out (intro slide) and
        cleared by the intro task when the slide completes; skipping
        anims can strand it."""
        flags = self.emu.read_u16(G_INTRO_SLIDE_FLAGS)
        if flags & 1:
            self.emu.write_u16(G_INTRO_SLIDE_FLAGS, flags & ~1)
            _dbg("cleared stuck gIntroSlideFlags bit0")

    def _wait_party_menu_ready(self, max_frames: int = 3600):
        frames = 0
        while frames < max_frames:
            mode = self.emu.game_mode()[0]
            fading = self.emu.read_bytes(G_PALETTE_FADE + 7, 1)[0] & 0x80
            # Once in party_menu, its own message text ("Choose a
            # POKéMON", faint notices) doesn't block dpad input — and
            # pressing A here would open the SHIFT submenu prematurely.
            # Just wait for the fade to finish.
            if mode == "party_menu" and not fading:
                return True
            if mode != "party_menu":
                self._clear_intro_slide_flag()
            if self.emu.read_dialogue():
                # Advance waiting texts (faint text, tutorial boxes).
                # No blind A-mashing here: presses during animations can
                # skip sprite anims and strand their state machines.
                self.emu.press(["A"], hold_frames=5, settle_frames=12)
                frames += 17
            else:
                self.emu.run_frames(10)
                frames += 10
        return False

    def _party_display_index(self, party_slot: int, forced: bool = False) -> int:
        """Map a current party array position to its party-menu cursor index.

        The menu lists mons in party array order. Voluntary menu: the
        active panel is an entry, so cursor index == array position.
        Forced send-out menu: the fainted active isn't selectable, so
        the cursor indexes bench entries only (array-order rank among
        bench positions) — verified empirically."""
        if not (0 <= party_slot < self.team_size["A"]):
            raise ValueError(f"party slot {party_slot} out of range")
        if forced:
            active = self._active_slot("A")
            bench_positions = [p for p in range(self.team_size["A"]) if p != active]
            if party_slot not in bench_positions:
                raise ValueError(f"party slot {party_slot} not in forced bench positions")
            return bench_positions.index(party_slot)
        return party_slot

    def _scroll_party(self, target_slot: int):
        target = self._party_display_index(target_slot)
        _dbg(f"party scroll: slot {target_slot} -> display index {target}")
        for _ in range(24):
            cur = self.emu.read_bytes(G_PARTY_MENU + 9, 1)[0]
            if cur == target:
                return
            self.emu.press(["DOWN" if cur < target else "UP"],
                           hold_frames=5, settle_frames=14)

    def _submenu_open(self) -> bool:
        """Detect the SHIFT/SUMMARY/CANCEL (SEND OUT) submenu by its
        white box at bottom-right of the framebuffer."""
        try:
            w, h, raw = self.emu.video_rgba_bytes()
        except Exception:
            return False
        white = total = 0
        # Submenu box top area only (y108-122): below that overlaps the
        # message text box which is also white (false positives).
        for y in range(108, 123):
            row = y * w * 4
            for x in range(195, 231):
                i = row + x * 4
                total += 1
                if raw[i] > 200 and raw[i + 1] > 200 and raw[i + 2] > 200:
                    white += 1
        return total > 0 and white / total > 0.5

    def _open_party_menu(self) -> bool:
        """Open the battle party menu via PKMN, verifying we actually got
        it (a stale action cursor can open the bag instead — back out
        with B and retry). Assumes main battle menu is live or party
        menu already open."""
        for _ in range(3):
            mode = self.emu.game_mode()[0]
            if mode == "party_menu":
                self.emu.run_frames(20)  # menu warm-up before trusting input
                return self._wait_party_menu_ready()
            if mode == "bag_menu":
                self.emu.press(["B"], hold_frames=6, settle_frames=30)
                continue
            self._scroll_grid(G_ACTION_CURSOR, ACTION_PKMN)
            self.emu.press(["A"], hold_frames=6, settle_frames=30)
            for _ in range(40):
                mode = self.emu.game_mode()[0]
                if mode == "party_menu":
                    self.emu.run_frames(20)
                    return self._wait_party_menu_ready()
                if mode == "bag_menu":
                    break
                self.emu.run_frames(6)
            if self.emu.game_mode()[0] == "bag_menu":
                self.emu.press(["B"], hold_frames=6, settle_frames=30)
        return self._wait_party_menu_ready()

    def _select_party_slot(self, slot: int, allow_b_cancel: bool = True, forced: bool = False) -> bool:
        """Select party `slot` in the battle party menu, verified by outcome.

        The display-index mapping (gBattlePartyCurrentOrder) is usually
        right, but after order rotations it can land on the active mon
        ("already in battle!" — a safe failure: no switch happens).
        Attempts walk display indices around the computed one until
        gBattlerPartyIndexes confirms the target slot is active.
        Returns True iff the target slot ended up active."""
        start_slot = self._active_slot("A")
        base = self._party_display_index(slot, forced=forced)
        max_disp = self.team_size["A"] - 1 if forced else self.team_size["A"]
        candidates = []
        for delta in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5):
            d = base + delta
            if 0 <= d < max_disp and d not in candidates:
                candidates.append(d)
        for disp in candidates:
            if self._active_slot("A") == slot:
                return True
            if not self._open_party_menu():
                continue
            self._scroll_party_display(disp)
            _dbg(f"party select slot {slot}: trying display {disp}")
            # Press A repeatedly until the switch lands: the first A may
            # open the SHIFT submenu (or be eaten during menu warm-up),
            # a later A confirms it. Stop when active slot changes or
            # the menu closes.
            for _ in range(4):
                self.emu.press(["A"], hold_frames=6, settle_frames=30)
                if self._active_slot("A") == slot:
                    return True
                if self.emu.game_mode()[0] != "party_menu":
                    break
            if self._active_slot("A") != start_slot:
                # A different mon switched in: turn action is spent.
                _dbg(f"party select: wrong mon switched in (slot {self._active_slot('A')}), accepting")
                return False
            # Safe failure (e.g. "already in battle"): if the submenu is
            # open, B cancels *it* (back to list) — never B the whole
            # forced menu away. Then try the next display index.
            # In forced-replacement context (allow_b_cancel=False) we
            # never B: cancelling the send-out menu soft-locks the battle.
            if allow_b_cancel and self.emu.game_mode()[0] == "party_menu" and self._submenu_open():
                self.emu.press(["B"], hold_frames=5, settle_frames=25)
        try:
            shot = self.emu.screenshot()
        except Exception:
            shot = None
        _dbg(f"party select FAILED slot={slot} order={self.emu.read_bytes(G_BATTLE_PARTY_ORDER,3).hex()} "
             f"cursor9={self.emu.read_bytes(G_PARTY_MENU+9,1)[0]} mode={self.emu.game_mode()[0]} "
             f"dlg={self.emu.read_dialogue()} shot={shot}")
        return self._active_slot("A") == slot

    def _scroll_party_display(self, target_display: int):
        """Closed-loop scroll on the live cursor byte (gPartyMenu+9),
        re-pressing on stalls (presses eaten during fade/text)."""
        if self._submenu_open():
            # Back out to the mon list first (B in submenu = CANCEL).
            self.emu.press(["B"], hold_frames=5, settle_frames=25)
        stall = 0
        last = None
        for _ in range(60):
            cur = self.emu.read_bytes(G_PARTY_MENU + 9, 1)[0]
            if cur == target_display:
                return
            if cur == last:
                stall += 1
                if stall >= 2:
                    # presses being eaten (menu warm-up): idle a bit and retry
                    self.emu.run_frames(20)
                    stall = 0
                    last = None
                    continue
            else:
                stall = 0
            last = cur
            self.emu.press(["DOWN" if cur < target_display else "UP"],
                           hold_frames=5, settle_frames=13)

    # --- actions ---------------------------------------------------------------------
    def act(self, side: str, action: dict) -> dict:
        """Submit one seat's action. Resolves/continues execution when the
        arena is ready; returns result incl. possible needs_replacement."""
        if self.over:
            raise ValueError("duel is over")
        if self.phase == "trainer_prompt":
            # Opponent is about to send out a new mon; seat A may switch first.
            if side != "A":
                raise ValueError("trainer prompt is seat A's decision")
            transcript = list(self.last_transcript)
            if action.get("type") == "stay":
                self.emu.press(["RIGHT"], hold_frames=6, settle_frames=25)  # cursor to NO
                self.emu.press(["A"], hold_frames=6, settle_frames=30)
            elif action.get("type") == "switch":
                slot = int(action["index"])
                if slot not in self._alive_bench_slots("A"):
                    raise ValueError(f"slot {slot} is not an alive bench mon for seat A")
                self.emu.press(["A"], hold_frames=6, settle_frames=40)  # YES
                self._select_party_slot(slot)
            else:
                raise ValueError("trainer prompt expects {'type': 'stay'} or {'type': 'switch', 'index': slot}")
            self.phase = "action"
            self.replacement_for = None
            return self._execute_until_decision(transcript)

        if self.phase == "replacement":
            if side != self.replacement_for:
                raise ValueError(f"awaiting replacement from seat {self.replacement_for}")
            if action.get("type") != "switch":
                raise ValueError("replacement must be {'type': 'switch', 'index': slot}")
            return self._apply_replacement(side, int(action["index"]))

        if action.get("type") == "forfeit":
            self.over = True
            self.winner = "B" if side == "A" else "A"
            self.last_transcript = [f"Seat {side} forfeited."]
            return {"over": True, "winner": self.winner, "transcript": self.last_transcript}
        if action.get("type") == "item":
            name = str(action.get("item", "")).upper()
            if name not in ITEM_ID_BY_NAME:
                raise ValueError(f"unknown item {action.get('item')!r}")
            active_slot = self._active_slot(side)
            target_slot = int(action.get("target_slot", active_slot))
            is_revive = name in {k.upper() for k in ITEM_REVIVE}
            if is_revive:
                dec = decode_mon(self._party_raw(side, target_slot))
                if dec["hp"] != 0 or target_slot == active_slot:
                    raise ValueError("revive target must be a fainted bench mon")
            elif target_slot != active_slot:
                raise ValueError("healing/status items target the active mon in battle")
            stock = self._bag_items_a() if side == "A" else [
                {"name": k} for k, v in self._items_b_stock.items() if v > 0]
            if not any(it["name"].upper() == name for it in stock):
                raise ValueError(f"seat {side} has no {' '.join(name.split()).title()} in bag stock")
            self.pending[side] = {"type": "item", "item": name, "target_slot": target_slot}
            if set(self.pending) == {"A", "B"}:
                return self._resolve_turn()
            return {"accepted": True, "waiting_for": [s for s in ("A", "B") if s not in self.pending]}

        if action.get("type") not in ("move", "switch"):
            raise ValueError(f"unsupported action {action.get('type')!r} (move/switch/item/forfeit)")
        own_active_slot = self._active_slot(side)
        if action["type"] == "switch":
            slot = int(action["index"])
            if slot == own_active_slot or slot not in self._alive_bench_slots(side):
                raise ValueError(f"cannot switch to slot {slot} (active={own_active_slot}, "
                                 f"alive bench={self._alive_bench_slots(side)})")
            self.pending[side] = {"type": "switch", "slot": slot}
        else:
            own = self._active(side)
            moves = [m for m in own["moves"] if m["id"]]
            idx = int(action.get("index", 0))
            if not (0 <= idx < len(moves)):
                raise ValueError(f"move index {idx} out of range (0..{len(moves)-1})")
            if moves[idx]["pp"] <= 0:
                raise ValueError("that move has no PP left")
            self.pending[side] = {"type": "move", "move_id": moves[idx]["id"], "index": idx}

        if set(self.pending) == {"A", "B"}:
            return self._resolve_turn()
        return {"accepted": True, "waiting_for": [s for s in ("A", "B") if s not in self.pending]}

    def _resolve_turn(self) -> dict:
        action_a, action_b = self.pending["A"], self.pending["B"]
        self.pending = {}
        self._wait_for_menu()
        transcript: list[str] = []
        self._expected_used_remaining = (
            (1 if action_a["type"] == "move" else 0) + (1 if action_b["type"] == "move" else 0))

        # Seat B first (injection happens before any frames that could
        # execute its move; menu navigation frames only move cursors).
        if action_b["type"] == "move":
            self._inject_enemy_move(action_b["move_id"])
        elif action_b["type"] == "switch":
            transcript += self._inject_enemy_switch(action_b["slot"])
        else:  # B item: direct effect (engine order: items resolve first)
            transcript += self._apply_enemy_item(action_b["item"], action_b["target_slot"])

        # Seat A through real menus.
        if action_a["type"] == "item":
            self._use_item_via_menu(action_a["item"], action_a["target_slot"])
        elif action_a["type"] == "move":
            self._scroll_grid(G_ACTION_CURSOR, ACTION_FIGHT)
            self.emu.press(["A"], hold_frames=6, settle_frames=25)
            # wait for the move menu controller to take over
            for _ in range(30):
                if self.emu.read_u32(G_BATTLER_CONTROLLER_0) != HANDLE_INPUT_CHOOSE_ACTION:
                    break
                self.emu.run_frames(5)
            _dbg("move menu controller:", hex(self.emu.read_u32(G_BATTLER_CONTROLLER_0)))
            self._scroll_grid(G_MOVE_CURSOR, action_a["index"])
            _dbg(f"A move menu cursor at {action_a['index']}")
            self.emu.press(["A"], hold_frames=6, settle_frames=30)
        else:
            slot_before = self._active_slot("A")
            switched = self._select_party_slot(action_a["slot"])
            if not switched and self._active_slot("A") == slot_before:
                # Selection exhausted without switching: fall back to move 0
                # so the turn still executes instead of stalling.
                _dbg("A switch selection failed; falling back to move index 0")
                self._scroll_grid(G_ACTION_CURSOR, ACTION_FIGHT)
                self.emu.press(["A"], hold_frames=6, settle_frames=25)
                for _ in range(30):
                    if self.emu.read_u32(G_BATTLER_CONTROLLER_0) != HANDLE_INPUT_CHOOSE_ACTION:
                        break
                    self.emu.run_frames(5)
                self._scroll_grid(G_MOVE_CURSOR, 0)
                self.emu.press(["A"], hold_frames=6, settle_frames=30)

        result = self._execute_until_decision(transcript)
        return result

    def _apply_enemy_item(self, item_upper: str, target_slot: int) -> list[str]:
        """Seat B item use by direct effect (heal/cure/revive)."""
        self._items_b_stock[item_upper] -= 1
        title = item_upper.title()
        if item_upper in {k.upper() for k in ITEM_REVIVE}:
            frac = ITEM_REVIVE[[k for k in ITEM_REVIVE if k.upper() == item_upper][0]]
            dec = decode_mon(self._party_raw("B", target_slot))
            hp = max(1, int(dec["max_hp"] * frac))
            patched = patch_party_mon(self._party_raw("B", target_slot), hp=hp, status=0)
            self.emu.write_bytes(G_ENEMY_PARTY + target_slot * 100, patched)
            return [f"Foe used {title}!", f"The {dec['nickname']} was revived!"]
        raw = bytearray(self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58))
        hp = struct.unpack_from("<H", raw, 0x28)[0]
        max_hp = struct.unpack_from("<H", raw, 0x2C)[0]
        status1 = struct.unpack_from("<I", raw, 0x4C)[0]
        heal_key = [k for k in ITEM_HEAL if k.upper() == item_upper]
        if heal_key:
            hp = min(max_hp, hp + ITEM_HEAL[heal_key[0]])
        cure_key = [k for k in ITEM_CURE if k.upper() == item_upper]
        if cure_key:
            status1 &= ~_CURE_MASK[ITEM_CURE[cure_key[0]]]
        struct.pack_into("<H", raw, 0x28, hp)
        struct.pack_into("<I", raw, 0x4C, status1)
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(raw))
        nick = decode_battle_mon(bytes(raw))["nickname"]
        lines = [f"Foe used {title}!"]
        if heal_key:
            lines.append(f"The {nick}'s HP was restored.")
        return lines

    def _use_item_via_menu(self, item_upper: str, target_slot: int):
        """Seat A item use through the real bag + party-target menus
        (pokebot-gen3 battle_action_use_item flow)."""
        self._scroll_grid(G_ACTION_CURSOR, ACTION_BAG)
        self.emu.press(["A"], hold_frames=6, settle_frames=40)
        for _ in range(120):  # wait for bag menu
            if self.emu.game_mode()[0] == "bag_menu":
                break
            self.emu.run_frames(10)
        _dbg(f"A item: mode after BAG A = {self.emu.game_mode()}")
        # pocket -> Items (0)
        for _ in range(10):
            pocket = self.emu.read_bytes(G_BAG_MENU_STATE + 6, 1)[0]
            if pocket == 0:
                break
            self.emu.press(["LEFT" if pocket > 0 else "RIGHT"], hold_frames=5, settle_frames=12)
        present = self._bag_items_a()
        idx = next((it["index"] for it in present if it["name"].upper() == item_upper), 0)
        _dbg(f"A item: pocket={self.emu.read_bytes(G_BAG_MENU_STATE + 6, 1)[0]} present={present}")
        for _ in range(40):
            cur = struct.unpack_from("<H", self.emu.read_bytes(G_BAG_MENU_STATE + 8, 2))[0]
            scr = struct.unpack_from("<H", self.emu.read_bytes(G_BAG_MENU_STATE + 14, 2))[0]
            if cur + scr == idx:
                break
            self.emu.press(["DOWN" if cur + scr < idx else "UP"], hold_frames=4, settle_frames=9)
        _dbg(f"A item {item_upper}: bag index {idx}, pressing A (mode={self.emu.game_mode()[0]})")
        qty_before = next((it["qty"] for it in present if it["name"].upper() == item_upper), 0)

        def item_consumed() -> bool:
            now = next((it["qty"] for it in self._bag_items_a() if it["name"].upper() == item_upper), 0)
            return now < qty_before

        # A loop: first A opens USE submenu, next confirms -> party target
        # screen. Presses can be eaten during menu warm-up, so loop on
        # outcome (mode change or qty consumed) rather than fixed presses.
        for _ in range(6):
            if item_consumed() or self.emu.game_mode()[0] == "party_menu":
                break
            self.emu.press(["A"], hold_frames=6, settle_frames=25)
        _dbg(f"A item: after A loop mode={self.emu.game_mode()[0]} consumed={item_consumed()}")
        if item_consumed():
            return
        if self.emu.game_mode()[0] != "party_menu":
            _dbg(f"A item FAILED to reach party target (mode={self.emu.game_mode()}) shot={self.emu.screenshot()}")
            self._back_out_to_battle()
            return
        # party target selection
        self._wait_party_menu_ready(max_frames=900)
        if target_slot != self._active_slot("A"):
            self._scroll_party_display(self._party_display_index(target_slot))
        for _ in range(4):
            if item_consumed():
                break
            self.emu.press(["A"], hold_frames=6, settle_frames=35)
        _dbg(f"A item: after target A consumed={item_consumed()} mode={self.emu.game_mode()[0]} dlg={self.emu.read_dialogue()}")
        self._back_out_to_battle()

    def _back_out_to_battle(self):
        for _ in range(12):
            if self._menu_ready() or self.emu.game_mode()[0] == "battle":
                # battle mode alone isn't menu-ready (intro anims); only
                # stop on menu-ready or after several B presses
                if self._menu_ready():
                    return
            if self.emu.read_dialogue():
                self.emu.press(["A"], hold_frames=5, settle_frames=15)
            else:
                self.emu.press(["B"], hold_frames=5, settle_frames=15)

    def _inject_enemy_move(self, move_id: int):
        raw = bytearray(self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58))
        orig_ids = [struct.unpack_from("<H", raw, 0x0C + i * 2)[0] for i in range(4)]
        chosen_pp = raw[0x24 + orig_ids.index(move_id)] if move_id in orig_ids else 1
        _dbg(f"B move inject: move={move_id} orig_ids={orig_ids} orig_pp={list(raw[0x24:0x28])} chosen_pp={chosen_pp}")
        self._b_injection = {"moves": bytes(raw[0x0C:0x14]), "pp": bytes(raw[0x24:0x28]),
                             "ids": orig_ids, "move_id": move_id}
        # Fill ALL slots with the chosen move: the trainer AI may have
        # already locked a move *index*, and zero-filled slots made it
        # execute move 0 ("used -!"). Any index it picks is now correct.
        struct.pack_into("<4H", raw, 0x0C, move_id, move_id, move_id, move_id)
        raw[0x24:0x28] = bytes([chosen_pp] * 4)
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(raw))

    def _restore_enemy_moveset(self):
        if not self._b_injection:
            return
        inj = self._b_injection
        self._b_injection = None
        raw = bytearray(self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58))
        if struct.unpack_from("<H", raw, 0x0C)[0] != inj["move_id"]:
            return  # enemy switched/fainted: new mon's set is authoritative
        used_pp = min(raw[0x24 + i] for i in range(4)
                      if struct.unpack_from("<H", raw, 0x0C + i * 2)[0] == inj["move_id"])
        raw[0x0C:0x14] = inj["moves"]
        raw[0x24:0x28] = inj["pp"]
        if inj["move_id"] in inj["ids"]:
            raw[0x24 + inj["ids"].index(inj["move_id"])] = used_pp
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, bytes(raw))

    def _inject_enemy_switch(self, slot: int) -> list[str]:
        """Switch seat B by rewriting its BattleMon + party index,
        after syncing the outgoing active's HP/status/PP to its party slot."""
        old_idx = self._active_slot("B")
        old_raw = self.emu.read_bytes(G_BATTLE_MONS + 0x58, 0x58)
        old_hp = struct.unpack_from("<H", old_raw, 0x28)[0]
        old_status = struct.unpack_from("<I", old_raw, 0x4C)[0] & 0xFF
        old_pp = list(old_raw[0x24:0x28])
        patched = patch_party_mon(self._party_raw("B", old_idx), hp=old_hp,
                                  status=old_status, pp_list=old_pp)
        self.emu.write_bytes(G_ENEMY_PARTY + old_idx * 100, patched)

        new_raw = self._party_raw("B", slot)
        self.emu.write_bytes(G_BATTLE_MONS + 0x58, battle_mon_from_party(new_raw))
        self.emu.write_bytes(G_BATTLER_PARTY_INDEXES + 2, struct.pack("<H", slot))
        self._restore_enemy_moveset()
        dec = decode_mon(new_raw)
        self.foe_seen["A"][slot] = {"species": dec["species_name"], "fainted": False}
        old_label = _species_label(decode_battle_mon(old_raw)["species_id"])
        _dbg(f"B switch injected: {old_label} -> {dec['species_name']} (slot {slot})")
        return [f"Foe {old_label} switch out! Come back!",
                f"Go, {dec['nickname']}!"]

    # --- execution ---------------------------------------------------------------------
    def _execute_until_decision(self, transcript: list[str]) -> dict:
        """Fast-forward until: next menu, battle over, or a faint with
        bench alive (freeze -> replacement phase)."""
        last_text = None
        idle = 0
        frames = 0
        a_faint_pending = False
        while frames < 9000:
            self.emu.run_frames(10)
            frames += 10
            # faint check. Seat B (NPC) auto-sends its replacement during
            # the faint sequence, so freeze immediately (before the send).
            # Seat A (player) gets a party menu and waits for input, so let
            # the faint text/animation play out until that menu is open,
            # then freeze — freezing mid-text stalls text advance.
            for side in ("A", "B"):
                act = self._active(side)
                if act["hp"] == 0:
                    slot = self._active_slot(side)
                    key = (side, slot, act["species_id"])
                    foe = "B" if side == "A" else "A"
                    if slot in self.foe_seen[foe]:
                        self.foe_seen[foe][slot]["fainted"] = True
                    if key in self._faint_handled:
                        continue  # replacement already applied; engine is sending it out
                    if self._alive_bench_slots(side):
                        if side == "A" and self.emu.game_mode()[0] != "party_menu":
                            a_faint_pending = True
                            continue  # let faint sequence reach the party menu
                        self._faint_handled.add(key)
                        self.phase = "replacement"
                        self.replacement_for = side
                        self.last_transcript = transcript
                        _dbg(f"faint: seat {side} needs replacement (frozen at frame {frames})")
                        return {"needs_replacement": side, "transcript": transcript,
                                "turn": self.turn, "over": False}
                    # no bench left -> battle will end; let it play out
            if self._check_over():
                break
            dlg = self.emu.read_dialogue()
            if dlg:
                idle = 0
                if dlg["text"] != last_text:
                    last_text = dlg["text"]
                    transcript.append(dlg["text"])
                    if " used " in dlg["text"]:
                        self._expected_used_remaining = max(0, self._expected_used_remaining - 1)
                    if "about to use" in dlg["text"]:
                        # Trainer forced-switch prompt: freeze for seat A'scall.
                        self.phase = "trainer_prompt"
                        self.replacement_for = "A"
                        self.last_transcript = transcript
                        _dbg("trainer prompt: seat A may switch before foe sends next")
                        return {"trainer_prompt": True, "transcript": transcript,
                                "turn": self.turn, "over": False}
                self.emu.press(["A"], hold_frames=3, settle_frames=7)
                frames += 10
            else:
                idle += 10
                if a_faint_pending:
                    # Faint anim in progress: do NOT mash A (skipping the
                    # switch-in/faint anims can strand sprite tasks).
                    # SpriteCB_FaintSlideAnim increments sprite.y2 until
                    # y+y2 > 160, which FreeMonSpriteAfterFaintAnim waits
                    # for — but the sprite task can be dead (inactive
                    # slot, y2 frozen at 0), soft-locking the battle.
                    # Force y2 past the threshold so the state completes;
                    # the faint text/menu that follow are handled normally.
                    self._clear_intro_slide_flag()
                    sid = self.emu.read_bytes(0x02023D44, 1)[0]
                    if sid < 64:
                        self.emu.write_u16(0x0202063C + sid * 0x44 + 0x26, 120)
                    continue
                if self._expected_used_remaining <= 0 and idle >= 60:
                    break
                if idle >= 300:
                    break  # flinch/para/sleep: expected move never announced
        if a_faint_pending and not self.over:
            # Loop expired while A's faint was still playing toward the
            # party menu: freeze late instead of falling through as a
            # normal turn (which soft-locks the fainted active).
            self._restore_enemy_moveset()
            act = self._active("A")
            slot = self._active_slot("A")
            self._faint_handled.add(("A", slot, act["species_id"]))
            self.phase = "replacement"
            self.replacement_for = "A"
            self.last_transcript = transcript
            _dbg(f"faint: seat A needs replacement (late freeze after {frames} frames)")
            return {"needs_replacement": "A", "transcript": transcript,
                    "turn": self.turn, "over": False}
        self._restore_enemy_moveset()
        self.turn += 1
        self.last_transcript = transcript
        self._check_over()
        result = {"turn": self.turn, "transcript": transcript, "over": self.over,
                  "winner": self.winner}
        self.phase = "action" if not self.over else self.phase
        return result

    def _apply_replacement(self, side: str, slot: int) -> dict:
        if slot not in self._alive_bench_slots(side):
            raise ValueError(f"slot {slot} is not an alive bench mon for seat {side}")
        transcript = list(self.last_transcript)
        _dbg(f"replacement: seat {side} -> slot {slot}")
        if side == "B":
            # Engine auto-sends the first alive party slot for NPC trainers.
            # Reorder gEnemyParty so the chosen replacement is first alive;
            # the engine then sends it out itself (correct sprite/stats).
            alive = [s for s in range(self.team_size["B"])
                     if s != self._active_slot("B") and self._bench("B")[s]["alive"]]
            first_alive = alive[0] if alive else slot
            if first_alive != slot:
                a_raw = self._party_raw("B", first_alive)
                b_raw = self._party_raw("B", slot)
                self.emu.write_bytes(G_ENEMY_PARTY + first_alive * 100, b_raw)
                self.emu.write_bytes(G_ENEMY_PARTY + slot * 100, a_raw)
                # keep seat A's sightings attached to the physical mons
                seen_a = self.foe_seen["A"]
                va, vb = seen_a.get(first_alive), seen_a.get(slot)
                if vb is not None:
                    seen_a[first_alive] = vb
                if va is not None:
                    seen_a[slot] = va
                _dbg(f"B party reordered: slots {first_alive}<->{slot}")
            dec = decode_mon(self._party_raw("B", first_alive if first_alive != slot else slot))
            self.foe_seen["A"][slot] = {"species": dec["species_name"], "fainted": False}
        else:
            # Engine opens the forced-send-out party menu after the faint
            # sequence; wait for it, then select with outcome verification.
            self._wait_party_menu_ready(max_frames=3600)
            ok = self._select_party_slot(slot, allow_b_cancel=False, forced=True)
            _dbg(f"A replacement select slot {slot}: ok={ok}, active now {self._active_slot('A')}")
            if self._active(side)["hp"] == 0 and self._active_slot(side) != slot:
                # Selection didn't land and the active is still fainted:
                # stay in replacement phase and let the seat retry rather
                # than resuming execution into a soft-locked battle.
                self.phase = "replacement"
                self.replacement_for = side
                self.last_transcript = transcript
                return {"needs_replacement": side, "transcript": transcript,
                        "turn": self.turn, "over": False}
        self.phase = "action"
        self.replacement_for = None
        result = self._execute_until_decision(transcript)
        return result

    def _check_over(self) -> bool:
        if self.over:
            return True
        outcome = self.emu.read_bytes(G_BATTLE_OUTCOME_ADDR, 1)[0]
        a_dead = self._active("A")["hp"] == 0 and not self._alive_bench_slots("A")
        b_dead = self._active("B")["hp"] == 0 and not self._alive_bench_slots("B")
        if outcome == 1 or b_dead:
            self.over, self.winner = True, "A"
        elif outcome == 2 or a_dead:
            self.over, self.winner = True, "B"
        elif outcome == 3:
            self.over, self.winner = True, "draw"
        return self.over
