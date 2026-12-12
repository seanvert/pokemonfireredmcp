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

from .data import ITEM_NAMES
from .gen3 import decode_mon, decode_string

# --- fixed RAM addresses (US FireRed) ---------------------------------------
SB1_BASE = 0x0202552C           # &gSaveBlock1 (before ASLR offset)
SB2_BASE = 0x02024588           # &gSaveBlock2 (before ASLR offset)
SB1_PTR_ADDR = 0x03005008       # gSaveBlock1Ptr slot in IWRAM
SB2_PTR_ADDR = 0x0300500C       # gSaveBlock2Ptr slot in IWRAM
G_ENEMY_PARTY = 0x0202402C      # gEnemyParty[6]
G_PLAYER_PARTY = 0x02024284     # gPlayerParty[6] (working copy mirrored from SB1)
PARTY_COUNT_ADDRS = 0x02024028  # u8 gPlayerPartyCount, u8 gEnemyPartyCount
G_BATTLE_TYPE_FLAGS = 0x02022B4C  # u32
G_BATTLE_OUTCOME = 0x02022AB8     # u8 (battle_outcome_A)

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
        return bytes(self.core.memory.u8[address:address + length])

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

    # --- structured state -------------------------------------------------------
    def get_state(self) -> dict:
        frame = self.core.frame_counter
        battle_flags = self.read_u32(G_BATTLE_TYPE_FLAGS)
        state: dict = {
            "frame": frame,
            "in_battle": battle_flags != 0,
            "battle_type_flags": battle_flags,
        }
        if battle_flags:
            state["battle_outcome"] = self.read_bytes(G_BATTLE_OUTCOME, 1)[0]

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
            "position": {"map_group": grp, "map_num": num, "warp_id": warp, "x": x, "y": y},
            "party_count": len(party),
            "party": party,
            "bag": bag,
        })
        return state

    # --- input / time -----------------------------------------------------------
    def run_frames(self, n: int) -> None:
        for _ in range(n):
            self.core.run_frame()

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
