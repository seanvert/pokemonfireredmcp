"""Decoding Gen III (FireRed/LeafGreen) structures: strings and Pokemon data.

Pokemon substructures are XOR-encrypted with (personality ^ OT ID) and
permuted (order chosen by personality % 24). Verified empirically on a
vanilla US FireRed ROM: a freshly received Charmander decrypts to
species 4 / Scratch+Growl and the decrypted checksum matches the stored
one byte-for-byte. (Note: Radical Red removes this encryption, which is
why its RAM looks plaintext — vanilla FireRed does not.)
"""
import struct

from .data import CHARMAP, ITEM_NAMES, MOVE_INFO, MOVE_NAMES, SPECIES, SPECIES_STATS

# Substructure order by personality % 24. G=growth, A=attacks, E=EVs/condition, M=misc.
SUBSTRUCT_ORDERS = [
    "GAEM", "GAME", "GEAM", "GEMA", "GMAE", "GMEA",
    "AGEM", "AGME", "AEGM", "AEMG", "AMGE", "AMEG",
    "EGAM", "EGMA", "EAGM", "EAMG", "EMGA", "EMAG",
    "MGAE", "MGEA", "MAGE", "MAEG", "MEGA", "MEAG",
]

NATURES = [
    "Hardy", "Lonely", "Brave", "Adamant", "Naughty",
    "Bold", "Docile", "Relaxed", "Impish", "Lax",
    "Timid", "Hasty", "Serious", "Jolly", "Naive",
    "Modest", "Mild", "Quiet", "Bashful", "Rash",
    "Calm", "Gentle", "Sassy", "Careful", "Quirky",
]

STATUS_BITS = [
    (0x07, "sleep"),  # value = remaining sleep turns (1-7 encoded as turns-... raw count)
    (0x08, "poison"),
    (0x10, "burn"),
    (0x20, "freeze"),
    (0x40, "paralysis"),
    (0x80, "bad_poison"),
]


def decode_string(raw: bytes) -> str:
    """Decode a Gen III internal-charset string (0xFF-terminated, space-padded)."""
    out = []
    for b in raw:
        if b == 0xFF:
            break
        out.append(CHARMAP.get(b, f"<{b:02X}>"))
    return "".join(out).replace("\u3000", " ").rstrip()


# Gen III message control codes (post-expansion buffers: placeholders are
# already substituted by the game before printing).
_CTRL_RENDER = {
    0xFA: "\n\n",  # \l  page break (wait for key)
    0xFB: "\n\n",  # \p  paragraph break (wait for key)
    0xFE: "\n",    # \n  line break
}


def decode_message(raw: bytes) -> str:
    """Decode a full dialogue/battle message buffer with control codes
    rendered as newlines. Returns '' when the buffer is empty."""
    out = []
    for b in raw:
        if b == 0xFF:
            break
        if b in _CTRL_RENDER:
            out.append(_CTRL_RENDER[b])
        elif 0xF0 <= b <= 0xFD:
            continue  # other controls (\u \v colour etc.): drop
        else:
            out.append(CHARMAP.get(b, f"<{b:02X}>"))
    text = "".join(out).replace("\u3000", " ")
    lines = [ln.rstrip() for ln in text.split("\n")]
    return "\n".join(lines).strip()


def decode_battle_mon(data: bytes) -> dict:
    """Decode one 88-byte BattlePokemon (gBattleMons slot). Offsets per
    pret pokemon.h struct BattlePokemon (verified on a live battle)."""
    species_id = struct.unpack_from("<H", data, 0)[0]
    sp = SPECIES.get(species_id)
    moves = []
    for i in range(4):
        mv = struct.unpack_from("<H", data, 0x0C + i * 2)[0]
        if mv:
            moves.append({
                "id": mv,
                "name": MOVE_NAMES.get(mv, f"move#{mv}"),
                "pp": data[0x24 + i],
                "pp_ups": (data[0x3B] >> (2 * i)) & 0x3,
            })
    return {
        "species_id": species_id,
        "species_name": sp["name"].title() if sp else None,
        "national_dex": sp["national"] if sp else None,
        "nickname": decode_string(data[0x30:0x3B]),
        "level": data[0x2A],
        "hp": struct.unpack_from("<H", data, 0x28)[0],
        "max_hp": struct.unpack_from("<H", data, 0x2C)[0],
        "moves": moves,
        "held_item_id": struct.unpack_from("<H", data, 0x2E)[0] or None,
        # statStages is indexed by STAT_* id: [0]=HP (unused), then
        # atk/def/spe/spa/spd/acc/eva at +1..+7. Neutral stage = 6.
        "stat_stages": {
            name: data[0x18 + i + 1] - 6
            for i, name in enumerate(("atk", "def", "spe", "spa", "spd", "acc", "eva"))
        },
        "status1": struct.unpack_from("<I", data, 0x4C)[0],
    }


