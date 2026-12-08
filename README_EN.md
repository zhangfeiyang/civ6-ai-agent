# Civ6 AI Agent — Multi-Agent Automation Framework for *Civilization VI*

[中文 README](./README.md) | [Architecture & Engineering Notes](./playbook/architecture.md) | [Run #5 Ruleset](./playbook/active_rules_v5.md) | [Babylon Bomber Beeline](./playbook/bomber_beeline_playbook.md)

An open-source automation engine and **stateless 4-role parallel multi-agent architecture** built on top of *Civilization VI*'s native FireTuner TCP interface. Designed iteratively with Gemini, the framework autonomously achieved a **Deity Domination Victory** under **Marathon speed + Zombie Defense + Barbarian Clans + Monopolies & Corporations** with **zero fog-of-war cheating** and **zero save reloads**.

---

## Verified Run #5 Benchmark

| Metric | Verified Result |
| :--- | :--- |
| **Game Setup** | Babylon (Hammurabi) · Deity · Marathon (`300%` cost) · Zombie Defense + Barbarian Clans + Monopolies & Corporations |
| **Deity AI Bonuses** (from `Leaders.xml`) | `+80%` Production & Gold, `+32%` Science / Culture / Faith, extra starting units & combat bonus |
| **Outcome** | **Turn 627 (AD 1462) Domination Victory** |
| **Wall-Clock Time** | **~31 hours**, **0 save reloads** |
| **Final Empire** | **63 cities** · Score **2,467** · Military Strength **3,239** |
| **Loss Discipline** | **0 aircraft lost** · **0 naval vessels lost** · **0 AI Spaceports built** |
| **Swarm Coordination** | **2,525** board messages in Run #5 across **23** stateless context rotations |
| **Iteration History** | 6 total games: Game 1 defeated T27 (Khmer); Runs 1–4 halted by the human director at T202 / T215 / T327 / T189 to upgrade tooling & architecture; Run #5 won at T627 |

---

## Key Features

- **Zero-Dependency Core Engine (`civ6_ai/`):** Pure Python standard library implementation of the FireTuner binary protocol, cross-process mutex lock (`civ6_tuner_4318.lock`), single-connection `batch` execution, and 40+ game commands.
- **Dual-VM Lua Bridge + Anti-Crash Shield:** Reads state strictly through `GameCore_Tuner` (respecting `PlayersVisibility[pID]` fog of war) and issues player actions through `InGame`. Guards against known Civ 6 C++ segfaults (`.Index` vs `.Hash` API validation and `PARAM_PLAYER_ONE` checks).
- **Stateless 3-Slice State Export:** Splits `latest_turn_snapshot.json` into `slice_tactics.json`, `slice_economy.json`, and `slice_diplomacy.json` so parallel specialist agents only consume domain-relevant live state and can be cleanly rotated every 25–30 turns without losing continuity.
- **Script-Enforced Hard Invariants:**
  - `end --strict` enforces **ALL-UNITS-ACTED** (blocks ending the turn if any unit has full moves remaining without an explicit `skip <uid> <REASON>`).
  - Automatic **`UNIT_LOST` & `CRITICAL_HP < 45` circuit breaker** via `prev_units.json` diffing.
  - **Safe Auto-Next-Turn** (`--auto-next N --stop-turn T`) fast-forwards genuinely empty peaceful Marathon turns at ~1–2s/turn and immediately halts on any alert, contact, hostile sighting, or state delta.
  - **Offline SQLite Ground-Truth Query (`unitstats`)** reads local `DebugGameplay.sqlite` so agents never hallucinate unit stats or Eureka requirements.
- **Occlusion-Proof Single-Window Recorder (`recorder/`):** Pure-`ctypes`/`comtypes` Windows Graphics Capture (WGC) with `PrintWindow` fallback records only the Civ 6 window even when occluded, writing crash-safe segmented `.mkv` + WASAPI `.wav` files.

---

## Quick Start

### 1. Enable FireTuner in *Civilization VI*

Edit `AppOptions.txt` (Windows: `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\AppOptions.txt`) while the game is closed:

```text
EnableTuner 1
```

Launch *Civilization VI* and load/start a game (FireTuner listens on `127.0.0.1:4318`).

### 2. Inspect & Control via CLI (Python 3.10+, stdlib only)

```bash
# Verify FireTuner handshake
python -m civ6_ai.civ6_client

# Print concise turn summary
python -m civ6_ai.turn_helper summary

# Export full snapshot + 3 specialist slices to ./run_state/
python -m civ6_ai.turn_helper snapshot

# Query local Civ 6 DebugGameplay.sqlite for ground-truth stats
python -m civ6_ai.turn_helper unitstats UNIT_BOMBER

# Execute batched commands over one TCP connection with strict pre-endturn guardrails
python -m civ6_ai.turn_helper batch --cmds "build 65536 BUILDING_MONUMENT ;; move 1001 42 18 ;; skip 1002 GARRISON_DEFENSE ;; end --strict --auto-next 5 --stop-turn 50"
```

### 3. Run Offline Unit Tests

```bash
python tests/test_turn_helper.py
```

### 4. Optional: Background Single-Window Recorder (Windows)

```powershell
pip install -r recorder\requirements.txt
powershell -ExecutionPolicy Bypass -File recorder\start_record.ps1
powershell -ExecutionPolicy Bypass -File recorder\stop_record.ps1
powershell -ExecutionPolicy Bypass -File recorder\remux_to_mp4.ps1 -Latest
```

---

## Disclaimer & License

This is an independent open-source research and automation project and is not affiliated with Firaxis Games, 2K, or Take-Two Interactive. No copyrighted *Civilization VI* assets or game data files are included in this repository.

Licensed under the [MIT License](./LICENSE).
