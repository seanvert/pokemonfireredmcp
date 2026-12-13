"""Headless mGBA wrapper + FireRed RAM reader.

The agent never sees pixels: it sees the decoded structs below. Everything
about addresses here is for US FireRed (BPRE), derived from the
pret/pokefirered decomp and verified on a live ROM/savestate.

SaveBlocks are ASLR-shifted at runtime (random 0..124 byte offset, multiple
of 4, applied by MoveSaveBlocks when a game starts/saves), so we never
hardcode SaveBlock addresses: we dereference gSaveBlock1Ptr/gSaveBlock2Ptr
from their fixed IWRAM slots (0x03005008 / 0x0300500C), with a
pointer-scan fallback.
"""
import shutil
import struct
import time
from pathlib import Path

from .data import ITEM_NAMES, MAP_NAMES
from .gen3 import decode_battle_mon, decode_message, decode_mon, decode_string

# --- fixed RAM addresses (US FireRed) ---------------------------------------
SB1_BASE = 0x0202552C           # &gSaveBlock1 (before ASLR offset)
SB2_BASE = 0x02024588           # &gSaveBlock2 (before ASLR offset)
SB1_PTR_ADDR = 0x03005008       # gSaveBlock1Ptr slot in IWRAM
SB2_PTR_ADDR = 0x0300500C       # gSaveBlock2Ptr slot in IWRAM
G_ENEMY_PARTY = 0x0202402C      # gEnemyParty[6]
G_PLAYER_PARTY = 0x02024284     # gPlayerParty[6] (working copy mirrored from SB1)
PARTY_COUNT_ADDRS = 0x02024028  # u8 gPlayerPartyCount, u8 gEnemyPartyCount
G_BATTLE_TYPE_FLAGS = 0x02022B4C  # u32
G_BATTLE_OUTCOME = 0x02023E8A     # u8 (pret symbol gBattleOutcome in pokefirered.sym)
G_BATTLE_MONS = 0x02023BE4        # BattlePokemon[4], 0x58 each
G_MAIN = 0x030030F0               # gMain; callback2 at +4 (pokebot-gen3 approach)
FIELD_STRING_VAR4 = 0x02021D18    # expanded field dialogue buffer (0x3E8 bytes)
BATTLE_STRING = 0x0202298C        # expanded battle message buffer (0x12C bytes)
TEXT_PRINTERS = 0x02020034        # sTextPrinters[32], stride 0x24:
#   +0x00 currentChar ptr, +0x04 windowId, +0x1B active, +0x1C state

# callback2 function address (thumb bit cleared) -> game mode.
# Addresses from pret pokefirered rev0 symbol table (as shipped by pokebot-gen3).
CB2_MODES = {
    0x080565B4: "overworld",        # CB2_Overworld
    0x080565A8: "overworld",        # CB2_OverworldBasic
    0x08011100: "battle",           # BattleMainCB2
    0x0800FD9C: "battle_starting",  # CB2_InitBattle
    0x08010508: "battle_starting",  # CB2_HandleStartBattle
    0x0807FB40: "battle_ending",    # CB2_EndWildBattle
    0x08078914: "title",            # CB2_InitTitleScreen
    0x08078B9C: "title",            # CB2_TitleScreenRun
    0x0800C2D4: "main_menu",        # CB2_MainMenu
    0x0805671C: "map_change",       # CB2_LoadMap
    0x0805674C: "map_change",       # CB2_LoadMap2
    0x080C9BFC: "map_change",       # CB2_DoChangeMap
    0x080566A4: "whiteout",         # CB2_WhiteOut
    0x08107EE0: "bag_menu",         # CB2_BagMenuRun
    0x0811EBA0: "party_menu",       # CB2_UpdatePartyMenu
    0x0811EBD0: "party_menu",       # CB2_InitPartyMenu
    0x0808CDC4: "storage",          # CB2_PokeStorage
    0x0809D9E0: "naming",           # CB2_LoadNamingScreen
    0x0809FB70: "naming",           # CB2_NamingScreen
    0x080CE710: "evolution",        # CB2_EvolutionSceneUpdate
    0x08047044: "egg_hatch",        # CB2_EggHatch_0
    0x08047338: "egg_hatch",        # CB2_EggHatch_1
    0x080EC870: "intro",            # CB2_SetUpIntro
    0x080EC9D4: "intro",            # CB2_Intro
    0x08122D78: "summary",          # CB2_ShowPokemonSummaryScreen
    0x08137EE8: "summary",          # CB2_RunPokemonSummaryScreen
}