def species_by_name(name: str | int) -> int:
    """Species by display name ('Charmander'), national dex #, or internal id."""
    if isinstance(name, int):
        # Assume internal id when it can't be a national dex ambiguity-free
        # lookup: values 1..386 exist in both spaces for Gen I, but arena
        # specs should pass names or internal ids; document at call sites.
        return name
    key = name.strip().lower()
    for sid, sp in SPECIES.items():
        if sp["name"].lower() == key:
            return sid
    raise ValueError(f"unknown species {name!r}")


def move_by_name(name: str | int) -> int:
    if isinstance(name, int):
        return name
    key = "".join(c for c in name.strip().upper() if c.isalnum())
    for mid, mname in MOVE_NAMES.items():
        if "".join(c for c in mname.upper() if c.isalnum()) == key:
            return mid
    raise ValueError(f"unknown move {name!r}")


def effectiveness(move_id: int, defender_species: int) -> float:
    """Type effectiveness multiplier of a move against a species (Gen III chart)."""
    from .data import SPECIES_STATS, TYPE_CHART
    atk_type = MOVE_INFO.get(move_id, {}).get("type", 0)
    mul = 1.0
    # pret species_info lists single-type species as {TYPE_X, TYPE_X} — dedupe!
    for dt in dict.fromkeys(SPECIES_STATS[defender_species]["types"]):
        mul *= TYPE_CHART.get((atk_type, dt), 10) / 10
    return mul


# --- encoding (inverse of the decoders above) --------------------------------

_REVERSE_CHARMAP: dict[str, int] = {}
for _code in sorted(CHARMAP):
    _REVERSE_CHARMAP.setdefault(CHARMAP[_code], _code)


def encode_string(text: str, length: int) -> bytes:
    """Encode text into a fixed-width Gen III string field (0xFF-padded)."""
    out = bytearray()
    for ch in text[:length]:
        out.append(_REVERSE_CHARMAP.get(ch, _REVERSE_CHARMAP.get(ch.upper(), 0xFF)))
    out.extend([0xFF] * (length - len(out)))
    return bytes(out[:length])


def exp_for_level(growth: str, level: int) -> int:
    """Cumulative EXP needed to reach `level` (Gen III formulas).
    ERRATIC/FLUCTUATING are approximated with MEDIUM_FAST (unused in duels)."""
    L = level
    if growth == "FAST":
        return int(4 * L ** 3 / 5)
    if growth == "SLOW":
        return int(5 * L ** 3 / 4)
    if growth == "MEDIUM_SLOW":
        return int(6 / 5 * L ** 3 - 15 * L ** 2 + 100 * L - 140)
    return L ** 3  # MEDIUM_FAST (+ approximations)


_NATURE_EFFECTS = [
    None, ("atk", "def"), ("atk", "spe"), ("atk", "spa"), ("atk", "spd"),
    ("def", "atk"), None, ("def", "spe"), ("def", "spa"), ("def", "spd"),
    ("spe", "atk"), ("spe", "def"), None, ("spe", "spa"), ("spe", "spd"),
    ("spa", "atk"), ("spa", "def"), ("spa", "spe"), None, ("spa", "spd"),
    ("spd", "atk"), ("spd", "def"), ("spd", "spe"), ("spd", "spa"), None,
]


