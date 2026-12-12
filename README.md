# firered-mcp

An MCP server that lets an agent play **Pokémon FireRed** — by feeding it
**decoded RAM state instead of screenshots**.

Why: an LLM staring at 240×160 frames has to OCR text boxes, recognize
sprites, and guess coordinates. The emulator already knows all of that
exactly, in memory. So the loop becomes:

```
press("A")        -> {"events": ["moved: (6,6) -> (6,7)"], "state": {...}}
wait_until("battle_started")   -> blocks until a battle actually begins
get_state()       -> party, HP, moves+PP, position, money, badges, enemy...
```

No image tokens, no frame polling, exact numbers.

## How it works

- **Emulator**: [mGBA](https://mgba.io/) via its official Python bindings
  (`mgba` on PyPI, CPython 3.10/3.11 wheels only — hence the Python pin),
  headless, frame-stepped.
- **State**: reads GBA RAM directly.
  - SaveBlocks are ASLR-shifted at runtime, so `gSaveBlock1Ptr` /
    `gSaveBlock2Ptr` are dereferenced from their IWRAM slots
    (`0x03005008` / `0x0300500C`) with a validated pointer-scan fallback.
  - Pokémon substructures are XOR-decrypted with `personality ^ OT ID`
    and un-permuted (personality % 24). Verified on vanilla FireRed: a
    fresh Charmander decrypts to species 4 / Scratch+Growl with matching
    checksum. Species/move/item names generated from the decomp's tables
    (`src/firered_mcp/data.py`).
  - Live party is `gPlayerParty` (fixed address); SB1's copy is only the
    saved representation, synced on save/load. Enemy party: `gEnemyParty`.
  - Money/coins/bag quantities are XORed with SB2's `encryptionKey`.
  - Battle detection: `gBattleTypeFlags`.
  - (mGBA gotcha: `clear_keys()` with no args is a no-op in its Python
    bindings — buttons stay held and `JOY_NEW` never re-fires. `press()`
    releases with `set_keys()` instead.)
- **Diffs**: every action tool returns `events` — a compact list of what
  changed (`moved`, `map changed`, `X HP 20 -> 14`, `leveled up`,
  `battle started`, `money ...`) computed server-side between snapshots.
- **Safety**: the ROM (and its `.sav`, if any) is copied into
  `runtime/` first; your originals are never written to.
- mGBA's C logger writes to stdout, which is the MCP transport — the
  server parks fd 1 on `/dev/null` and gives the transport a dup'd fd.

## Run

You need a Pokémon FireRed (US) ROM — bring your own dump.

```bash
uv sync            # creates .venv with Python 3.11 + mgba + mcp
export FIRERED_ROM=/path/to/Pokemon\ FireRed.gba
uv run firered-mcp
```

`FIRERED_RUNTIME` (default `./runtime`) holds the ROM copy, savestates
(`states/`), screenshots (`shots/`) and the in-game `.sav` that mGBA
maintains for the copy.

### MCP client config

```json
{
  "mcpServers": {
    "firered": {
      "command": "uv",
      "args": ["run", "--directory", "/home/arch/projetos/pokemonfireredmcp", "firered-mcp"],
      "env": { "FIRERED_ROM": "/path/to/Pokemon FireRed.gba" }
    }
  }
}
```

## Tools

| Tool | What it does |
|---|---|
| `get_state(compact=True)` | Decoded state: game mode (from `gMain.callback2`), current dialogue text, player (name, money, badges, playtime), position (map name + group/num, x, y), party (species, national dex #, nickname, level, HP, status, moves+PP, held item, nature), enemy party + active battlers in battle, frame |
| `press(buttons, hold_frames=8, settle_frames=24)` | Tap/hold `A B START SELECT UP DOWN LEFT RIGHT L R` (list = combo), returns `{events, state}` |
| `advance(frames=60)` | Run frames with no input (let text print / animations play), returns events+state |
| `wait_until(condition, timeout_frames=3600)` | Run until a state condition: `any_change`, `position_changed`, `map_changed`, `battle_started`, `battle_ended`, `hp_changed`, `party_changed`, `money_changed` |
| `navigate(direction, tiles=1)` | Walk UP/DOWN/LEFT/RIGHT for a number of *tiles* (measured from RAM position); stops if blocked or the map changes |
| `advance_dialogue(timeout_frames=2400)` | Press A through the current conversation until the text box closes; returns every dialogue page seen (field or battle text from RAM) |
| `read_memory(address, length=64)` | Raw RAM read (hex) — escape hatch, ≤4096 bytes |
| `write_memory(address, hex_value)` | Raw RAM write — warp/heal/corrupt at will |
| `save_state(name)` / `load_state(name)` / `list_states()` | Full emulator savestates in `runtime/states/` |
| `reset()` | Power-cycle to the title screen |
| `screenshot()` | Saves a PNG to `runtime/shots/` and returns the path (for humans; not sent to the model) |

## Prior art (standing on shoulders)

This project deliberately reuses what the community already figured out:

- **[pret/pokefirered](https://github.com/pret/pokefirered)** — decompilation
  struct layouts (`SaveBlock1/2`, `Pokemon`, `BattlePokemon`, `Window`),
  species/move/item tables, `map_groups.json` map names.
- **[40Cakes/pokebot-gen3](https://github.com/40Cakes/pokebot-gen3)** — the
  mature mGBA-Python shiny bot. Borrowed: pret `.sym` symbol tables for
  exact addresses (rev0 == our ROM's version byte 0), and the
  `gMain.callback2` → game-mode detection trick.
- **[tandalesc/joybus_mcp](https://github.com/tandalesc/joybus_mcp)** — GBA
  MCP server. Borrowed: FireRed dialog buffer address (`gStringVar4`),
  `BattlePokemon` field offsets (cross-checked vs pret), and the
  `navigate(direction, tiles)` tool shape.
- **[kondrauer/agent-oak](https://github.com/kondrauer/agent-oak)** — LLM
  plays Pokémon Red from structured state over MCP. Borrowed: the
  `advance_dialogue` tool idea and the general "state diffs, not
  screenshots" design validation.

## Caveats / not yet

- Dialogue *text* is decoded from RAM (field `gStringVar4` / battle
  `gDisplayedStringBattle`, gated on the active text printer), but menu
  cursors (YES/NO prompts, battle command/move selection) are not yet
  decoded — the agent picks by pressing directions/A and watching state
  diffs. `advance_dialogue` selects YES-by-default like a human mashing A.
- Addresses target US FireRed (BPRE). ROM hacks that keep the vanilla
  layout mostly work structurally (a Radical Red savestate decodes
  position/party slots), but Radical Red *removes* the Pokémon XOR
  encryption and expands species/move/item tables, so names/values from
  a hack won't match its content. Vanilla tables are embedded.
- One game instance per server process. Run two servers (different
  `FIRERED_RUNTIME`) for two parallel playthroughs.
