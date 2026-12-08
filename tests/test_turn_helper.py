import glob, json, os, sys, tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from civ6_ai import turn_helper as th


def _has_local_sqlite():
    env_db = os.environ.get("CIV6_SQLITE_PATH")
    if env_db and os.path.isfile(env_db):
        return True
    return bool(
        glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Firaxis Games\Sid Meier*Civilization VI*\Cache\DebugGameplay.sqlite"))
        or glob.glob(os.path.expanduser("~/Library/Application Support/Sid Meier's Civilization VI/Cache/DebugGameplay.sqlite"))
        or glob.glob(os.path.expanduser("~/.local/share/aspyr-media/Sid Meier's Civilization VI/Cache/DebugGameplay.sqlite"))
    )


def run_tests():
    # Test 1: Offline SQLite unitstats (runs automatically when Civ 6 DebugGameplay.sqlite is installed)
    if _has_local_sqlite():
        assert th.unitstats_cmd("UNIT_BOMBER") is True
        assert th.unitstats_cmd("UNIT_BIPLANE") is True
        assert th.unitstats_cmd("UNIT_ARTILLERY") is True
        assert th.unitstats_cmd("TECH_FLIGHT") is True
    else:
        print("[SKIP] Local Civ 6 DebugGameplay.sqlite not found; skipping Test 1.")

    # Test 2: ALL-UNITS-ACTED verification
    snap = {
        "schema_version": 5,
        "meta": {"turn": 15, "game_speed": "GAMESPEED_MARATHON", "speed_mult": 300, "faith": 450, "faith_per_turn": 12.0, "gold": 200, "gpt": 10},
        "techs": {"count": 2, "unlocked": ["TECH_MINING", "TECH_APPRENTICESHIP"]},
        "civics": {"count": 2, "policies": ["POLICY_DISCIPLINE"], "policy_slots": [{"slot": 0, "policy": "POLICY_DISCIPLINE"}], "unlocked": ["CIVIC_CODE_OF_LAWS"]},
        "resources": {"strategic": {"RESOURCE_OIL": {"amount": 0, "per_turn": 0, "cap": 70}}, "luxury": {}},
        "cities": [{"id": 65536, "name": "Babylon", "x": 10, "y": 10, "pop": 6, "hp": 200, "max_hp": 200, "walls": 0, "max_walls": 0, "defense": 35, "loyalty": 100, "loyalty_per_turn": 20, "prod": "UNIT_MAN_AT_ARMS", "districts": ["DISTRICT_CITY_CENTER"], "pillaged_districts": [], "pillaged_buildings": []}],
        "units": [
            {"id": 101, "type": "UNIT_WARRIOR", "x": 11, "y": 10, "moves": 2.0, "max_moves": 2.0, "hp": 100, "max_hp": 100, "charges": 0, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE"},
            {"id": 102, "type": "UNIT_SCOUT", "x": 12, "y": 12, "moves": 0.0, "max_moves": 3.0, "hp": 100, "max_hp": 100, "charges": 0, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE"},
            {"id": 103, "type": "UNIT_TRADER", "x": 13, "y": 10, "moves": 2.0, "max_moves": 2.0, "hp": 100, "max_hp": 100, "charges": 0, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE"},
            {"id": 104, "type": "UNIT_ARCHER", "x": 10, "y": 10, "moves": 2.0, "max_moves": 2.0, "hp": 60, "max_hp": 100, "charges": 0, "fortify_turns": 1, "trader_idle": False, "spy_op": "NONE"},
            {"id": 105, "type": "UNIT_MAN_AT_ARMS", "x": 14, "y": 10, "moves": 2.0, "max_moves": 2.0, "hp": 32, "max_hp": 100, "charges": 0, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE"},
            {"id": 106, "type": "UNIT_BUILDER", "x": 10, "y": 11, "moves": 1.0, "max_moves": 2.0, "hp": 100, "max_hp": 100, "charges": 2, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE"},
        ],
        "unit_alerts": {"lost_units": [], "critical_hp": [], "unmoved_units": []},
        "majors": [], "visible_units": [], "visible_cities": [], "barbarian_camps": [], "barbarian_clans": [],
        "pillaged_improvements": [], "captured_cities_pending": [], "governors": {"available_titles": 0}, "great_people": [],
    }
    unmoved, partial = th.compute_unmoved_units(snap, skips_map={})
    unmoved_ids = {u["id"] for u in unmoved}
    assert unmoved_ids == {101, 105}, f"Expected {{101, 105}}, got {unmoved_ids}"
    assert {u["id"] for u in partial} == {106}, f"Expected partial {{106}}, got {partial}"

    # Skip 101 with valid reason -> only 105 left
    unmoved2, _ = th.compute_unmoved_units(snap, skips_map={"101": "GARRISON_DEFENSE"})
    assert {u["id"] for u in unmoved2} == {105}

    # Test 3: UNIT_LOST + CRITICAL_HP delta tracker
    with tempfile.TemporaryDirectory() as td:
        lost0, crit0 = th.check_unit_deltas(snap, td, update_prev=True)
        assert lost0 == []
        assert len(crit0) == 1 and crit0[0]["id"] == 105

        # Next turn: 105 dies, 106 builder uses last charge (charges=1 -> gone, NOT lost!)
        snap_t16 = json.loads(json.dumps(snap))
        snap_t16["meta"]["turn"] = 16
        # Set prev builder charges to 1 first
        prev_p = os.path.join(td, "prev_units.json")
        pd = json.load(open(prev_p))
        pd["units"]["106"]["charges"] = 1
        json.dump(pd, open(prev_p, "w"))

        snap_t16["units"] = [u for u in snap_t16["units"] if u["id"] not in (105, 106)]
        lost1, crit1 = th.check_unit_deltas(snap_t16, td, update_prev=True)
        assert len(lost1) == 1 and lost1[0]["id"] == 105, f"Expected 105 lost, got {lost1}"
        assert crit1 == []

        # Test 4: Bomber beeline + Empire audit + 3-Slice export
        bs, ea = th.compute_bomber_and_audit(snap)
        assert bs["speed_mult"] == 3.0
        assert "450/1800" in bs["faith_for_naturalist"]
        assert bs["stages"]["S1_MINING"] is True and bs["stages"]["S3_APPRENTICESHIP"] is True and bs["stages"]["S2_BRONZE_IRON"] is False
        assert any("BLANK_CITY" in a for a in ea)
        snap["bomber_beeline"] = bs
        snap["empire_audit"] = ea
        snap["unit_alerts"] = {"lost_units": lost1, "critical_hp": crit0, "unmoved_units": unmoved}
        warns = th.compute_pre_endturn_warnings(snap, skips_map={}, allow_unmoved=False)
        crit_tags = [w[1].split("|")[0] for w in warns if w[0] == "CRIT"]
        assert "UNIT_LOST" in crit_tags and "UNIT_CRITICAL_HP" in crit_tags and "UNMOVED_UNIT" in crit_tags

        th.write_role_slices(snap, td)
        for fn in ("slice_tactics.json", "slice_economy.json", "slice_diplomacy.json"):
            fp = os.path.join(td, fn)
            assert os.path.exists(fp) and os.path.getsize(fp) > 100
            obj = json.load(open(fp, encoding="utf-8"))
            assert obj["schema"] == 5 and obj["turn"] == 15

    # Test 5: Safe Auto-Next-Turn (`should_auto_next_turn`)
    base_prev = {
        "meta": {
            "turn": 230, "turn_active": True, "gold": 300, "gpt": 20,
            "trade_active": 1, "trade_cap": 1,
            "researching_tech": "TECH_SHIPBUILDING", "progressing_civic": "CIVIC_DEFENSIVE_TACTICS",
        },
        "can_end_turn": True,
        "blockers": [],
        "era": {"current_era": 2},
        "techs": {"count": 20, "unlocked": ["TECH_MINING"]},
        "civics": {"count": 10, "policy_unlock_cost": 180, "policy_slots": [{"slot": 0, "policy": "POLICY_DISCIPLINE"}]},
        "cities": [{
            "id": 65536, "name": "Babylon", "x": 35, "y": 46, "pop": 8, "hp": 200, "max_hp": 200,
            "walls": 0, "max_walls": 0, "prod": "BUILDING_RUHR_VALLEY",
            "pillaged_districts": [], "pillaged_buildings": [],
        }],
        "units": [
            {"id": 201, "type": "UNIT_MAN_AT_ARMS", "x": 35, "y": 46, "moves": 2.0, "max_moves": 2.0, "hp": 60, "max_hp": 100, "charges": 0, "fortify_turns": 2, "trader_idle": False, "spy_op": "NONE", "can_promote": False, "can_upgrade": False},
            {"id": 202, "type": "UNIT_TRADER", "x": 36, "y": 46, "moves": 2.0, "max_moves": 2.0, "hp": 100, "max_hp": 100, "charges": 0, "fortify_turns": 0, "trader_idle": False, "spy_op": "NONE", "can_promote": False, "can_upgrade": False},
        ],
        "unit_alerts": {"lost_units": [], "critical_hp": [], "unmoved_units": []},
        "majors": [{"player_id": 10, "civ": "KONGO", "at_war": False}],
        "city_states": [{"player_id": 14, "name": "Kabul", "suzerain_pid": 0}],
        "active_deals": [{"id": 1}],
        "visible_units": [],
        "barbarian_camps": [],
        "pillaged_improvements": [],
        "captured_cities_pending": [],
        "envoys_banked": 0,
        "governors": {"available_titles": 0},
        "great_people": [{"class": "ENGINEER", "individual": "JAMES", "can_recruit": False}],
    }
    # 5a: Truly empty peaceful healing turn (60 -> 80 HP) -> AUTO-CONTINUE
    s_empty = json.loads(json.dumps(base_prev))
    s_empty["meta"]["turn"] = 231
    s_empty["units"][0]["hp"] = 80
    ok, rsn = th.should_auto_next_turn(base_prev, s_empty, stop_turn=235)
    assert ok is True and rsn == "EMPTY_TURN_SAFE", f"Expected True, got {(ok, rsn)}"

    # 5b: Healing unit reaches >= 95 HP -> STOP
    s_healed = json.loads(json.dumps(s_empty))
    s_healed["units"][0]["hp"] = 95
    ok, rsn = th.should_auto_next_turn(base_prev, s_healed, stop_turn=235)
    assert ok is False and rsn.startswith("UNIT_HEALED_READY"), f"Expected UNIT_HEALED_READY, got {(ok, rsn)}"

    # 5c: Visible Zombie/Barb -> STOP
    s_zomb = json.loads(json.dumps(s_empty))
    s_zomb["visible_units"] = [{"player_id": 63, "owner_tag": "ZOMBIE", "type": "UNIT_ZOMBIE", "x": 30, "y": 44, "dist_to_city": 5}]
    ok, rsn = th.should_auto_next_turn(base_prev, s_zomb, stop_turn=235)
    assert ok is False and rsn.startswith("HOSTILE_VISIBLE"), f"Expected HOSTILE_VISIBLE, got {(ok, rsn)}"

    # 5d: Unit can promote -> STOP
    s_promo = json.loads(json.dumps(s_empty))
    s_promo["units"][0]["can_promote"] = True
    ok, rsn = th.should_auto_next_turn(base_prev, s_promo, stop_turn=235)
    assert ok is False and rsn.startswith("UNIT_CAN_PROMOTE"), f"Expected UNIT_CAN_PROMOTE, got {(ok, rsn)}"

    # 5e: Free policy swap / civic / tech / city prod change / stop_turn -> STOP
    s_prod = json.loads(json.dumps(s_empty))
    s_prod["cities"][0]["prod"] = "NONE"
    ok, rsn = th.should_auto_next_turn(base_prev, s_prod, stop_turn=235)
    assert ok is False, f"Expected stop on empty prod, got {(ok, rsn)}"

    s_stop = json.loads(json.dumps(s_empty))
    s_stop["meta"]["turn"] = 235
    ok, rsn = th.should_auto_next_turn(base_prev, s_stop, stop_turn=235)
    assert ok is False and rsn == "STOP_TURN_REACHED:T235", f"Expected STOP_TURN_REACHED, got {(ok, rsn)}"

    s_dmg = json.loads(json.dumps(s_empty))
    s_dmg["units"][0]["hp"] = 50
    ok, rsn = th.should_auto_next_turn(base_prev, s_dmg, stop_turn=235)
    assert ok is False and rsn.startswith("UNIT_TOOK_DAMAGE"), f"Expected UNIT_TOOK_DAMAGE, got {(ok, rsn)}"

    s_pol = json.loads(json.dumps(s_empty))
    s_pol["civics"]["policy_unlock_cost"] = 0
    ok, rsn = th.should_auto_next_turn(base_prev, s_pol, stop_turn=235)
    assert ok is False and rsn == "FREE_POLICY_SWAP_READY", f"Expected FREE_POLICY_SWAP_READY, got {(ok, rsn)}"

    print("ALL_V5_TESTS_PASSED (6/6)!")

if __name__ == "__main__":
    run_tests()