def compute_stats(species_id: int, level: int, iv: int = 31, nature_idx: int = 0) -> dict:
    if species_id not in SPECIES_STATS:
        raise ValueError(f"species {species_id} has no stats table entry "
                         "(252-276 are OLD_UNOWN_* dummies, not battlable)")
    base = SPECIES_STATS[species_id]["base"]  # hp atk def spe spa spd
    keys = ["hp", "atk", "def", "spe", "spa", "spd"]
    stats = {}
    stats["hp"] = (2 * base[0] + iv) * level // 100 + level + 10
    for i, k in enumerate(keys[1:], start=1):
        stats[k] = (2 * base[i] + iv) * level // 100 + 5
    eff = _NATURE_EFFECTS[nature_idx]
    if eff:
        up, down = eff
        stats[up] = stats[up] * 11 // 10
        stats[down] = stats[down] * 9 // 10
    return stats


def encode_mon(species_id: int, level: int, moves: list[int], nickname: str | None = None,
               ot_id: int = 0, ot_name: str = "", iv: int = 31, nature_idx: int = 0,
               ability_slot: int = 0, held_item: int = 0) -> bytes:
    """Build a 100-byte party Pokemon struct from a spec. Inverse of decode_mon:
    permutation 0 (GAEM), XOR-encrypted with personality ^ ot_id, valid checksum."""
    info = SPECIES_STATS[species_id]
    stats = compute_stats(species_id, level, iv, nature_idx)
    # personality must satisfy nature (mod 25); permutation 0 chosen (mod 24 == 0)
    personality = next(p for p in range(25 * 24) if p % 25 == nature_idx and p % 24 == 0)
    if nickname is None:
        nickname = SPECIES[species_id]["name"]

    def sub_g():
        b = bytearray(12)
        struct.pack_into("<HHI", b, 0, species_id, held_item, exp_for_level(info["growth"], level))
        b[8] = 0       # pp bonuses
        b[9] = 70      # friendship
        return bytes(b)

    def sub_a():
        b = bytearray(12)
        for i in range(4):
            mv = moves[i] if i < len(moves) else 0
            struct.pack_into("<H", b, i * 2, mv)
            b[8 + i] = MOVE_INFO.get(mv, {}).get("pp", 0) if mv else 0
        return bytes(b)

    def sub_e():
        return bytes(12)

    def sub_m():
        b = bytearray(12)
        iv_word = 0
        for i, bits in enumerate((0, 5, 10, 15, 20, 25)):
            iv_word |= (iv & 0x1F) << bits
        if ability_slot:
            iv_word |= 1 << 31
        struct.pack_into("<I", b, 4, iv_word)
        return bytes(b)

    plain = sub_g() + sub_a() + sub_e() + sub_m()  # GAEM order
    checksum = sum(struct.unpack("<24H", plain)) & 0xFFFF
    key = personality ^ ot_id
    encrypted = bytes(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(plain))

    mon = bytearray(100)
    struct.pack_into("<II", mon, 0, personality, ot_id)
    mon[0x08:0x12] = encode_string(nickname, 10)
    mon[0x12] = 2        # language: English
    mon[0x13] = 0x02     # hasSpecies flag
    mon[0x14:0x1B] = encode_string(ot_name, 7)
    struct.pack_into("<H", mon, 0x1C, checksum)
    mon[0x20:0x50] = encrypted
    mon[0x54] = level
    mon[0x55] = 0xFF     # no mail
    struct.pack_into("<H", mon, 0x56, stats["hp"])
    struct.pack_into("<H", mon, 0x58, stats["hp"])
    struct.pack_into("<HHHHH", mon, 0x5A, stats["atk"], stats["def"], stats["spe"], stats["spa"], stats["spd"])
    return bytes(mon)


