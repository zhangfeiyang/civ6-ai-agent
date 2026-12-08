# Multi-Agent Architecture & Engineering Notes (`civ6-ai-agent`)

This document describes the **v5 Stateless 4-Role Parallel Multi-Agent Architecture** and FireTuner control layer that achieved a **Turn 627 (AD 1462) Deity Domination Victory** in *Civilization VI* (Marathon speed, Babylon, Barbarian Clans + Monopolies & Corporations + Zombie Defense, 31 hours, 0 reloads).

---

## 1. System Topology

```mermaid
flowchart LR
    U["Human Director\n(Strategic Direction)"] --> C["Coordinator\n(Checkpoints & 25-30t Rotations)"]
    C -->|"Spawns / Rotates\nClean Contexts"| E["Executor\n(Exclusive FireTuner Owner)"]
    E -->|"Single-Conn TCP\n127.0.0.1:4318"| G["Civilization VI\n(GameCore_Tuner + InGame Lua VMs)"]
    E -->|"Exports 3 JSON Slices\n(run_state/slice_*.json)"| S1["Tactics Specialist\n(Combat, Recon, Air, Anti-Zombie)"]
    E -->|"slice_economy.json"| S2["Economy Specialist\n(Cities, Eurekas, Civics, Builders)"]
    E -->|"slice_diplomacy.json"| S3["Diplomacy Specialist\n(Deals, Envoys, Clans, Spies, WC)"]
    S1 -->|"[TACTICS T<N>] CLI Orders"| E
    S2 -->|"[ECONOMY T<N>] CLI Orders"| E
    S3 -->|"[DIPLOMACY T<N>] CLI Orders"| E
    R["WGC Recorder\n(Single-Window Background)"] -.->|"Captures Civ 6 Only"| G
```

### Why 4 Agents + Stateless Rotation Instead of 1 Monolithic Agent?

1. **Late-game state explosion:** With 40–63 cities, dozens of combat/civilian units, trade deals, City-States, and Zombie threats, a single LLM agent misses idle units, forgets city builds, or loses situational awareness.
2. **Non-overlapping domain slices:** After each turn, `turn_helper.py` exports `latest_turn_snapshot.json` and splits it into three focused files (`slice_tactics.json`, `slice_economy.json`, `slice_diplomacy.json`). Each specialist sees only its domain and outputs exact copy-pasteable `turn_helper.py` CLI commands.
3. **Zero context rot via 25–30 turn rotation:** Every 25–30 turns (23 full rotations in Run #5, totaling 2,525 board messages), the Coordinator retires the old agents and spawns fresh instances. Because **100% of live ground truth** lives on disk in `run_state/` and `playbook/active_rules_v5.md`, newly spawned agents pick up seamlessly with zero hallucinated history.

---

## 2. FireTuner Dual-VM Bridge & Crash Shield

Civilization VI's built-in FireTuner TCP server (`127.0.0.1:4318`) exposes multiple isolated Lua virtual machines:

| Lua State | Role in `civ6_client.py` | Examples |
| :--- | :--- | :--- |
| **`GameCore_Tuner`** | Read-only state inspection (`read_game`) | Map plots (filtered strictly by `PlayersVisibility[pID]`), cities, units, yields, diplomacy, threats, blockers |
| **`InGame`** | Player UI & game action dispatch (`write_game`) | `UnitManager.RequestOperation`, `CityManager.RequestOperation`, `UI.RequestPlayerOperation`, `UI.RequestAction(ActionTypes.ACTION_ENDTURN)`, popup dismissal |

### Anti-C++-Crash API Guardrails Built Into `turn_helper.py`

During Runs #1–#4, several Civilization VI C++ engine crashes were diagnosed and permanently guarded against inside `turn_helper.py`:

- **`.Index` vs `.Hash` strict separation:** Passing `.Hash` to `APPOINT_GOVERNOR`, `ASSIGN_GOVERNOR`, `PROMOTE_GOVERNOR`, `COMMEMORATE`, `RECRUIT_GREAT_PERSON`, or unit `PROMOTE` crashes the Civ 6 C++ binary. `turn_helper.py` enforces `.Index` for these operations and `.Hash` for policies, governments, buildings, improvements, techs, and civics.
- **City-State parameter guard (`CRASH_SHIELD_BLOCKED`):** `GIVE_INFLUENCE_TOKEN` and `LEVY_MILITARY` require `PARAM_PLAYER_ONE` rather than `PARAM_PLAYER_ID`; `turn_helper.py` blocks malformed raw Lua before sending it to the game.
- **Cross-process file mutex (`civ6_tuner_4318.lock`):** Serializes FireTuner TCP access so concurrent processes never corrupt the socket stream.
- **Strict Fair Play:** All map and unit inspection queries pass through `PlayersVisibility[pID]:IsRevealed(x, y)` / `IsVisible(x, y)` — the AI never cheats with fog-of-war data.

---

## 3. Script-Enforced Hard Invariants (v5)

Instead of relying purely on LLM prompt obedience, critical invariants are enforced in Python before `ACTION_ENDTURN` is allowed:

1. **`ALL-UNITS-ACTED` Hard Gate (`end --strict`):** Refuses to end a turn if any combat/civilian unit still has full movement points (`CRIT:UNMOVED_UNIT`), unless it is actively healing, an active Trader/Spy, or explicitly justified for the current turn via `skip <uid> <REASON>`.
2. **`UNIT_LOST` & `CRITICAL_HP < 45` Circuit Breaker:** Compares the current roster against `prev_units.json` on every turn (excluding expected Builder charge exhaustion) and halts batch execution immediately on any unit loss or critical-HP emergency.
3. **Single-Connection `batch` Execution:** Executes an entire turn's moves, shots, builds, deals, and `end --strict` over one persistent TCP connection, minimizing latency and ensuring atomic snapshot export.
4. **Safe Auto-Next-Turn (`--auto-next N --stop-turn T`):** On genuinely quiet Marathon turns (zero blockers, zero wars, zero visible hostiles/Zombies, zero HP changes, zero newly healed/promotable units, zero tech/civic/city/deal deltas), advances automatically at ~1–2s/turn without waking the LLM swarm, halting immediately on any event.
5. **Offline SQLite Ground-Truth Lookup (`unitstats`):** Reads Civ 6's local `DebugGameplay.sqlite` directly so agents never guess unit ranges, combat strength, strategic resource upkeep, or Eureka triggers.

---

## 4. Evolution Across Attempts (Runs 1–5)

Every major rule in `playbook/active_rules_v5.md` was forged from concrete failures in earlier runs:

| Attempt | Outcome | Key Engineering Takeaway |
| :--- | :--- | :--- |
| **Game 1** | Defeated on Turn 27 (Khmer) | Early military defense & barbarian/neighbor threat tracking |
| **Run #1** | Stopped by user at Turn 202 | Automated popup dismissal; eliminated manual per-popup fixes |
| **Run #2** | Stopped by user at Turn 215 | Formalized Ironclad Rules (`IR-*`) and structured turn-helper commands |
| **Run #3** | Stopped by user at Turn 327 | Eliminated snapshot blindspots, added batch CLI & heartbeat liveness |
| **Run #4** | Stopped by user at Turn 189 | Adopted 3-slice state export, `ALL-UNITS-ACTED` hard gate, and 25–30t stateless rotation |
| **Run #5** | **Turn 627 (AD 1462) Domination Victory** | Added `IR-15` (Zombies CAN raze captured capitals, learned at T302), `IR-18` (no embarked land sieges, learned at T572), `IR-19` (no blind multi-hex capture paths through storms/barricades, learned at T624) |