# --- SaveBlock1 field offsets (pret global.h) --------------------------------
SB1_POS = 0x00        # Coords16 {s16 x, s16 y}
SB1_LOCATION = 0x04   # WarpData {s8 mapGroup, s8 mapNum, s8 warpId, s16 x, s16 y}
SB1_PARTY_COUNT = 0x34
SB1_PARTY = 0x38      # Pokemon[6], 100 bytes each
SB1_MONEY = 0x290
SB1_COINS = 0x294
SB1_FLAGS = 0xEE0
FLAG_BADGE01_GET = 0x820  # SYS_FLAGS (0x800) + 0x20; badges are flags 0x820..0x827

# --- SaveBlock2 field offsets -------------------------------------------------
SB2_NAME = 0x00
SB2_GENDER = 0x08
SB2_TRAINER_ID = 0x0A
SB2_PLAYTIME = 0x0E   # u16 hours, u8 min, u8 sec, u8 vblanks
SB2_ENCRYPTION_KEY = 0xF20

KEYS = ["A", "B", "SELECT", "START", "RIGHT", "LEFT", "UP", "DOWN", "R", "L"]


class Emulator:
    def __init__(self, rom_path: str | Path, runtime_dir: str | Path, autoload_save: bool = True):
        import mgba.core
        import mgba.gba
        import mgba.image

        self._mgba_image = mgba_image_module = mgba.image
        self.runtime_dir = Path(runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.states_dir = self.runtime_dir / "states"
        self.states_dir.mkdir(exist_ok=True)
        self.shots_dir = self.runtime_dir / "shots"
        self.shots_dir.mkdir(exist_ok=True)

        # Work on a copy: mGBA writes the .sav next to the ROM, and we must
        # never clobber the user's original ROM/save pair.
        src = Path(rom_path).expanduser()
        if not src.exists():
            raise FileNotFoundError(f"ROM not found: {src}")
        dst = self.runtime_dir / "rom.gba"
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            shutil.copy(src, dst)
        src_sav = src.with_suffix(".sav")
        dst_sav = dst.with_suffix(".sav")
        if autoload_save and src_sav.exists() and not dst_sav.exists():
            shutil.copy(src_sav, dst_sav)

        core = mgba.core.load_path(str(dst))
        if core is None:
            raise RuntimeError(f"mGBA could not load ROM: {dst}")
        self.core = core
        self._key_bits = {
            "A": core.KEY_A, "B": core.KEY_B, "SELECT": core.KEY_SELECT,
            "START": core.KEY_START, "RIGHT": core.KEY_RIGHT, "LEFT": core.KEY_LEFT,
            "UP": core.KEY_UP, "DOWN": core.KEY_DOWN, "R": core.KEY_R, "L": core.KEY_L,
        }
        if autoload_save:
            core.autoload_save()
        # Persistent video buffer so screenshot() is always available.
        # NB: mGBA only renders into it if set *before* reset().
        w, h = core.desired_video_dimensions()
        self._video = mgba_image_module.Image(w, h)
        core.set_video_buffer(self._video)
        core.reset()
        self._sb_cache: tuple[int, int] | None = None

    # --- raw memory -----------------------------------------------------------
    def read_bytes(self, address: int, length: int) -> bytes:
        # Fast path: 32-bit bus reads (4x fewer FFI calls) for aligned reads.
        if length >= 16 and address % 4 == 0:
            words = self.core.memory.u32[address:address + length:4]
            return struct.pack(f"<{len(words)}I", *words)[:length]
        return bytes(self.core.memory.u8[address:address + length])

    def video_rgba_bytes(self) -> tuple[int, int, bytes]:
        """Current framebuffer as (width, height, RGBX bytes) for viewers."""
        from mgba._pylib import ffi
        w, h = self._video.width, self._video.height
        return w, h, bytes(ffi.buffer(self._video.buffer)[: w * h * 4])

    def write_bytes(self, address: int, data: bytes) -> None:
        view = self.core.memory.u8
        for i, b in enumerate(data):
            view[address + i] = b

    def read_u16(self, address: int) -> int:
        return struct.unpack("<H", self.read_bytes(address, 2))[0]

    def read_u32(self, address: int) -> int:
        return struct.unpack("<I", self.read_bytes(address, 4))[0]

    def write_u16(self, address: int, value: int) -> None:
        self.write_bytes(address, struct.pack("<H", value & 0xFFFF))

    def write_u32(self, address: int, value: int) -> None:
        self.write_bytes(address, struct.pack("<I", value & 0xFFFFFFFF))

    # --- saveblock pointers (with ASLR) ---------------------------------------
    def saveblock_ptrs(self) -> tuple[int, int] | None:
        """Return (sb1, sb2) current addresses, or None if not started yet."""
        sb1 = self.read_u32(SB1_PTR_ADDR)
        sb2 = self.read_u32(SB2_PTR_ADDR)
        if SB1_BASE <= sb1 < SB1_BASE + 128 and SB2_BASE <= sb2 < SB2_BASE + 128:
            return sb1, sb2
        if self._sb_cache:
            return self._sb_cache
        return self._scan_saveblock_ptrs()

    def _scan_saveblock_ptrs(self) -> tuple[int, int] | None:
        """Fallback: find adjacent IWRAM slots holding (SB1, SB2) pointers
        with the same ASLR offset, and score SB2 by name/trainer-id sanity.
        Exists because there are stale copies of the pointers elsewhere."""
        iwram = self.read_bytes(0x03000000, 0x8000)
        best = None
        for off in range(0, len(iwram) - 8, 4):
            v1, v2 = struct.unpack_from("<II", iwram, off)
            if not (SB1_BASE <= v1 < SB1_BASE + 128 and SB2_BASE <= v2 < SB2_BASE + 128):
                continue
            if (v1 - SB1_BASE) != (v2 - SB2_BASE):
                continue
            sb2_data = self.read_bytes(v2, 0x10)
            pname = decode_string(sb2_data[0:8])
            tid = sb2_data[0x0A:0x0E]
            score = 0
            if pname and all(0x20 <= ord(c) < 0x7F or c.isalpha() for c in pname):
                score += 2
            if tid != b"\x00\x00\x00\x00":
                score += 2
            if best is None or score > best[0]:
                best = (score, v1, v2)
        if best and best[0] > 0:
            self._sb_cache = (best[1], best[2])
            return self._sb_cache
        return None

    # --- dialogue / mode / battle helpers -------------------------------------
    def read_dialogue(self) -> dict | None:
        """Currently displayed message, if a text printer is actively
        printing dialogue/battle text. Gated on the printer's active flag
        (the buffers keep stale text after the box closes)."""
        printers = self.read_bytes(TEXT_PRINTERS, 32 * 0x24)
        for i in range(32):
            base = i * 0x24
            if not printers[base + 0x1B]:
                continue
            cur = struct.unpack_from("<I", printers, base)[0]
            if FIELD_STRING_VAR4 <= cur < FIELD_STRING_VAR4 + 0x3E8:
                text = decode_message(self.read_bytes(FIELD_STRING_VAR4, 0x3E8))
                if text:
                    return {"text": text, "source": "field"}
            if BATTLE_STRING <= cur < BATTLE_STRING + 0x12C:
                text = decode_message(self.read_bytes(BATTLE_STRING, 0x12C))
                if text:
                    return {"text": text, "source": "battle"}
        return None

    def game_mode(self) -> tuple[str, int]:
        cb2 = self.read_u32(G_MAIN + 4)
        return CB2_MODES.get(cb2 - 1, "unknown"), cb2

    # --- structured state -------------------------------------------------------
    def get_state(self) -> dict:
        frame = self.core.frame_counter
        battle_flags = self.read_u32(G_BATTLE_TYPE_FLAGS)
        mode, callback2 = self.game_mode()
        state: dict = {
            "frame": frame,
            "mode": mode,
            "callback2": hex(callback2),
            "in_battle": battle_flags != 0,
            "battle_type_flags": battle_flags,
        }
        dialogue = self.read_dialogue()
        if dialogue:
            state["dialogue"] = dialogue
        if battle_flags:
            state["battle_outcome"] = self.read_bytes(G_BATTLE_OUTCOME, 1)[0]
            battlers = []
            for b in range(4):
                raw = self.read_bytes(G_BATTLE_MONS + b * 0x58, 0x58)
                if any(raw):
                    mon = decode_battle_mon(raw)
                    if mon["species_id"]:
                        battlers.append(mon)
            if battlers:
                state["battle"] = {
                    "player_active": battlers[0],
                    "opponent_active": battlers[1] if len(battlers) > 1 else None,
                    "partners": battlers[2:],
                }

        enemy = []
        for i in range(6):
            raw = self.read_bytes(G_ENEMY_PARTY + i * 100, 100)
            if any(raw):
                mon = decode_mon(raw)
                if mon["species_id"]:
                    enemy.append(mon)
        if enemy:
            state["enemy_party"] = enemy
            state["enemy_count"] = len(enemy)

        ptrs = self.saveblock_ptrs()
        if not ptrs:
            state["game_started"] = False
            return state
        sb1, sb2 = ptrs
        # Pointers are valid from boot; a game has actually started once
        # SB2 holds a nonzero trainer ID (set by New Game / loaded save).
        state["game_started"] = self.read_bytes(sb2 + SB2_TRAINER_ID, 4) != b"\x00\x00\x00\x00"
        if not state["game_started"]:
            return state

        head = self.read_bytes(sb1, SB1_PARTY_COUNT + 1)
        x, y = struct.unpack_from("<hh", head, SB1_POS)
        grp, num, warp = head[SB1_LOCATION], head[SB1_LOCATION + 1], head[SB1_LOCATION + 2]
        party_count = head[SB1_PARTY_COUNT]
        sb2_head = self.read_bytes(sb2, 0x14)
        hours = struct.unpack_from("<H", sb2_head, SB2_PLAYTIME)[0]
        flags = self.read_bytes(sb1 + SB1_FLAGS, 0x108)
        badges = [
            bool(flags[(FLAG_BADGE01_GET + i) // 8] >> ((FLAG_BADGE01_GET + i) % 8) & 1)
            for i in range(8)
        ]

        party = []
        # The LIVE party is gPlayerParty. SB1->playerParty is only the
        # saved representation (synced on save/load): right after receiving
        # the starter, SB1's copy is still zeroed while gPlayerParty holds
        # the mon. Verified empirically on vanilla FireRed.
        party_base = G_PLAYER_PARTY
        for i in range(6):
            raw = self.read_bytes(party_base + i * 100, 100)
            if not any(raw):
                continue
            mon = decode_mon(raw)
            if mon["species_id"]:
                party.append(mon)

        # Money/coins/bag quantities are XORed with SB2's encryptionKey.
        enc_key = self.read_u32(sb2 + SB2_ENCRYPTION_KEY)
        bag = []
        for pocket_off, count in ((0x310, 42), (0x3B8, 30), (0x430, 13), (0x464, 58), (0x54C, 43)):
            slots = self.read_bytes(sb1 + pocket_off, count * 4)
            for i in range(count):
                item_id, qty = struct.unpack_from("<HH", slots, i * 4)
                qty ^= enc_key
                if item_id and qty:
                    bag.append({"item_id": item_id, "name": ITEM_NAMES.get(item_id, f"item#{item_id}"), "qty": qty & 0xFFFF})

        state.update({
            "player": {
                "name": decode_string(sb2_head[SB2_NAME:SB2_NAME + 8]),
                "gender": "female" if sb2_head[SB2_GENDER] else "male",
                "trainer_id": sb2_head[SB2_TRAINER_ID:SB2_TRAINER_ID + 4].hex(),
                "playtime": f"{hours}:{sb2_head[0x10]:02d}:{sb2_head[0x11]:02d}",
                "money": self.read_u32(sb1 + SB1_MONEY) ^ enc_key,
                "coins": (self.read_u16(sb1 + SB1_COINS) ^ enc_key) & 0xFFFF,
                "badges": badges,
            },
            "position": {
                "map_group": grp, "map_num": num, "warp_id": warp, "x": x, "y": y,
                "map_name": MAP_NAMES.get((grp, num)),
            },
            "party_count": len(party),
            "party": party,
            "bag": bag,
        })
        return state

    # --- input / time -----------------------------------------------------------
    frame_callback = None  # optional callable() invoked after every frame (viewers)

    def run_frames(self, n: int) -> None:
        cb = self.frame_callback
        for _ in range(n):
            self.core.run_frame()
            if cb is not None:
                try:
                    cb()
                except Exception:
                    self.frame_callback = None  # viewer died; emulation continues

    def press(self, buttons: list[str], hold_frames: int = 8, settle_frames: int = 0) -> None:
        bits = []
        for b in buttons:
            key = b.upper()
            if key not in self._key_bits:
                raise ValueError(f"unknown button {b!r}; valid: {', '.join(KEYS)}")
            bits.append(self._key_bits[key])
        self.core.set_keys()  # release all (set_keys() with no args = mask 0)
        if bits:
            self.core.set_keys(*bits)
        self.run_frames(hold_frames)
        # NB: clear_keys() with no args is a no-op in mGBA's bindings
        # (it clears the *named* keys); set_keys() releases everything.
        self.core.set_keys()
        if settle_frames:
            self.run_frames(settle_frames)

    def reset(self) -> None:
        self.core.reset()
        self._sb_cache = None

    def _read_position(self, sb1: int) -> tuple[int, int, int, int]:
        head = self.read_bytes(sb1, 8)
        x, y = struct.unpack_from("<hh", head, SB1_POS)
        return head[SB1_LOCATION], head[SB1_LOCATION + 1], x, y

    def navigate(self, direction: str, tiles: int = 1) -> dict:
        """Hold a direction until the player has moved `tiles` tiles
        (the joybus_mcp `navigate` idea: distance in tiles, not frames).
        Stops early on map change or when blocked for 45 frames."""
        key = direction.upper()
        if key not in ("UP", "DOWN", "LEFT", "RIGHT"):
            raise ValueError(f"direction must be UP/DOWN/LEFT/RIGHT, got {direction!r}")
        ptrs = self.saveblock_ptrs()
        if not ptrs:
            raise RuntimeError("game not started; cannot navigate")
        sb1 = ptrs[0]
        start = self._read_position(sb1)
        self.core.set_keys(self._key_bits[key])
        moved = 0
        last = start
        last_change_frame = 0
        frames = 0
        max_frames = tiles * 40 + 300
        outcome = "timeout"
        while frames < max_frames:
            self.core.run_frame()
            frames += 1
            cur = self._read_position(sb1)
            if cur != last:
                if cur[:2] != last[:2]:
                    outcome = "map_changed"
                    last = cur
                    break
                moved += abs(cur[2] - last[2]) + abs(cur[3] - last[3])
                last = cur
                last_change_frame = frames
                if moved >= tiles:
                    outcome = "reached"
                    break
            elif frames - last_change_frame > 45 and frames > 45:
                outcome = "blocked"
                break
        self.core.set_keys()
        self.run_frames(6)
        return {
            "direction": key,
            "tiles_requested": tiles,
            "tiles_moved": moved,
            "outcome": outcome,
            "frames": frames,
            "position": self._read_position(sb1),
        }

    def advance_dialogue(self, timeout_frames: int = 2400) -> dict:
        """Press A through dialogue until no text printer is active
        (agent-oak's advance_dialogue idea). Returns the distinct message
        pages seen. Stops at buttons/prompts only by selecting with A."""
        pages: list[str] = []
        seen: set[str] = set()
        elapsed = 0
        idle = 0
        while elapsed < timeout_frames:
            dlg = self.read_dialogue()
            if dlg is None:
                self.run_frames(20)
                elapsed += 20
                idle += 20
                if idle >= 60:
                    break
                continue
            idle = 0
            # Buffers hold the whole multi-page message; split on page
            # breaks so callers get one entry per displayed page.
            for chunk in dlg["text"].split("\n\n"):
                chunk = chunk.strip()
                if chunk and chunk not in seen:
                    seen.add(chunk)
                    pages.append(chunk)
            self.press(["A"], hold_frames=6, settle_frames=12)
            elapsed += 18
        return {
            "pages": pages,
            "frames_used": elapsed,
            "ended": "dialogue_closed" if idle >= 60 else "timeout",
        }

    # --- savestates / screenshot --------------------------------------------------
    def save_state(self, name: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "state"
        path = self.states_dir / f"{safe}.state"
        raw = self.core.save_raw_state()
        if raw is None:
            raise RuntimeError("mGBA failed to save state")
        path.write_bytes(bytes(raw))
        return path

    def load_state(self, name: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "state"
        path = self.states_dir / f"{safe}.state"
        if not path.exists():
            raise FileNotFoundError(f"no savestate {name!r} in {self.states_dir}")
        ok = self.core.load_raw_state(path.read_bytes())
        if not ok:
            raise RuntimeError(f"mGBA failed to load state {path}")
        self.core.set_video_buffer(self._video)
        self._sb_cache = None
        return path

    def list_states(self) -> list[str]:
        return sorted(p.stem for p in self.states_dir.glob("*.state"))

    def screenshot(self) -> Path:
        ts = time.strftime("%H%M%S")
        path = self.shots_dir / f"shot-{self.core.frame_counter}-{ts}.png"
        with open(path, "wb") as f:
            self._video.save_png(f)
        return path


def diff_snapshots(before: dict, after: dict) -> list[str]:
    """Human/LLM-readable events between two get_state() snapshots."""
    events: list[str] = []
    if not before.get("game_started") and after.get("game_started"):
        events.append(f"game started: player={after['player']['name']!r} money={after['player']['money']}")
    if before.get("in_battle") != after.get("in_battle"):
        events.append("battle started" if after["in_battle"] else "battle ended")
    bp, ap = before.get("position"), after.get("position")
    if bp and ap:
        if (bp["map_group"], bp["map_num"]) != (ap["map_group"], ap["map_num"]):
            events.append(
                f"map changed: ({bp['map_group']},{bp['map_num']})@({bp['x']},{bp['y']})"
                f" -> ({ap['map_group']},{ap['map_num']})@({ap['x']},{ap['y']})"
            )
        elif (bp["x"], bp["y"]) != (ap["x"], ap["y"]):
            events.append(f"moved: ({bp['x']},{bp['y']}) -> ({ap['x']},{ap['y']})")
    if before.get("party_count") != after.get("party_count") and after.get("party_count"):
        events.append(f"party count {before.get('party_count')} -> {after['party_count']}")
    bparty = {m["nickname"]: m for m in before.get("party", [])}
    for mon in after.get("party", []):
        old = bparty.get(mon["nickname"])
        label = f"{mon['nickname']}({mon['species_name']})"
        if old is None:
            events.append(f"party gained {label} Lv{mon['level']} HP {mon['hp']}/{mon['max_hp']}")
            continue
        if old["hp"] != mon["hp"]:
            events.append(f"{label} HP {old['hp']} -> {mon['hp']}")
        if old["level"] != mon["level"]:
            events.append(f"{label} leveled up {old['level']} -> {mon['level']}")
        if old.get("status") != mon.get("status"):
            events.append(f"{label} status {old.get('status')} -> {mon.get('status')}")
    bmoney, amoney = before.get("player", {}).get("money"), after.get("player", {}).get("money")
    if bmoney is not None and amoney is not None and bmoney != amoney:
        events.append(f"money {bmoney} -> {amoney}")
    bb = before.get("player", {}).get("badges")
    ab = after.get("player", {}).get("badges")
    if bb and ab and bb != ab:
        events.append(f"badges {sum(bb)} -> {sum(ab)}")
    benemy = [m["species_name"] for m in before.get("enemy_party", [])]
    aenemy = [m["species_name"] for m in after.get("enemy_party", [])]
    if benemy != aenemy and aenemy:
        events.append(f"enemy party: {aenemy}")
    return events