def encode_battle_mon(species_id: int, level: int, moves: list[int], nickname: str | None = None,
                      iv: int = 31, nature_idx: int = 0, ability_slot: int = 0, held_item: int = 0) -> bytes:
    """Build an 88-byte BattlePokemon from the same spec as encode_mon."""
    stats = compute_stats(species_id, level, iv, nature_idx)
    if nickname is None:
        nickname = SPECIES[species_id]["name"]
    b = bytearray(0x58)
    struct.pack_into("<H", b, 0x00, species_id)
    struct.pack_into("<HHHHH", b, 0x02, stats["atk"], stats["def"], stats["spe"], stats["spa"], stats["spd"])
    for i in range(4):
        mv = moves[i] if i < len(moves) else 0
        struct.pack_into("<H", b, 0x0C + i * 2, mv)
        b[0x24 + i] = MOVE_INFO.get(mv, {}).get("pp", 0) if mv else 0
    iv_word = 0
    for bits in (0, 5, 10, 15, 20, 25):
        iv_word |= (iv & 0x1F) << bits
    if ability_slot:
        iv_word |= 1 << 31
    struct.pack_into("<I", b, 0x14, iv_word)
    b[0x18:0x20] = bytes([6] * 8)  # statStages[STAT_HP..STAT_EVASION]: DEFAULT_STAT_STAGE=6
    struct.pack_into("<H", b, 0x28, stats["hp"])
    b[0x2A] = level
    b[0x2B] = 70
    struct.pack_into("<H", b, 0x2C, stats["hp"])
    struct.pack_into("<H", b, 0x2E, held_item)
    b[0x30:0x3B] = encode_string(nickname, 11)
    return bytes(b)


def _decrypt_substructs(data: bytes) -> tuple[bytes, dict[str, bytes], int, int]:
    personality, ot_id = struct.unpack_from("<II", data, 0)
    key = personality ^ ot_id
    plain = bytes(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(data[0x20:0x50]))
    order = SUBSTRUCT_ORDERS[personality % 24]
    subs = {order[i]: plain[i * 12:(i + 1) * 12] for i in range(4)}
    return plain, subs, personality, ot_id


def patch_party_mon(raw: bytes, hp: int | None = None, status: int | None = None,
                    pp_list: list[int] | None = None) -> bytes:
    """Return a copy of a 100-byte party mon with hp/status/PP updated
    (re-encrypting substructures; plain fields written directly)."""
    mon = bytearray(raw)
    if pp_list is not None:
        personality, ot_id = struct.unpack_from("<II", mon, 0)
        key = personality ^ ot_id
        plain = bytearray(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(mon[0x20:0x50]))
        order = SUBSTRUCT_ORDERS[personality % 24]
        a_off = order.index("A") * 12
        for i, pp in enumerate(pp_list):
            plain[a_off + 8 + i] = pp & 0xFF
        mon[0x20:0x50] = bytes(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(plain))
        checksum = sum(struct.unpack("<24H", bytes(plain))) & 0xFFFF
        struct.pack_into("<H", mon, 0x1C, checksum)
    if hp is not None:
        struct.pack_into("<H", mon, 0x56, hp)
    if status is not None:
        struct.pack_into("<I", mon, 0x50, status)
    return bytes(mon)


def battle_mon_from_party(raw: bytes) -> bytes:
    """Convert a 100-byte party mon into an 88-byte BattleMon, mirroring
    the engine's own party->battle copy (stats/PP/IVs/nickname carried over)."""
    _, subs, personality, ot_id = _decrypt_substructs(raw)
    g, a, misc = subs["G"], subs["A"], subs["M"]
    b = bytearray(0x58)
    struct.pack_into("<H", b, 0x00, struct.unpack_from("<H", g, 0)[0])          # species
    b[0x02:0x0C] = raw[0x5A:0x64]                                                # atk def spe spa spd
    b[0x0C:0x14] = a[0:8]                                                        # moves
    b[0x14:0x18] = misc[4:8]                                                     # IV word
    b[0x18:0x20] = bytes([6] * 8)                                                # stat stages neutral
    b[0x20] = 0                                                                  # ability (filled by engine from species)
    struct.pack_into("<H", b, 0x21, 0)                                           # types placeholder
    b[0x24:0x28] = a[8:12]                                                       # PP
    struct.pack_into("<H", b, 0x28, struct.unpack_from("<H", raw, 0x56)[0])     # hp
    b[0x2A] = raw[0x54]                                                          # level
    b[0x2B] = g[9]                                                               # friendship
    struct.pack_into("<H", b, 0x2C, struct.unpack_from("<H", raw, 0x58)[0])     # maxHP
    struct.pack_into("<H", b, 0x2E, struct.unpack_from("<H", g, 2)[0])          # held item
    b[0x30:0x3B] = raw[0x08:0x13]                                                # nickname (11B incl terminator area)
    b[0x3B] = g[8]                                                               # pp bonuses
    b[0x3C:0x43] = raw[0x14:0x1B]                                                # OT name
    struct.pack_into("<I", b, 0x44, struct.unpack_from("<I", g, 4)[0])          # exp
    struct.pack_into("<I", b, 0x48, personality)
    struct.pack_into("<I", b, 0x4C, struct.unpack_from("<I", raw, 0x50)[0])     # status1
    struct.pack_into("<I", b, 0x54, ot_id)
    return bytes(b)


