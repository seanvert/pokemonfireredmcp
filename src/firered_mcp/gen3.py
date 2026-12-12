"""Decoding Gen III (FireRed/LeafGreen) structures: strings and Pokemon data.

Pokemon substructures are XOR-encrypted with (personality ^ OT ID) and
permuted (order chosen by personality % 24). Verified empirically on a
vanilla US FireRed ROM: a freshly received Charmander decrypts to
species 4 / Scratch+Growl and the decrypted checksum matches the stored
one byte-for-byte. (Note: Radical Red removes this encryption, which is
why its RAM looks plaintext — vanilla FireRed does not.)
"""
import struct

from .data import CHARMAP, ITEM_NAMES, MOVE_NAMES, SPECIES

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
        "status1": struct.unpack_from("<I", data, 0x4C)[0],
    }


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