def _status_name(status: int) -> str | None:
    if status == 0:
        return None
    names = []
    if status & 0x07:
        names.append(f"sleep({status & 0x07})")
    for mask, name in STATUS_BITS[1:]:
        if status & mask:
            names.append(name)
    return "+".join(names) if names else None


def decode_mon(data: bytes) -> dict:
    """Decode one 100-byte Pokemon struct (party format) into a plain dict."""
    personality, ot_id = struct.unpack_from("<II", data, 0)
    nickname = decode_string(data[0x08:0x12])
    ot_name = decode_string(data[0x14:0x1B])
    order = SUBSTRUCT_ORDERS[personality % 24]
    key = personality ^ ot_id
    plain = bytes(b ^ ((key >> (8 * (i % 4))) & 0xFF) for i, b in enumerate(data[0x20:0x50]))
    subs = {order[i]: plain[i * 12:(i + 1) * 12] for i in range(4)}

    g, a, ev, misc = subs["G"], subs["A"], subs["E"], subs["M"]
    species_id = struct.unpack_from("<H", g, 0)[0]
    held_item = struct.unpack_from("<H", g, 2)[0]
    exp = struct.unpack_from("<I", g, 4)[0]
    moves_raw = struct.unpack_from("<4H", a, 0)
    pp_bonuses = g[8]  # PP-bonus byte is in the Growth substructure, not Attacks
    pps = list(a[8:12])
    iv_word = struct.unpack_from("<I", misc, 4)[0]
    ivs = {
        "hp": iv_word & 0x1F,
        "atk": (iv_word >> 5) & 0x1F,
        "def": (iv_word >> 10) & 0x1F,
        "spe": (iv_word >> 15) & 0x1F,
        "spa": (iv_word >> 20) & 0x1F,
        "spd": (iv_word >> 25) & 0x1F,
    }
    poke_species = SPECIES.get(species_id)
    display_name = nickname or (poke_species["name"].title() if poke_species else f"species#{species_id}")

    moves = []
    for i, mv in enumerate(moves_raw):
        if mv == 0:
            continue
        bonus = (pp_bonuses >> (2 * i)) & 0x3
        moves.append({"id": mv, "name": MOVE_NAMES.get(mv, f"move#{mv}"), "pp": pps[i], "pp_ups": bonus})

    return {
        "species_id": species_id,
        "species_name": poke_species["name"].title() if poke_species else None,
        "national_dex": poke_species["national"] if poke_species else None,
        "nickname": display_name,
        "level": data[0x54],
        "hp": struct.unpack_from("<H", data, 0x56)[0],
        "max_hp": struct.unpack_from("<H", data, 0x58)[0],
        "status": _status_name(struct.unpack_from("<I", data, 0x50)[0]),
        "moves": moves,
        "held_item": ITEM_NAMES.get(held_item) if held_item else None,
        "held_item_id": held_item or None,
        "experience": exp,
        "nature": NATURES[personality % 25],
        "ability_slot": 1 if (iv_word >> 31) & 1 else 0,
        "is_egg": bool((iv_word >> 30) & 1),
        "ivs": ivs,
        "evs": {"hp": ev[0], "atk": ev[1], "def": ev[2], "spe": ev[3], "spa": ev[4], "spd": ev[5]},
        "ot_name": ot_name,
        "personality": personality,
    }
