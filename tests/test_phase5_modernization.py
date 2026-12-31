import ast
from datetime import datetime, timedelta, timezone
import re
import unittest
import yaml
from jinja2.nativetypes import NativeEnvironment


def _env():
    env = NativeEnvironment()
    env.tests["match"] = lambda val, pat: bool(re.match(pat, str(val)))
    env.tests["search"] = lambda val, pat: bool(re.search(pat, str(val)))
    env.filters["bool"] = lambda val: val if isinstance(val, bool) else str(val).strip().lower() in ("true", "1", "yes", "on", "enable")
    return env


def _ha_ctx(states_map=None, now_dt=None):
    states_map = states_map or {}
    now_dt = now_dt or datetime(2026, 12, 22, 8, 0, 0, tzinfo=timezone.utc)

    def _today_at(hms):
        h, m, s = [int(x) for x in str(hms).split(":")]
        return now_dt.replace(hour=h, minute=m, second=s, microsecond=0)

    def _as_dt(val):
        if isinstance(val, datetime):
            return val
        if not val:
            return None
        try:
            dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now_dt.tzinfo or timezone.utc)
            return dt
        except Exception:
            return None

    def _as_ts(val, default=None):
        dt = _as_dt(val)
        if dt is not None:
            return dt.timestamp()
        return default

    return {
        "now": lambda: now_dt,
        "today_at": _today_at,
        "as_datetime": _as_dt,
        "as_local": lambda dt: dt,
        "as_timestamp": _as_ts,
        "states": lambda eid: states_map.get(eid, "unknown"),
        "is_state": lambda eid, val: str(states_map.get(eid)) == str(val),
    }


def _is_ha_truthy(val):
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "on")


class TestPhase5Modernization(unittest.TestCase):
    def setUp(self):
        self.env = _env()

    def test_announce_message_multi_tablet_priority_matrix(self):
        with open("ha-scripts/scripts/announce_message.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        seq = data["announce_message"]["sequence"]
        repeat_vars = seq[1]["repeat"]["sequence"][0]["variables"]
        eff_tpl = self.env.from_string(repeat_vars["effective_mode"])
        speak_tpl = self.env.from_string(repeat_vars["should_speak"])

        # Normal tablet receives routine
        eff = str(eff_tpl.render(raw_mode="Auto", floor_quiet=False)).strip()
        self.assertEqual(eff, "normal")
        self.assertTrue(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="routine", legacy_activator_off=False, holiday_active=False, effective_mode=eff)))

        # Auto Silent (Quiet Time) suppresses routine, PLAYS warning & emergency
        eff_auto_silent = str(eff_tpl.render(raw_mode="Auto", floor_quiet=True)).strip()
        self.assertEqual(eff_auto_silent, "silent")
        self.assertFalse(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="routine", legacy_activator_off=False, holiday_active=False, effective_mode=eff_auto_silent)))
        self.assertTrue(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="warning", legacy_activator_off=False, holiday_active=False, effective_mode=eff_auto_silent)))
        self.assertTrue(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="emergency", legacy_activator_off=False, holiday_active=False, effective_mode=eff_auto_silent)))

        # Muted single tablet suppresses routine + warning, PLAYS emergency
        eff_muted = str(eff_tpl.render(raw_mode="Muted", floor_quiet=False)).strip()
        self.assertEqual(eff_muted, "muted")
        self.assertFalse(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="warning", legacy_activator_off=False, holiday_active=False, effective_mode=eff_muted)))
        self.assertTrue(_is_ha_truthy(speak_tpl.render(in_targets=True, effective_priority="emergency", legacy_activator_off=False, holiday_active=False, effective_mode=eff_muted)))

    def test_robot_vacuum_blueprint_vacuum_only_skips_mop_helpers(self):
        # Load as raw text to ignore !input tags
        with open("ha-blueprints/script/homeassistant/robot_vacuum.yaml", encoding="utf-8") as f:
            raw = f.read()
        self.assertIn("vacuum_only:", raw)
        m = re.search(r"missing_entities: >-\n(.*?)\n\n", raw, re.S)
        self.assertIsNotNone(m)
        tpl = "\n".join(line[8:] for line in m.group(1).splitlines())
        res = str(self.env.from_string(tpl).render(
            queue_text_helper="input_text.ug_rooms_to_clean",
            clean_type_select="none",
            cleangenius_select="none",
            cleaning_mode_select="none",
            is_vacuum_only=True,
        )).strip()
        self.assertEqual(res, "")

    def test_washer_damp_warning_threshold(self):
        with open("ha-scripts/helpers/appliance_eta.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        bs = data["template"][1]["binary_sensor"][0]
        self.assertEqual(bs["default_entity_id"], "binary_sensor.washer_damp_warning")
        now_dt = datetime(2026, 12, 22, 8, 30, 0, tzinfo=timezone.utc)
        self.assertTrue(_is_ha_truthy(self.env.from_string(bs["state"]).render(_ha_ctx({
            "sensor.front_load_washer_current_status": "finished",
            "input_text.washer_finished_time": "07:15",
        }, now_dt))))
        self.assertFalse(_is_ha_truthy(self.env.from_string(bs["state"]).render(_ha_ctx({
            "sensor.front_load_washer_current_status": "finished",
            "input_text.washer_finished_time": "08:00",
        }, now_dt))))
        # Overnight 12.5-hour check: finished 13:00, checked at 01:30 next morning must stay True!
        overnight_dt = datetime(2026, 12, 23, 1, 30, 0, tzinfo=timezone.utc)
        self.assertTrue(_is_ha_truthy(self.env.from_string(bs["state"]).render(_ha_ctx({
            "sensor.front_load_washer_current_status": "finished",
            "input_text.washer_finished_time": "13:00",
        }, overnight_dt))))

    def test_apartment_holiday_mode_tracks_active_apartments(self):
        with open("ha-scripts/helpers/apartment_holiday_modes.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        bs = data["template"][0]["binary_sensor"][0]
        self.assertTrue(_is_ha_truthy(self.env.from_string(bs["state"]).render(_ha_ctx({
            "input_boolean.eg_holiday_marker": "on",
            "input_boolean.og1_holiday_marker": "on",
            "input_boolean.og2_holiday_marker": "on",
        }))))
        self.assertFalse(_is_ha_truthy(self.env.from_string(bs["state"]).render(_ha_ctx({
            "input_boolean.eg_holiday_marker": "on",
            "input_boolean.og1_holiday_marker": "off",
            "input_boolean.og2_holiday_marker": "on",
        }))))

    def test_roof_window_rain_guard_uses_kids_room_label(self):
        with open("ha-scripts/automations/roof_window_rain_guard.yaml", encoding="utf-8") as f:
            raw = f.read()
        self.assertIn("Kids room window", raw)
        self.assertNotIn("living room window", raw.lower())
        data = yaml.safe_load(raw)
        self.assertEqual(data["id"], "roof_window_rain_guard")

    def test_tablet_charger_blueprint_valid(self):
        with open("ha-blueprints/automation/homeassistant/tablet_battery_charger_control.yaml", encoding="utf-8") as f:
            raw = f.read()
        self.assertIn("blueprint:", raw)
        self.assertIn("default: 21", raw)
        self.assertIn("default: 80", raw)

    def test_vgn_live_status_computes_next_min(self):
        with open("ha-scripts/helpers/vgn_bus_live_status.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        s = data["template"][0]["sensor"][0]
        tpl = s["attributes"]["next_min_amberg"]
        res = self.env.from_string(tpl).render(_ha_ctx({
            "input_number.vgn_bus_486_minutes": "19",
            "input_number.vgn_bus_456_minutes": "7",
        }))
        self.assertEqual(int(str(res).strip()), 7)

    def test_dehumidifier_tank_full_and_mark_emptied_script(self):
        with open("ha-scripts/helpers/dehumidifier_tank_full.yaml", encoding="utf-8") as f:
            flag = yaml.safe_load(f)
        self.assertIn("dehumidifier_tank_full", flag["input_boolean"])
        self.assertNotIn("initial", flag["input_boolean"]["dehumidifier_tank_full"] or {})
        with open("ha-scripts/scripts/dehumidifier_mark_emptied.yaml", encoding="utf-8") as f:
            scr = yaml.safe_load(f)
        seq = scr["dehumidifier_mark_emptied"]["sequence"]
        self.assertEqual(seq[0]["action"], "input_boolean.turn_off")
        self.assertEqual(seq[1]["action"], "input_number.set_value")
        self.assertEqual(seq[2]["action"], "script.todo_close_task")

    def test_audit_regressions_notify_unknown_quoted_floors_and_robot_display_state(self):
        with open("ha-scripts/scripts/announce_message.yaml", encoding="utf-8") as f:
            ann = yaml.safe_load(f)
        seq = ann["announce_message"]["sequence"]
        floors_tpl = self.env.from_string(seq[0]["variables"]["target_floors"])
        parsed_floors = ast.literal_eval(str(floors_tpl.render(floors="['og1', \"eg\"]")).strip())
        self.assertEqual(parsed_floors, ["og1", "eg"])

        # NotifyEntity with initial 'unknown' state must be treated as ready (not deadlocked), and action must set continue_on_error
        send_if = seq[1]["repeat"]["sequence"][1]
        self.assertIs(send_if["then"][0].get("continue_on_error"), True)

        # Stateful helpers must omit 'initial:' so HA restores state across restarts
        for helper_path in (
            "ha-scripts/helpers/tablet_audio_modes.yaml",
            "ha-scripts/helpers/tasks_view_mode.yaml",
            "ha-scripts/helpers/apartment_holiday_modes.yaml",
        ):
            with open(helper_path, encoding="utf-8") as f:
                raw_helper = f.read()
            self.assertNotIn("initial:", raw_helper, f"{helper_path} must omit initial: to preserve state across HA restarts")

        # Robot display state must use *_last_skipped_rooms and show Washing/Drying even while binary_sensor.*_robot_cleaning is 'on'
        with open("ha-scripts/helpers/robot_display_state.yaml", encoding="utf-8") as f:
            rds = yaml.safe_load(f)
        eg_sensor = rds["template"][0]["sensor"][0]
        self.assertIn("eg_last_skipped_rooms", eg_sensor["attributes"]["skipped_rooms"])
        st_res = str(self.env.from_string(eg_sensor["state"]).render(_ha_ctx({
            "sensor.eg_cleaning_robot_state": "returning_to_wash",
            "vacuum.eg_cleaning_robot": "cleaning",
            "binary_sensor.eg_cleaning_robot_eg_robot_cleaning": "on",
        }))).strip()
        self.assertEqual(st_res, "Washing")

    def test_kiosk_nightly_maintenance_blueprint_and_eg_instance(self):
        with open("ha-scripts/automations/tablet_eg_kiosk_maintenance.yaml", encoding="utf-8") as f:
            eg_auto = yaml.safe_load(f)
        self.assertEqual(eg_auto["id"], "tablet_eg_kiosk_maintenance")
        self.assertEqual(eg_auto["use_blueprint"]["path"], "homeassistant/kiosk_nightly_maintenance.yaml")
        inp = eg_auto["use_blueprint"]["input"]
        self.assertEqual(inp["load_start_url_button"], "button.tab_20_wifi_load_start_url")
        self.assertEqual(inp["clear_cache_button"], "button.tab_20_wifi_clear_browser_cache")
        self.assertEqual(inp["restart_browser_button"], "button.tab_20_wifi_restart_browser")
        self.assertEqual(inp["bring_to_foreground_button"], "button.tab_20_wifi_bring_to_foreground")
        self.assertEqual(inp["foreground_app_sensor"], "sensor.tab_20_wifi_foreground_app")
        self.assertEqual(inp["free_memory_sensor"], "sensor.tab_20_wifi_free_memory")
        self.assertEqual(inp["screensaver_switch"], "switch.tab_20_wifi_screensaver")
        self.assertEqual(inp["screen_switch"], "switch.tab_20_wifi_screen")
        self.assertEqual(inp["safety_sensor"], "sensor.xsense_safety_issues")
        self.assertEqual(inp["maintenance_time"], "03:40:00")
        self.assertEqual(inp["deep_clean_weekday"], "sun")
        self.assertEqual(inp["low_memory_threshold_mb"], 600)
        self.assertIs(inp["reload_on_ha_start"], True)

        with open("ha-blueprints/automation/homeassistant/kiosk_nightly_maintenance.yaml", encoding="utf-8") as f:
            raw_bp = f.read()
        self.assertNotIn("restart_device", raw_bp)

        # Parse blueprint ignoring !input tags
        class _InputLoader(yaml.SafeLoader):
            pass
        _InputLoader.add_constructor("!input", lambda loader, node: f"!input:{loader.construct_scalar(node)}")
        bp = yaml.load(raw_bp, Loader=_InputLoader)
        vars_map = bp["actions"][0]["variables"]

        def _eval(states_map, attrs_map=None, now_dt=None):
            attrs_map = attrs_map or {}
            ctx = _ha_ctx(states_map, now_dt=now_dt)
            ctx["state_attr"] = lambda eid, attr: attrs_map.get(eid, {}).get(attr)
            v = {
                "v_load_btn": inp["load_start_url_button"],
                "v_cache_btn": inp["clear_cache_button"],
                "v_restart_btn": inp["restart_browser_button"],
                "v_fg_btn": inp["bring_to_foreground_button"],
                "v_fg_sensor": inp["foreground_app_sensor"],
                "v_mem_sensor": inp["free_memory_sensor"],
                "v_ss_switch": inp["screensaver_switch"],
                "v_safety_sensor": inp["safety_sensor"],
                "v_deep_day": inp["deep_clean_weekday"],
                "v_low_mem_mb": inp["low_memory_threshold_mb"],
                "v_reload_on_start": inp["reload_on_ha_start"],
            }
            for key in (
                "was_screensaver_on",
                "today_weekday",
                "free_mem_mb",
                "is_low_memory",
                "needs_deep_clean",
                "needs_foreground",
                "safety_clear",
                "tablet_online",
            ):
                val = self.env.from_string(vars_map[key]).render({**ctx, **v})
                if key in ("today_weekday",):
                    v[key] = str(val).strip()
                elif key == "free_mem_mb":
                    v[key] = float(val)
                else:
                    v[key] = _is_ha_truthy(val)
            return v

        wed = datetime(2026, 12, 23, 3, 30, 0, tzinfo=timezone.utc)  # Wednesday
        sun = datetime(2026, 12, 27, 3, 30, 0, tzinfo=timezone.utc)  # Sunday

        # 1. Weekday + normal RAM (1465.2 MB) -> soft reload, button 'unknown' is online
        r = _eval(
            {
                "button.tab_20_wifi_load_start_url": "unknown",
                "sensor.tab_20_wifi_free_memory": "1465.2",
                "sensor.tab_20_wifi_foreground_app": "de.ozerov.fully",
                "switch.tab_20_wifi_screensaver": "on",
            },
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=wed,
        )
        self.assertEqual(r["today_weekday"], "wed")
        self.assertFalse(r["is_low_memory"])
        self.assertFalse(r["needs_deep_clean"])
        self.assertFalse(r["needs_foreground"])
        self.assertTrue(r["safety_clear"])
        self.assertTrue(r["tablet_online"])
        self.assertTrue(r["was_screensaver_on"])

        # 2. Sunday + normal RAM -> weekly deep clean
        r_sun = _eval(
            {"button.tab_20_wifi_load_start_url": "unknown", "sensor.tab_20_wifi_free_memory": "1465.2"},
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=sun,
        )
        self.assertEqual(r_sun["today_weekday"], "sun")
        self.assertFalse(r_sun["is_low_memory"])
        self.assertTrue(r_sun["needs_deep_clean"])

        # 3. Weekday + low RAM (450 MB) -> early deep clean
        r_low = _eval(
            {"button.tab_20_wifi_load_start_url": "unknown", "sensor.tab_20_wifi_free_memory": "450"},
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=wed,
        )
        self.assertTrue(r_low["is_low_memory"])
        self.assertTrue(r_low["needs_deep_clean"])

        # 4. Unavailable RAM -> is_low_memory False
        r_unavail_ram = _eval(
            {"button.tab_20_wifi_load_start_url": "unknown", "sensor.tab_20_wifi_free_memory": "unavailable"},
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=wed,
        )
        self.assertEqual(r_unavail_ram["free_mem_mb"], -1.0)
        self.assertFalse(r_unavail_ram["is_low_memory"])
        self.assertFalse(r_unavail_ram["needs_deep_clean"])

        # 5. Emergency alarm active -> safety_clear False
        r_alarm = _eval(
            {"button.tab_20_wifi_load_start_url": "unknown", "sensor.tab_20_wifi_free_memory": "1465.2"},
            {"sensor.xsense_safety_issues": {"severity": "alarm"}},
            now_dt=wed,
        )
        self.assertFalse(r_alarm["safety_clear"])

        # 6. Button unavailable -> tablet_online False
        r_off = _eval(
            {"button.tab_20_wifi_load_start_url": "unavailable", "sensor.tab_20_wifi_free_memory": "1465.2"},
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=wed,
        )
        self.assertFalse(r_off["tablet_online"])

        # 7. Different foreground app -> needs_foreground True
        r_fg = _eval(
            {
                "button.tab_20_wifi_load_start_url": "unknown",
                "sensor.tab_20_wifi_foreground_app": "com.android.launcher3",
                "sensor.tab_20_wifi_free_memory": "1465.2",
            },
            {"sensor.xsense_safety_issues": {"severity": "ok"}},
            now_dt=wed,
        )
        self.assertTrue(r_fg["needs_foreground"])

    def test_xsense_sbs50_auto_recovery_guardrails(self):
        with open("ha-scripts/helpers/xsense_sbs50_recovery.yaml", encoding="utf-8") as f:
            raw_helper = f.read()
        self.assertNotIn("initial:", raw_helper)
        helper_data = yaml.safe_load(raw_helper)
        self.assertIn("xsense_sbs50_last_power_cycle", helper_data["input_datetime"])

        with open("ha-scripts/automations/xsense_sbs50_auto_recovery.yaml", encoding="utf-8") as f:
            auto = yaml.safe_load(f)
        self.assertEqual(auto["id"], "xsense_sbs50_auto_recovery")
        self.assertEqual(auto["mode"], "queued")
        triggers = {t["id"]: t for t in auto["triggers"]}
        self.assertIn("watchdog_off", triggers)
        self.assertEqual(triggers["watchdog_off"]["for"]["seconds"], 20)
        self.assertIn("ha_started", triggers)
        self.assertIn("all_offline_10m", triggers)

        vars_map = auto["actions"][2]["variables"]
        expected_ids = [
            f"binary_sensor.{'carbon_monoxide_alarm' if d == '0000000d' else 'smoke_alarm'}_sbs5015498072_{d}_online_status"
            for d in [
                "00000001", "00000002", "00000003", "00000004", "00000005", "00000006",
                "00000007", "00000008", "00000009", "0000000a", "0000000b", "0000000c",
                "0000000d", "0000000f", "00000010", "00000011", "00000012",
            ]
        ]
        self.assertEqual(vars_map["xsense_online_entities"], expected_ids)

        now_dt = datetime(2026, 12, 23, 16, 50, 0).astimezone()

        def _eval(online_states, socket_state="on", severity="ok", last_cycle="unknown"):
            states_map = dict(online_states)
            states_map["switch.wi_fi_power_strip_socket_5"] = socket_state
            states_map["input_datetime.xsense_sbs50_last_power_cycle"] = last_cycle
            ctx = _ha_ctx(states_map, now_dt=now_dt)
            ctx["state_attr"] = lambda eid, attr: {"severity": severity}.get(attr) if eid == "sensor.xsense_safety_issues" else None
            env = _env()
            env.tests["is_state"] = lambda eid, val: str(states_map.get(eid)) == str(val)
            v = {"xsense_online_entities": expected_ids}
            for key in ("all_17_unavailable", "socket_is_on", "safety_not_alarm", "last_cycle_ts", "cooldown_ok", "should_power_cycle"):
                val = env.from_string(vars_map[key]).render({**ctx, **v})
                if key == "last_cycle_ts":
                    v[key] = float(val)
                else:
                    v[key] = _is_ha_truthy(val)
            return v

        all_unavail = {e: "unavailable" for e in expected_ids}
        one_online = {**all_unavail, expected_ids[0]: "on"}

        # 17/17 unavailable + socket on + ok + first run (unknown) -> power cycle
        self.assertTrue(_eval(all_unavail)["should_power_cycle"])
        # 16/17 unavailable -> never power cycle
        self.assertFalse(_eval(one_online)["should_power_cycle"])
        # Cooldown 30 min ago -> blocked
        t_30m = (now_dt - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertFalse(_eval(all_unavail, last_cycle=t_30m)["should_power_cycle"])
        # Cooldown 61 min ago -> allowed
        t_61m = (now_dt - timedelta(minutes=61)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertTrue(_eval(all_unavail, last_cycle=t_61m)["should_power_cycle"])
        # Active alarm -> blocked
        self.assertFalse(_eval(all_unavail, severity="alarm")["should_power_cycle"])
        # Socket already off -> handled by watchdog, not power cycle
        self.assertFalse(_eval(all_unavail, socket_state="off")["should_power_cycle"])

    def test_adjustable_quiet_period_binary_sensor_and_popup(self):
        with open("ha-scripts/helpers/quite_time.yaml", encoding="utf-8") as f:
            raw_qt = f.read()
        self.assertNotIn("initial:", raw_qt)
        qt = yaml.safe_load(raw_qt)
        self.assertIn("quiet_time_enabled", qt["input_boolean"])
        self.assertIn("quiet_time_start", qt["input_datetime"])
        self.assertIn("quiet_time_end", qt["input_datetime"])

        bs = qt["template"][0]["binary_sensor"][0]
        self.assertEqual(bs["unique_id"], "quiet_time_active")
        tpl = self.env.from_string(bs["state"])

        def _eval(hour, minute, enabled="on", start="unknown", end="unknown", legacy="off"):
            now_dt = datetime(2026, 12, 23, hour, minute, 0).astimezone()
            ctx = _ha_ctx({
                "input_boolean.quiet_time_enabled": enabled,
                "input_datetime.quiet_time_start": start,
                "input_datetime.quiet_time_end": end,
                "schedule.quite_time": legacy,
            }, now_dt=now_dt)
            return _is_ha_truthy(tpl.render(ctx))

        # Default fallback 22:00-07:00 when helpers are unset
        self.assertTrue(_eval(23, 0))
        self.assertTrue(_eval(6, 59))
        self.assertFalse(_eval(7, 0))
        self.assertFalse(_eval(12, 0))
        # Custom overnight 21:30-06:30
        self.assertFalse(_eval(21, 29, start="21:30:00", end="06:30:00"))
        self.assertTrue(_eval(21, 30, start="21:30:00", end="06:30:00"))
        self.assertTrue(_eval(6, 29, start="21:30:00", end="06:30:00"))
        self.assertFalse(_eval(6, 30, start="21:30:00", end="06:30:00"))
        # Custom same-day 13:00-15:00
        self.assertFalse(_eval(12, 59, start="13:00:00", end="15:00:00"))
        self.assertTrue(_eval(13, 30, start="13:00:00", end="15:00:00"))
        self.assertFalse(_eval(15, 0, start="13:00:00", end="15:00:00"))
        # Disabled toggle turns sensor off inside window
        self.assertFalse(_eval(23, 30, enabled="off", start="22:00:00", end="07:00:00"))
        # Equal start and end -> false
        self.assertFalse(_eval(10, 0, start="10:00:00", end="10:00:00"))
        # Legacy schedule.quite_time == 'on' must NOT override tablet popup settings
        self.assertFalse(_eval(12, 0, enabled="off", legacy="on"))
        self.assertFalse(_eval(12, 0, enabled="on", start="22:00:00", end="07:00:00", legacy="on"))

        # Check per-tablet quiet helpers & derived binary sensors in tablet_audio_modes.yaml
        with open("ha-scripts/helpers/tablet_audio_modes.yaml", encoding="utf-8") as f:
            raw_tam = f.read()
        self.assertNotIn("initial:", raw_tam)
        tam = yaml.safe_load(raw_tam)
        floor_sensors = {s["unique_id"]: s for s in tam["template"][0]["binary_sensor"]}
        for fl in ("eg", "og1", "og2", "ug"):
            self.assertIn(f"{fl}_tablet_audio_mode", tam["input_select"])
            self.assertIn(f"{fl}_tablet_custom_quiet", tam["input_boolean"])
            self.assertIn(f"{fl}_tablet_quiet_start", tam["input_datetime"])
            self.assertIn(f"{fl}_tablet_quiet_end", tam["input_datetime"])
            self.assertIn(f"{fl}_tablet_quiet_active", floor_sensors)

        og1_tpl = self.env.from_string(floor_sensors["og1_tablet_quiet_active"]["state"])

        def _eval_og1(hour, minute, custom="off", start="20:30:00", end="08:00:00", house_active="off"):
            now_dt = datetime(2026, 12, 23, hour, minute, 0).astimezone()
            ctx = _ha_ctx({
                "input_boolean.og1_tablet_custom_quiet": custom,
                "input_datetime.og1_tablet_quiet_start": start,
                "input_datetime.og1_tablet_quiet_end": end,
                "binary_sensor.quiet_time_active": house_active,
            }, now_dt=now_dt)
            return _is_ha_truthy(og1_tpl.render(ctx))

        # Inherits house quiet period when custom is off
        self.assertFalse(_eval_og1(21, 0, custom="off", house_active="off"))
        self.assertTrue(_eval_og1(12, 0, custom="off", house_active="on"))
        # Custom overnight 20:30-08:00 overrides house state
        self.assertTrue(_eval_og1(21, 0, custom="on", start="20:30:00", end="08:00:00", house_active="off"))
        self.assertTrue(_eval_og1(7, 59, custom="on", start="20:30:00", end="08:00:00", house_active="off"))
        self.assertFalse(_eval_og1(8, 0, custom="on", start="20:30:00", end="08:00:00", house_active="on"))
        # Custom same-day nap window 13:00-15:00
        self.assertTrue(_eval_og1(13, 30, custom="on", start="13:00:00", end="15:00:00", house_active="off"))
        self.assertFalse(_eval_og1(15, 0, custom="on", start="13:00:00", end="15:00:00", house_active="on"))

        # Check announce_message.yaml uses per-floor quiet_sensor and no legacy schedule.quite_time
        with open("ha-scripts/scripts/announce_message.yaml", encoding="utf-8") as f:
            raw_ann = f.read()
        self.assertNotIn("schedule.quite_time", raw_ann)
        ann = yaml.safe_load(raw_ann)
        ann_vars = ann["announce_message"]["sequence"][0]["variables"]
        registry = ann_vars["tablet_registry"]
        self.assertEqual(
            [r["quiet_sensor"] for r in registry],
            [f"binary_sensor.{fl}_tablet_quiet_active" for fl in ("eg", "og1", "og2", "ug")],
        )
        loop_vars = ann["announce_message"]["sequence"][1]["repeat"]["sequence"][0]["variables"]
        fq_tpl = self.env.from_string(loop_vars["floor_quiet"])
        em_tpl = self.env.from_string(loop_vars["effective_mode"])
        ss_tpl = self.env.from_string(loop_vars["should_speak"])

        def _route_floor(floor_entry, states_map, priority="routine"):
            ctx = _ha_ctx(states_map)
            v = {
                "t": floor_entry,
                "in_targets": True,
                "global_quiet": _is_ha_truthy(self.env.from_string(ann_vars["global_quiet"]).render(ctx)),
                "legacy_activator_off": False,
                "holiday_active": False,
                "effective_priority": priority,
                "raw_mode": states_map.get(floor_entry["mode_helper"], "Auto"),
            }
            v["floor_quiet"] = _is_ha_truthy(fq_tpl.render({**ctx, **v}))
            v["effective_mode"] = str(em_tpl.render({**ctx, **v})).strip()
            return _is_ha_truthy(ss_tpl.render({**ctx, **v}))

        # OG1 in custom quiet hours, EG awake: routine speaks on EG only; warning & emergency speak on both
        mixed_states = {
            "binary_sensor.quiet_time_active": "off",
            "binary_sensor.eg_tablet_quiet_active": "off",
            "binary_sensor.og1_tablet_quiet_active": "on",
            "input_select.eg_tablet_audio_mode": "Auto",
            "input_select.og1_tablet_audio_mode": "Auto",
        }
        eg_entry, og1_entry = registry[0], registry[1]
        self.assertTrue(_route_floor(eg_entry, mixed_states, priority="routine"))
        self.assertFalse(_route_floor(og1_entry, mixed_states, priority="routine"))
        self.assertTrue(_route_floor(eg_entry, mixed_states, priority="warning"))
        self.assertTrue(_route_floor(og1_entry, mixed_states, priority="warning"))
        self.assertTrue(_route_floor(og1_entry, mixed_states, priority="emergency"))

        # Check the 4 automations no longer reference schedule.quite_time
        for auto_path in (
            "ha-scripts/automations/main_door_lock_watchdog_and_autolock.yaml",
            "ha-scripts/automations/vacuum_deferred_auto_empty.yaml",
            "ha-scripts/automations/washroom_high_humidity_dehumidify_trigger.yaml",
            "ha-scripts/automations/washroom_low_temp_heating_trigger.yaml",
        ):
            with open(auto_path, encoding="utf-8") as f:
                auto_raw = f.read()
            self.assertNotIn("schedule.quite_time", auto_raw, f"{auto_path} must not trigger on legacy schedule.quite_time")
            self.assertIn("binary_sensor.quiet_time_active", auto_raw)

        # Check house popup YAML & all-tablets overview
        with open("ha-views/templates/cards/quiet_time_popup.yaml", encoding="utf-8") as f:
            popup_raw = f.read()
        for eid in (
            "binary_sensor.quiet_time_active",
            "input_boolean.quiet_time_enabled",
            "input_datetime.quiet_time_start",
            "input_datetime.quiet_time_end",
            "input_select.eg_tablet_audio_mode",
            "binary_sensor.og1_tablet_quiet_active",
            "binary_sensor.ug_tablet_quiet_active",
        ):
            self.assertIn(eid, popup_raw)

        # Check all 4 per-floor popup templates render Studio Slate mode: tablet_quiet
        for fl in ("eg", "og1", "og2", "ug"):
            with open(f"ha-views/templates/cards/tablet_audio_popup_{fl}.yaml", encoding="utf-8") as f:
                fl_popup = f.read()
            self.assertIn("mode: tablet_quiet", fl_popup)
            for eid in (
                f"input_select.{fl}_tablet_audio_mode",
                f"binary_sensor.{fl}_tablet_quiet_active",
                f"input_boolean.{fl}_tablet_custom_quiet",
                f"input_datetime.{fl}_tablet_quiet_start",
                f"input_datetime.{fl}_tablet_quiet_end",
                "input_boolean.quiet_time_enabled",
            ):
                self.assertIn(eid, fl_popup)

        # Check all 5 header YAML files wire hold_action and per-floor quiet sensor
        for hdr_path, fl in (
            ("ha-views/eg_dashboard/home_view_regions/header.yaml", "eg"),
            ("ha-views/og1_dashboard/home_view_regions/header.yaml", "og1"),
            ("ha-views/og2_dashboard/home_view_regions/header.yaml", "og2"),
            ("ha-views/ug_dashboard/home_view_regions/header.yaml", "ug"),
            ("ha-views/templates/cards/header_navigation.yaml", "eg"),
        ):
            with open(hdr_path, encoding="utf-8") as f:
                hdr_raw = f.read()
            self.assertIn("hold_action:", hdr_raw, f"{hdr_path} missing hold_action")
            self.assertIn(f"binary_sensor.{fl}_tablet_quiet_active", hdr_raw, f"{hdr_path} missing per-floor quiet sensor")
            self.assertIn(f"tablet_audio_popup_{fl}.yaml", hdr_raw, f"{hdr_path} missing per-floor popup include")

        # Check hold_action across all 3 floor door.yaml files opens that floor's unified Tablet & Quiet Period popup
        for floor_door, fl in (
            ("ha-views/eg_dashboard/home_view_regions/door.yaml", "eg"),
            ("ha-views/og1_dashboard/home_view_regions/door.yaml", "og1"),
            ("ha-views/og2_dashboard/home_view_regions/door.yaml", "og2"),
        ):
            with open(floor_door, encoding="utf-8") as f:
                door_raw = f.read()
            self.assertIn("hold_action:", door_raw)
            self.assertIn(f"tablet_audio_popup_{fl}.yaml", door_raw)

    def test_vacuum_offline_error_monitor_ignores_empty_or_cleared_errors(self):
        cases = (
            (
                "ha-scripts/automations/vacuum_offline_error_monitor.yaml",
                "vacuum.eg_cleaning_robot",
                "sensor.eg_cleaning_robot_error",
                "ha-views/eg_dashboard/home_view_regions/cleaner.yaml",
                "timer.eg_drying_time",
            ),
            (
                "ha-scripts/automations/vacuum_og1_offline_error_monitor.yaml",
                "vacuum.og1_robot",
                "sensor.og1_robot_error",
                "ha-views/og1_dashboard/home_view_regions/cleaner.yaml",
                "timer.og1_drying_time",
            ),
        )
        for auto_path, vac_ent, err_ent, cleaner_path, timer_ent in cases:
            with open(auto_path, encoding="utf-8") as f:
                auto = yaml.safe_load(f)
            trigs = auto["triggers"]
            err_det = next(t for t in trigs if t["id"] == "error_detected")
            self.assertEqual(err_det["entity_id"], err_ent)
            self.assertIn("no_error", err_det["not_to"])
            res_trigs = [t for t in trigs if t["id"] == "error_resolved"]
            self.assertTrue(any(t["entity_id"] == err_ent and t.get("to") == "no_error" for t in res_trigs))

            vars_map = auto["actions"][0]["variables"]
            has_err_tpl = self.env.from_string(vars_map["has_real_error"])
            msg_tpl = self.env.from_string(vars_map["error_msg"])

            def _eval(err_state, err_val, err_desc, vac_has_error, vac_err_attr):
                states_map = {err_ent: err_state}
                attrs_map = {
                    (err_ent, "value"): err_val,
                    (err_ent, "description"): err_desc,
                    (vac_ent, "has_error"): vac_has_error,
                    (vac_ent, "error"): vac_err_attr,
                }
                ctx = _ha_ctx(states_map)
                ctx["state_attr"] = lambda eid, attr: attrs_map.get((eid, attr))
                return _is_ha_truthy(has_err_tpl.render(ctx)), str(msg_tpl.render(ctx)).strip()

            # 1. Solved / empty error -> MUST NOT fire
            self.assertEqual(_eval("no_error", 0, "No error", False, "No error"), (False, ""))
            # 2. Warning-only (has_error=False) -> MUST NOT fire as blocking error
            self.assertFalse(_eval("low_water", 100, "Low water warning", False, "Low water")[0])
            # 3. Real blocking error with multi-line description -> fires with clean first line
            self.assertEqual(
                _eval("brush_blocked", 5, "Main brush tangled\nPlease clean main brush", True, "Main brush tangled"),
                (True, "Main brush tangled"),
            )

            # Verify cleaner.yaml includes drying countdown timer and Details button in active controls
            with open(cleaner_path, encoding="utf-8") as f:
                cleaner_raw = f.read()
            self.assertIn(timer_ent, cleaner_raw)
            self.assertIn("custom:timer-card-feature", cleaner_raw)
            self.assertGreaterEqual(cleaner_raw.count("vacuum_details_popup.yaml"), 2)

    def test_appliance_finished_ago_and_damp_warning_persist_on_power_off(self):
        with open("ha-scripts/helpers/appliance_eta.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        sensors = {s["default_entity_id"]: s for s in data["template"][0]["sensor"]}
        bs = data["template"][1]["binary_sensor"][0]
        unload_bs = {b["default_entity_id"]: b for b in data["template"][2]["binary_sensor"]}
        now_dt = datetime(2026, 12, 29, 14, 15, 0, tzinfo=timezone.utc)

        for st in ("finished", "end", "power_off", "off", "idle", "standby"):
            # 1. While "Unload Washer" task is OPEN (washer_needs_unload == 'on'), damp warning activates >= 60m
            ctx_w = _ha_ctx({
                "sensor.front_load_washer_current_status": st,
                "input_text.washer_finished_time": "13:00",
                "binary_sensor.washer_needs_unload": "on",
            }, now_dt)
            self.assertTrue(_is_ha_truthy(self.env.from_string(sensors["sensor.washer_finished_ago"]["availability"]).render(ctx_w)))
            self.assertEqual(str(self.env.from_string(sensors["sensor.washer_finished_ago"]["state"]).render(ctx_w)).strip(), "13:00 · 1h 15m ago")
            self.assertTrue(_is_ha_truthy(self.env.from_string(bs["state"]).render(ctx_w)))

            # 2. Once "Unload Washer" is COMPLETED (washer_needs_unload == 'off') and machine is off, damp warning clears while finished_ago text persists!
            if st not in ("finished", "end"):
                ctx_unloaded = _ha_ctx({
                    "sensor.front_load_washer_current_status": st,
                    "input_text.washer_finished_time": "13:00",
                    "binary_sensor.washer_needs_unload": "off",
                }, now_dt)
                self.assertEqual(str(self.env.from_string(sensors["sensor.washer_finished_ago"]["state"]).render(ctx_unloaded)).strip(), "13:00 · 1h 15m ago")
                self.assertFalse(_is_ha_truthy(self.env.from_string(bs["state"]).render(ctx_unloaded)))

            ctx_d = _ha_ctx({
                "sensor.dryer_current_status": st,
                "input_text.dryer_finished_time": "13:45",
            }, now_dt)
            self.assertTrue(_is_ha_truthy(self.env.from_string(sensors["sensor.dryer_finished_ago"]["availability"]).render(ctx_d)))
            self.assertEqual(str(self.env.from_string(sensors["sensor.dryer_finished_ago"]["state"]).render(ctx_d)).strip(), "13:45 · 30m ago")

        # Verify trigger-based Washer/Dryer Needs Unload template sensors track open todo.german_home tasks
        ctx_todos_open = _ha_ctx({}, now_dt)
        ctx_todos_open["active_todos"] = {
            "todo.german_home": {"items": [{"summary": "Unload Washer"}, {"summary": "Unload Dryer"}]}
        }
        self.assertTrue(_is_ha_truthy(self.env.from_string(unload_bs["binary_sensor.washer_needs_unload"]["state"]).render(ctx_todos_open)))
        self.assertTrue(_is_ha_truthy(self.env.from_string(unload_bs["binary_sensor.dryer_needs_unload"]["state"]).render(ctx_todos_open)))

        ctx_todos_done = _ha_ctx({}, now_dt)
        ctx_todos_done["active_todos"] = {
            "todo.german_home": {"items": [{"summary": "Paper Trash"}]}
        }
        self.assertFalse(_is_ha_truthy(self.env.from_string(unload_bs["binary_sensor.washer_needs_unload"]["state"]).render(ctx_todos_done)))
        self.assertFalse(_is_ha_truthy(self.env.from_string(unload_bs["binary_sensor.dryer_needs_unload"]["state"]).render(ctx_todos_done)))

        # When cleared (midnight reset or cycle start), sensors must become unavailable and damp warning false
        ctx_empty = _ha_ctx({
            "sensor.front_load_washer_current_status": "power_off",
            "input_text.washer_finished_time": "",
            "sensor.dryer_current_status": "power_off",
            "input_text.dryer_finished_time": "",
        }, now_dt)
        self.assertFalse(_is_ha_truthy(self.env.from_string(sensors["sensor.washer_finished_ago"]["availability"]).render(ctx_empty)))
        self.assertFalse(_is_ha_truthy(self.env.from_string(sensors["sensor.dryer_finished_ago"]["availability"]).render(ctx_empty)))
        self.assertFalse(_is_ha_truthy(self.env.from_string(bs["state"]).render(ctx_empty)))

    def test_bus_view_mode_helper_and_midnight_cleanup(self):
        with open("ha-scripts/helpers/bus_view_mode.yaml", encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("initial:", raw)
        data = yaml.safe_load(raw)
        for key in ("eg_bus_direction", "og1_bus_direction", "og2_bus_direction"):
            self.assertIn(key, data["input_select"])
            self.assertEqual(data["input_select"][key]["options"], ["To Amberg", "To Home"])

        with open("ha-scripts/automations/system_midnight_cleanup.yaml", encoding="utf-8") as f:
            mc_raw = f.read()
        self.assertIn("input_text.washer_finished_time", mc_raw)
        self.assertIn("input_text.dryer_finished_time", mc_raw)
        self.assertIn("input_text.set_value", mc_raw)

    def test_persistent_climate_limits_helpers_seeder_and_dashboard_popups(self):
        with open("ha-scripts/helpers/climate_limits.yaml", encoding="utf-8") as f:
            raw_cl = f.read()
        self.assertNotIn("initial:", raw_cl, "climate_limits.yaml must omit 'initial:' so user limits survive HA restarts")
        cl_data = yaml.safe_load(raw_cl)
        self.assertIn("climate_limits_seeded", cl_data["input_boolean"])
        defined_numbers = {f"input_number.{k}" for k in cl_data["input_number"].keys()}
        self.assertEqual(len(defined_numbers), 36)

        with open("ha-scripts/automations/climate_limits_seed_defaults.yaml", encoding="utf-8") as f:
            seeder = yaml.safe_load(f)
        self.assertEqual(seeder["id"], "climate_limits_seed_defaults")
        seeded_items = {item["entity"]: item["val"] for item in seeder["actions"][0]["repeat"]["for_each"]}
        self.assertEqual(set(seeded_items.keys()), defined_numbers)

        # Verify every seeded value sits strictly within its input_number [min, max] and ordering
        for eid, val in seeded_items.items():
            short = eid.split(".", 1)[1]
            spec = cl_data["input_number"][short]
            self.assertGreaterEqual(float(val), float(spec["min"]), f"{eid} default below min")
            self.assertLessEqual(float(val), float(spec["max"]), f"{eid} default above max")
        for zone in ("eg", "og1", "stairs", "washroom"):
            for metric in ("temp", "hum"):
                vals = [
                    float(seeded_items[f"input_number.{zone}_{metric}_{tier}"])
                    for tier in ("alert_low", "warn_low", "warn_high", "alert_high")
                ]
                self.assertTrue(vals[0] < vals[1] < vals[2] < vals[3], f"Invalid tier ordering for {zone}_{metric}: {vals}")

        # Verify Washroom auto-climate triggers bind above/below to input_number.washroom_auto_*
        trigger_bindings = (
            ("ha-scripts/automations/washroom_high_humidity_dehumidify_trigger.yaml", "above", "input_number.washroom_auto_dehum_on_hum"),
            ("ha-scripts/automations/washroom_low_humidity_off_trigger.yaml", "below", "input_number.washroom_auto_dehum_off_hum"),
            ("ha-scripts/automations/washroom_low_temp_heating_trigger.yaml", "below", "input_number.washroom_auto_heat_on_temp"),
            ("ha-scripts/automations/washroom_high_temp_heating_off_trigger.yaml", "above", "input_number.washroom_auto_heat_off_temp"),
        )
        for path, key, helper_id in trigger_bindings:
            with open(path, encoding="utf-8") as f:
                auto_doc = yaml.safe_load(f)
            numeric_trigs = [t for t in auto_doc["triggers"] if t.get("trigger") == "numeric_state"]
            self.assertTrue(any(t.get(key) == helper_id for t in numeric_trigs), f"{path} missing {key}: {helper_id}")

        # Verify dashboard T/H tokens open mode: climate_limits popups
        for view_path in (
            "ha-views/eg_dashboard/home_view_regions/living.yaml",
            "ha-views/og1_dashboard/home_view_regions/living.yaml",
            "ha-views/og1_dashboard/home_view_regions/door.yaml",
            "ha-views/og2_dashboard/home_view_regions/door.yaml",
            "ha-views/templates/cards/washroom_live_divider.yaml",
            "ha-views/templates/cards/washroom_header_room_status.yaml",
            "ha-views/templates/cards/washroom_radiator.yaml",
        ):
            with open(view_path, encoding="utf-8") as f:
                raw_view = f.read()
            self.assertIn("climate_limits", raw_view, f"{view_path} missing mode: climate_limits popup")

    def test_nuki_open_latch_script_states_and_hold_lock_shortcut(self):
        with open("ha-scripts/scripts/door_open_latch.yaml", encoding="utf-8") as f:
            latch_doc = yaml.safe_load(f)
        self.assertIn("door_open_latch", latch_doc)
        seq = latch_doc["door_open_latch"]["sequence"]
        self.assertEqual(seq[-1]["action"], "lock.open")
        self.assertEqual(seq[-1]["target"]["entity_id"], "lock.main_door")

        with open("ha-scripts/helpers/main_door_operation_state.yaml", encoding="utf-8") as f:
            raw_op = f.read()
        self.assertNotIn("initial:", raw_op)
        op_doc = yaml.safe_load(raw_op)
        self.assertEqual(
            op_doc["input_select"]["main_door_operation_state"]["options"],
            ["Stable", "Locking", "Unlocking", "Opening"],
        )

        with open("ha-scripts/helpers/main_door_combined_state.yaml", encoding="utf-8") as f:
            comb_doc = yaml.safe_load(f)
        tpl = self.env.from_string(comb_doc["template"][0]["sensor"][0]["state"])

        def _eval_door(lock_st, contact_st="off", op_st="Stable"):
            ctx = _ha_ctx({
                "lock.main_door": lock_st,
                "binary_sensor.main_door": contact_st,
                "input_select.main_door_operation_state": op_st,
            })
            ctx["is_state"] = lambda eid, val: str(ctx["states"](eid)) == str(val)
            env = _env()
            env.globals.update(ctx)
            return str(env.from_string(comb_doc["template"][0]["sensor"][0]["state"]).render()).strip()

        self.assertEqual(_eval_door("locked", "off", "Opening"), "Opening")
        self.assertEqual(_eval_door("opening", "off", "Stable"), "Opening")
        self.assertEqual(_eval_door("open", "off", "Stable"), "Open")
        self.assertEqual(_eval_door("unlocked", "off", "Stable"), "Closed")
        self.assertEqual(_eval_door("locked", "off", "Stable"), "Locked")

        for door_view in (
            "ha-views/eg_dashboard/home_view_regions/door.yaml",
            "ha-views/og1_dashboard/home_view_regions/door.yaml",
            "ha-views/og2_dashboard/home_view_regions/door.yaml",
        ):
            with open(door_view, encoding="utf-8") as f:
                raw_door = f.read()
            self.assertIn("perform_action: script.door_toggle_lock", raw_door, f"{door_view} missing hold lock/unlock shortcut")
            self.assertIn("opening: amber", raw_door, f"{door_view} missing Opening state styling")

    def test_kiosk_display_face_and_darkness_helpers_sync_and_battery_hold_popup(self):
        with open("ha-scripts/helpers/kiosk_display_settings.yaml", encoding="utf-8") as f:
            raw_kd = f.read()
        self.assertNotIn("initial:", raw_kd, "kiosk_display_settings.yaml must omit 'initial:' so user edits persist")
        kd = yaml.safe_load(raw_kd)
        for b_key in ("eg_kiosk_settings_seeded", "eg_kiosk_face_detection", "eg_kiosk_darkness_screen_off"):
            self.assertIn(b_key, kd["input_boolean"])
        for n_key in ("eg_kiosk_face_confidence", "eg_kiosk_motion_sensitivity", "eg_kiosk_camera_fps", "eg_kiosk_darkness_limit", "eg_kiosk_media_volume"):
            self.assertIn(n_key, kd["input_number"])

        with open("ha-scripts/automations/kiosk_display_settings_sync.yaml", encoding="utf-8") as f:
            raw_sync = f.read()
        sync_doc = yaml.safe_load(raw_sync)
        self.assertEqual(sync_doc["id"], "kiosk_display_settings_sync")
        for fk_key in (
            "startURL", "defaultWebviewBackgroundColor", "cloudServiceLocation", "webcamAccess",
            "ignoreMotionWhenScreensaverOnOff", "screenOnOnMovement", "motionFps",
            "detectFaces", "detectMotionOnlyWithFaces", "detectFacesConfidence", "motionSensitivity",
            "detectDarkness", "screenOffInDarkness", "disableScreenOff", "darknessLevel"
        ):
            self.assertIn(fk_key, raw_sync)
        self.assertIn("media_player.volume_set", raw_sync)
        self.assertIn("alarm_wake", raw_sync)
        self.assertIn("number.tab_20_wifi_screensaver_timer", raw_sync)

        with open("ha-views/templates/cards/overview_region.yaml", encoding="utf-8") as f:
            ov_raw = f.read()
        self.assertIn("kiosk_control_popup_eg.yaml", ov_raw)

        with open("ha-views/templates/cards/kiosk_control_popup_eg.yaml", encoding="utf-8") as f:
            kc_doc = yaml.safe_load(f)
        self.assertEqual(kc_doc["mode"], "kiosk_control")
        self.assertEqual(kc_doc["kiosk_prefix"], "tab_20_wifi")

    def test_drying_climate_automation_limits_helpers_and_popup(self):
        for helper_path in (
            "ha-scripts/helpers/drying_climate_limits.yaml",
            "ha-scripts/helpers/dehumidifier_cleaning_threshold.yaml",
        ):
            with open(helper_path, encoding="utf-8") as f:
                raw_h = f.read()
            self.assertNotIn("initial:", raw_h, f"{helper_path} must omit 'initial:' so user edits persist across restarts")

        with open("ha-scripts/helpers/drying_climate_limits.yaml", encoding="utf-8") as f:
            dcl = yaml.safe_load(f)
        for b_key in ("drying_climate_limits_seeded", "washroom_auto_dehum_enabled", "washroom_auto_heat_enabled"):
            self.assertIn(b_key, dcl["input_boolean"])
        for n_key in ("washroom_freeze_alert_temp", "washroom_max_run_hours"):
            self.assertIn(n_key, dcl["input_number"])

        with open("ha-scripts/automations/drying_climate_limits_seed_defaults.yaml", encoding="utf-8") as f:
            seeder = yaml.safe_load(f)
        self.assertEqual(seeder["id"], "drying_climate_limits_seed_defaults")

        with open("ha-scripts/automations/washroom_high_humidity_dehumidify_trigger.yaml", encoding="utf-8") as f:
            dehum_raw = f.read()
        self.assertIn("input_boolean.washroom_auto_dehum_enabled", dehum_raw)

        with open("ha-scripts/automations/washroom_low_temp_heating_trigger.yaml", encoding="utf-8") as f:
            heat_raw = f.read()
            heat_doc = yaml.safe_load(heat_raw)
        self.assertIn("input_boolean.washroom_auto_heat_enabled", heat_raw)
        freeze_trigs = [t for t in heat_doc["triggers"] if t.get("id") == "freeze_risk"]
        self.assertEqual(len(freeze_trigs), 1)
        self.assertEqual(freeze_trigs[0]["below"], "input_number.washroom_freeze_alert_temp")

        with open("ha-scripts/automations/washroom_mode_control.yaml", encoding="utf-8") as f:
            mode_doc = yaml.safe_load(f)
        ext_tpl = mode_doc["actions"][-1]["data"]["extension_seconds"]
        self.assertIn("input_number.washroom_max_run_hours", ext_tpl)
        # Verify template evaluates 2.0h -> 7200s and clamps [0.5h..8.0h] -> [1800s..28800s]
        rendered_def = int(self.env.from_string(ext_tpl).render(_ha_ctx({"input_number.washroom_max_run_hours": "2.0"})))
        rendered_hi = int(self.env.from_string(ext_tpl).render(_ha_ctx({"input_number.washroom_max_run_hours": "12.0"})))
        rendered_lo = int(self.env.from_string(ext_tpl).render(_ha_ctx({"input_number.washroom_max_run_hours": "0.1"})))
        self.assertEqual(rendered_def, 7200)
        self.assertEqual(rendered_hi, 28800)
        self.assertEqual(rendered_lo, 1800)

        with open("ha-views/templates/cards/drying_climate_limits_popup.yaml", encoding="utf-8") as f:
            popup_doc = yaml.safe_load(f)
        self.assertEqual(popup_doc["mode"], "drying_limits")

        for rad_card in (
            "ha-views/templates/cards/washroom_radiator_compact.yaml",
            "ha-views/templates/cards/washroom_radiator.yaml",
        ):
            with open(rad_card, encoding="utf-8") as f:
                rad_raw = f.read()
            self.assertIn("header_tap_action:", rad_raw)
            self.assertIn("drying_climate_limits_popup.yaml", rad_raw)

    def test_appliance_eta_mutating_only_todo_triggers_and_multiday_timestamps(self):
        import glob as _glob

        with open("ha-scripts/helpers/appliance_eta.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        self.assertEqual(len(data["template"]), 3)
        unload_block = data["template"][2]
        call_svc_trigs = [
            t for t in unload_block["triggers"]
            if t.get("trigger") == "event" and t.get("event_type") == "call_service"
        ]
        self.assertEqual(len(call_svc_trigs), 4)
        services = {t["event_data"].get("service") for t in call_svc_trigs}
        self.assertEqual(
            services,
            {"add_item", "update_item", "remove_item", "remove_completed_items"},
        )
        self.assertTrue(all(t["event_data"].get("domain") == "todo" for t in call_svc_trigs))
        self.assertEqual(unload_block["actions"][0]["then"][0]["delay"], "00:00:02")

        # Multi-day YYYY-MM-DD HH:MM and ISO timestamps must not wrap modulo 24h
        sensors = {s["default_entity_id"]: s for s in data["template"][0]["sensor"]}
        damp_bs = data["template"][1]["binary_sensor"][0]
        now_dt = datetime(2026, 12, 30, 13, 15, 0, tzinfo=timezone.utc)
        ctx_24h = _ha_ctx({
            "sensor.front_load_washer_current_status": "finished",
            "input_text.washer_finished_time": "2026-12-29 13:00",
            "binary_sensor.washer_needs_unload": "on",
            "sensor.dryer_current_status": "off",
            "input_text.dryer_finished_time": "2026-12-29T12:15:00+00:00",
        }, now_dt=now_dt)
        self.assertEqual(
            str(self.env.from_string(sensors["sensor.washer_finished_ago"]["state"]).render(ctx_24h)).strip(),
            "13:00 · 24h 15m ago",
        )
        self.assertTrue(_is_ha_truthy(self.env.from_string(damp_bs["state"]).render(ctx_24h)))
        self.assertEqual(
            str(self.env.from_string(sensors["sensor.dryer_finished_ago"]["state"]).render(ctx_24h)).strip(),
            "12:15 · 25h ago",
        )

    def test_washroom_low_temp_freeze_risk_never_suppressed_by_blockers(self):
        with open("ha-scripts/automations/washroom_low_temp_heating_trigger.yaml", encoding="utf-8") as f:
            auto = yaml.safe_load(f)
        # Global conditions must be empty so freeze_risk (< 6°C) is never gated out
        self.assertEqual(auto.get("conditions", []), [])
        ctrl_trigs = [
            t for t in auto["triggers"]
            if t.get("entity_id") == "input_select.washroom_control" and t.get("to") == "None"
        ]
        self.assertEqual(len(ctrl_trigs), 1)
        self.assertEqual(ctrl_trigs[0]["for"]["minutes"], 15)

        freeze_if = auto["actions"][1]
        cond_tpl = self.env.from_string(freeze_if["if"][0]["value_template"])
        msg_tpl = self.env.from_string(freeze_if["then"][0]["variables"]["freeze_status_msg"])

        class _Trig:
            def __init__(self, tid):
                self.id = tid

        # 1. Heating already active when temp drops below freeze_alert_temp -> still alerts!
        st_active = {
            "sensor.sonoff_snzb_02d_temperature": "5.2",
            "input_number.washroom_freeze_alert_temp": "6.0",
            "input_select.washroom_control": "Heating",
            "binary_sensor.washroom_side_door_sensor": "off",
            "climate.kesser_oil_radiator": "heat",
            "input_boolean.washroom_auto_heat_enabled": "on",
        }
        ctx_act = {**_ha_ctx(st_active), "trigger": _Trig("freeze_risk")}
        self.assertTrue(_is_ha_truthy(cond_tpl.render(ctx_act)))
        self.assertIn("Heating is active", str(msg_tpl.render(ctx_act)))

        # 2. Side door open / radiator offline / auto-heat off -> alerts with blocked reasons!
        for extra_states, expected_reason in (
            ({"binary_sensor.washroom_side_door_sensor": "on"}, "side door is open"),
            ({"climate.kesser_oil_radiator": "unavailable"}, "radiator is offline"),
            ({"input_boolean.washroom_auto_heat_enabled": "off"}, "auto-heat is disabled"),
        ):
            st_blk = {
                "sensor.sonoff_snzb_02d_temperature": "4.8",
                "input_number.washroom_freeze_alert_temp": "6.0",
                "input_select.washroom_control": "None",
                "binary_sensor.washroom_side_door_sensor": "off",
                "climate.kesser_oil_radiator": "off",
                "input_boolean.washroom_auto_heat_enabled": "on",
                **extra_states,
            }
            ctx_blk = {**_ha_ctx(st_blk), "trigger": _Trig("freeze_risk")}
            self.assertTrue(_is_ha_truthy(cond_tpl.render(ctx_blk)))
            rendered_msg = str(msg_tpl.render(ctx_blk))
            self.assertIn("blocked", rendered_msg)
            self.assertIn(expected_reason, rendered_msg)

    def test_todo_close_task_empty_search_and_empty_list_guard(self):
        with open("ha-scripts/scripts/todo_close_task.yaml", encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        seq = doc["todo_close_task"]["sequence"]
        # Guard step must sit BEFORE todo.get_items
        self.assertIn("if", seq[1])
        self.assertEqual(seq[1]["then"][0]["stop"], "Empty search term or target to-do list has no active tasks")
        self.assertEqual(seq[2]["action"], "todo.get_items")

        guard_tpl = self.env.from_string(seq[1]["if"][0]["value_template"])
        # Empty or whitespace search_term stops immediately even when list has items
        ctx_has_items = _ha_ctx({"todo.german_home": "4"})
        self.assertTrue(_is_ha_truthy(guard_tpl.render({**ctx_has_items, "target_list": "todo.german_home", "search_term": ""})))
        self.assertTrue(_is_ha_truthy(guard_tpl.render({**ctx_has_items, "target_list": "todo.german_home", "search_term": "   "})))
        # Empty list (0 items) stops immediately even with valid search_term
        ctx_empty_list = _ha_ctx({"todo.german_home": "0"})
        self.assertTrue(_is_ha_truthy(guard_tpl.render({**ctx_empty_list, "target_list": "todo.german_home", "search_term": "Unload Washer"})))
        # Non-empty search_term + non-empty list proceeds (guard False)
        self.assertFalse(_is_ha_truthy(guard_tpl.render({**ctx_has_items, "target_list": "todo.german_home", "search_term": "Unload Washer"})))

        with open("ha-scripts/scripts/todo_get_active_tasks.yaml", encoding="utf-8") as f:
            get_doc = yaml.safe_load(f)
        self.assertEqual(get_doc["todo_get_active_tasks"]["mode"], "parallel")
        self.assertEqual(get_doc["todo_get_active_tasks"]["max"], 10)

    def test_vgn_bus_helpers_omit_initial_and_ts_max_bumped(self):
        import glob as _glob

        vgn_files = sorted(_glob.glob("ha-scripts/helpers/vgn_bus_*.yaml"))
        self.assertGreaterEqual(len(vgn_files), 11)
        for vf in vgn_files:
            with open(vf, encoding="utf-8") as f:
                raw = f.read()
            self.assertNotIn("initial:", raw, f"{vf} must omit 'initial:' so HA restores state across restarts")

        for ts_path, key in (
            ("ha-scripts/helpers/vgn_bus_456_last_announced_ts.yaml", "vgn_bus_456_last_announced_ts"),
            ("ha-scripts/helpers/vgn_bus_486_last_announced_ts.yaml", "vgn_bus_486_last_announced_ts"),
        ):
            with open(ts_path, encoding="utf-8") as f:
                ts_doc = yaml.safe_load(f)
            self.assertEqual(ts_doc["input_number"][key]["max"], 9999999999)

    def test_vgn_bus_calendar_nightly_prune_script_and_automation(self):
        import os
        import shlex
        import subprocess
        import sys
        import tempfile
        from datetime import date, timedelta

        with open("ha-scripts/helpers/vgn_bus_calendar_prune.yaml", encoding="utf-8") as f:
            prune_doc = yaml.safe_load(f)
        cmd_str = prune_doc["shell_command"]["prune_bus_calendar_ics"]
        argv = shlex.split(cmd_str)
        if argv[0] == "python3":
            argv[0] = sys.executable

        today = date.today()
        old_d = (today - timedelta(days=10)).strftime("%Y%m%d")
        yest_d = (today - timedelta(days=1)).strftime("%Y%m%d")
        today_d = today.strftime("%Y%m%d")
        tom_d = (today + timedelta(days=1)).strftime("%Y%m%d")

        ics_sample = (
            "BEGIN:VCALENDAR\n"
            "PRODID:-//homeassistant.io//local_calendar 1.0//EN\n"
            "VERSION:2.0\n"
            f"BEGIN:VEVENT\nUID:old-1\nDTSTART:{old_d}T063000\nDTEND:{old_d}T063500\nSUMMARY:Bus 486 Old\nEND:VEVENT\n"
            f"BEGIN:VEVENT\nUID:yest-1\nDTSTART:{yest_d}T070000\nDTEND:{yest_d}T070500\nSUMMARY:Bus 456 Yesterday\nEND:VEVENT\n"
            f"BEGIN:VEVENT\nUID:today-1\nDTSTART:{today_d}T080000\nDTEND:{today_d}T080500\nSUMMARY:Bus 486 Today\n"
            "DESCRIPTION:Type: Bus | Line: 486 | Direction: Amberg Bahnhof | Stop: \n"
            " Sulzbach-Rosenberg\\, Bischof-Heckel-Str. (de:09371:18017)\n"
            "END:VEVENT\n"
            f"BEGIN:VEVENT\nUID:tom-1\nDTSTART:{tom_d}T090000\nDTEND:{tom_d}T090500\nSUMMARY:Bus 456 Tomorrow\nEND:VEVENT\n"
            "END:VCALENDAR\n"
        )

        with tempfile.TemporaryDirectory() as td:
            ics_path = os.path.join(td, "bus_scedule.ics")
            with open(ics_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(ics_sample)
            env = {**os.environ, "BUS_ICS_PATH": ics_path}

            # First run prunes the 10-day-old event and keeps yesterday/today/tomorrow
            r1 = subprocess.run(argv, env=env, capture_output=True, text=True, check=True)
            self.assertIn("kept=3 removed=1", r1.stdout)
            with open(ics_path, encoding="utf-8") as f:
                after1 = f.read()
            self.assertTrue(after1.startswith("BEGIN:VCALENDAR\n"))
            self.assertTrue(after1.rstrip().endswith("END:VCALENDAR"))
            self.assertNotIn("UID:old-1", after1)
            self.assertIn("UID:yest-1", after1)
            self.assertIn("UID:today-1", after1)
            self.assertIn("UID:tom-1", after1)
            self.assertIn("Stop: \n Sulzbach-Rosenberg\\, Bischof-Heckel-Str.", after1)

            # Second run is a no-op (zero writes, mtime unchanged)
            mtime_before = os.stat(ics_path).st_mtime_ns
            r2 = subprocess.run(argv, env=env, capture_output=True, text=True, check=True)
            self.assertIn("kept=3 removed=0", r2.stdout)
            self.assertEqual(os.stat(ics_path).st_mtime_ns, mtime_before)

        # Verify nightly sync automation runs prune -> reload_config_entry -> delay -> sync script
        with open("ha-scripts/automations/vgn_bus_nightly_calendar_sync.yaml", encoding="utf-8") as f:
            sync_auto = yaml.safe_load(f)
        self.assertEqual(sync_auto["id"], "vgn_bus_nightly_calendar_sync")
        self.assertEqual(sync_auto["triggers"][0]["at"], "03:30:00")
        self.assertEqual(sync_auto["mode"], "single")
        actions = sync_auto["actions"]
        self.assertEqual(actions[0]["action"], "shell_command.prune_bus_calendar_ics")
        self.assertEqual(actions[1]["action"], "homeassistant.reload_config_entry")
        self.assertEqual(actions[1]["data"]["entry_id"], "01M2FC26ZZE3MRDRGAC9H3WK6K")
        self.assertIn("delay", actions[2])
        self.assertEqual(actions[3]["action"], "script.vgn_bus_sync_calendar")

    def test_robot_vacuum_waits_for_cleaning_mode_after_disabling_cleangenius(self):
        class _HALoader(yaml.SafeLoader):
            pass

        _HALoader.add_constructor("!input", lambda loader, node: f"!input {loader.construct_scalar(node)}")

        with open("ha-blueprints/script/homeassistant/robot_vacuum.yaml", encoding="utf-8") as f:
            bp = yaml.load(f, Loader=_HALoader)

        choose_step = next(step for step in bp["sequence"] if "choose" in step)
        default_seq = choose_step["default"]

        # 1. Disables CleanGenius first
        self.assertEqual(default_seq[0]["action"], "select.select_option")
        self.assertEqual(default_seq[0]["data"]["option"], "off")

        # 2. Waits up to 5s (continue_on_timeout: true) for cleaning_mode_select to become available
        wait_step = default_seq[1]
        self.assertIn("wait_template", wait_step)
        self.assertEqual(wait_step["timeout"], "00:00:05")
        self.assertIs(wait_step["continue_on_timeout"], True)

        # 3. Guards select.select_option with availability check and continue_on_error: true
        if_step = default_seq[2]
        cond_tpl = if_step["if"][0]["value_template"]
        select_step = if_step["then"][0]
        self.assertEqual(select_step["action"], "select.select_option")
        self.assertIs(select_step["continue_on_error"], True)

        # 4. Verify Jinja rendering for wait/if conditions and option mapping
        wait_jinja = self.env.from_string(wait_step["wait_template"])
        cond_jinja = self.env.from_string(cond_tpl)
        opt_jinja = self.env.from_string(select_step["data"]["option"])

        unavail_ctx = _ha_ctx({"select.og1_robot_cleaning_mode": "unavailable"})
        self.assertFalse(_is_ha_truthy(wait_jinja.render(unavail_ctx, cleaning_mode_select="select.og1_robot_cleaning_mode")))
        self.assertFalse(_is_ha_truthy(cond_jinja.render(unavail_ctx, cleaning_mode_select="select.og1_robot_cleaning_mode")))

        avail_ctx = _ha_ctx({
            "select.og1_robot_cleaning_mode": "sweeping",
            "input_select.og1_cleaning_type": "Mop",
        })
        self.assertTrue(_is_ha_truthy(wait_jinja.render(avail_ctx, cleaning_mode_select="select.og1_robot_cleaning_mode")))
        self.assertTrue(_is_ha_truthy(cond_jinja.render(avail_ctx, cleaning_mode_select="select.og1_robot_cleaning_mode")))
        self.assertEqual(str(opt_jinja.render(avail_ctx, clean_type_select="input_select.og1_cleaning_type")).strip(), "mopping")

        vac_ctx = _ha_ctx({"input_select.og1_cleaning_type": "Vacuum"})
        self.assertEqual(str(opt_jinja.render(vac_ctx, clean_type_select="input_select.og1_cleaning_type")).strip(), "sweeping")

    def test_announce_message_native_booleans_and_eg_fallback(self):
        with open("ha-scripts/scripts/announce_message.yaml", encoding="utf-8") as f:
            ann = yaml.safe_load(f)
        seq = ann["announce_message"]["sequence"]
        repeat_vars = seq[1]["repeat"]["sequence"][0]["variables"]
        if_cond = seq[1]["repeat"]["sequence"][1]["if"][0]["value_template"]

        floor_quiet_tpl = self.env.from_string(repeat_vars["floor_quiet"])
        eff_tpl = self.env.from_string(repeat_vars["effective_mode"])
        speak_tpl = self.env.from_string(repeat_vars["should_speak"])
        fallback_tpl = self.env.from_string(repeat_vars["fallback_to_eg"])
        in_targets_tpl = self.env.from_string(repeat_vars["in_targets"])
        if_tpl = self.env.from_string(if_cond)

        # floor_quiet returns native Python bool False when quiet_sensor is 'off'
        ctx_quiet_off = _ha_ctx({"binary_sensor.eg_tablet_quiet_active": "off"})
        fq = floor_quiet_tpl.render(ctx_quiet_off, t={"quiet_sensor": "binary_sensor.eg_tablet_quiet_active"}, global_quiet=False)
        self.assertIs(fq, False)
        self.assertEqual(str(eff_tpl.render(raw_mode="Auto", floor_quiet=fq)).strip(), "normal")

        # should_speak returns native Python bool False (never truthy string "false")
        self.assertIs(speak_tpl.render(in_targets=False, effective_priority="routine", legacy_activator_off=False, holiday_active=False, effective_mode="normal"), False)
        self.assertIs(speak_tpl.render(in_targets=True, effective_priority="warning", legacy_activator_off=False, holiday_active=False, effective_mode="muted"), False)
        self.assertIs(speak_tpl.render(in_targets=True, effective_priority="routine", legacy_activator_off=False, holiday_active=True, effective_mode="normal"), False)
        self.assertIs(speak_tpl.render(in_targets=True, effective_priority="routine", legacy_activator_off=False, holiday_active=False, effective_mode="silent"), False)

        # if condition explicitly casts with | bool so even string "false" evaluates False
        self.assertIs(if_tpl.render(should_speak=False, notify_ready=True), False)
        self.assertIs(if_tpl.render(should_speak="false", notify_ready=True), False)
        self.assertIs(if_tpl.render(should_speak=True, notify_ready=True), True)

        # Fallback to EG when no target-floor tablet is ready (e.g. floors=['og1'] with no OG1 tablet)
        self.assertIs(fallback_tpl.render(has_ready_target_tablet=False, t={"floor": "eg"}), True)
        self.assertIs(fallback_tpl.render(has_ready_target_tablet=False, t={"floor": "og1"}), False)
        self.assertIs(in_targets_tpl.render(t={"floor": "eg"}, target_floors=["og1"], fallback_to_eg=True), True)

        # Once OG1 tablet exists (has_ready_target_tablet=True), EG fallback turns off
        self.assertIs(fallback_tpl.render(has_ready_target_tablet=True, t={"floor": "eg"}), False)
        self.assertIs(in_targets_tpl.render(t={"floor": "eg"}, target_floors=["og1"], fallback_to_eg=False), False)

    def test_vacuum_clear_tasks_and_queue_manager_ignore_post_clean_dock_washing(self):
        with open("ha-scripts/automations/vacuum_clear_tasks_on_start.yaml", encoding="utf-8") as f:
            clear_auto = yaml.safe_load(f)
        trig_by_id = {t["id"]: t for t in clear_auto["triggers"]}
        for tid, expected_ent in (
            ("eg_cleaning_started", "sensor.eg_cleaning_robot_task_status"),
            ("og1_cleaning_started", "sensor.og1_robot_task_status"),
        ):
            t = trig_by_id[tid]
            self.assertEqual(t["entity_id"], expected_ent)
            self.assertEqual(set(t["from"]), {"completed", "idle"})
            self.assertTrue({"completed", "idle", "paused", "unavailable", "unknown"}.issubset(set(t["not_to"])))

        class _HALoader(yaml.SafeLoader):
            pass

        _HALoader.add_constructor("!input", lambda loader, node: f"!input {loader.construct_scalar(node)}")
        with open("ha-blueprints/automation/homeassistant/vacuum_queue_manager.yaml", encoding="utf-8") as f:
            qm = yaml.load(f, Loader=_HALoader)

        ts_tpl = self.env.from_string(qm["variables"]["task_status_sensor"])
        discovered = ts_tpl.render(dev_entities=["sensor.og1_robot_state", "sensor.og1_robot_task_status"])
        self.assertEqual(discovered, "sensor.og1_robot_task_status")

        cond_tpl = self.env.from_string(qm["conditions"][0]["value_template"])
        # Blocked when task_status is completed (dock wash race)
        self.assertFalse(_is_ha_truthy(cond_tpl.render(
            _ha_ctx({"sensor.og1_robot_state": "auto_emptying", "sensor.og1_robot_task_status": "completed"}),
            state_sensor="sensor.og1_robot_state",
            task_status_sensor="sensor.og1_robot_task_status",
        )))
        # Blocked for each dock maintenance state even if task_status is not completed
        for dock_state in ("washing", "returning_to_wash", "drying", "auto_emptying", "clean_add_water"):
            self.assertFalse(_is_ha_truthy(cond_tpl.render(
                _ha_ctx({"sensor.og1_robot_state": dock_state, "sensor.og1_robot_task_status": "cleaning"}),
                state_sensor="sensor.og1_robot_state",
                task_status_sensor="sensor.og1_robot_task_status",
            )), f"Should block dock state {dock_state}")
        # Allowed during active room cleaning
        self.assertTrue(_is_ha_truthy(cond_tpl.render(
            _ha_ctx({"sensor.og1_robot_state": "sweeping_and_mopping", "sensor.og1_robot_task_status": "cleaning"}),
            state_sensor="sensor.og1_robot_state",
            task_status_sensor="sensor.og1_robot_task_status",
        )))

    def test_kiosk_display_sync_targets_changed_key_without_webview_reload(self):
        with open("ha-scripts/automations/kiosk_display_settings_sync.yaml", encoding="utf-8") as f:
            sync_doc = yaml.safe_load(f)

        trigger_ids = {t.get("id") for t in sync_doc["triggers"]}
        for expected_id in (
            "startup", "reloaded", "face_toggle", "darkness_toggle",
            "camera_fps", "face_confidence", "motion_sensitivity", "darkness_limit",
            "volume_changed", "alarm_wake",
        ):
            self.assertIn(expected_id, trigger_ids)

        # Find all guarded `if` blocks in actions and map trigger.id condition -> fully_kiosk keys inside
        key_guards = {}
        for step in sync_doc["actions"]:
            if "if" not in step or "then" not in step:
                continue
            cond_tpl = step["if"][0].get("value_template", "")
            for sub in step["then"]:
                if sub.get("action") == "fully_kiosk.set_config":
                    key_guards[sub["data"]["key"]] = cond_tpl

        for reload_key in ("startURL", "defaultWebviewBackgroundColor", "cloudServiceLocation", "webcamAccess", "ignoreMotionWhenScreensaverOnOff"):
            self.assertIn(reload_key, key_guards, f"{reload_key} must be inside a guarded if block")
            tpl = self.env.from_string(key_guards[reload_key])
            for trig_id in ("startup", "reloaded"):
                self.assertTrue(_is_ha_truthy(tpl.render(trigger={"id": trig_id})), f"{reload_key} should run on {trig_id}")
            for tweak_id in ("face_confidence", "darkness_limit", "camera_fps", "motion_sensitivity", "face_toggle", "darkness_toggle"):
                self.assertFalse(_is_ha_truthy(tpl.render(trigger={"id": tweak_id})), f"{reload_key} must NOT run on {tweak_id}")

        # Targeted keys run only on startup/reloaded + their own trigger
        targeted = {
            "motionFps": "camera_fps",
            "detectFacesConfidence": "face_confidence",
            "motionSensitivity": "motion_sensitivity",
            "darknessLevel": "darkness_limit",
            "detectFaces": "face_toggle",
            "detectDarkness": "darkness_toggle",
        }
        for fk_key, own_trig in targeted.items():
            self.assertIn(fk_key, key_guards)
            tpl = self.env.from_string(key_guards[fk_key])
            self.assertTrue(_is_ha_truthy(tpl.render(trigger={"id": own_trig})))
            self.assertTrue(_is_ha_truthy(tpl.render(trigger={"id": "startup"})))
            other_trig = "darkness_limit" if own_trig != "darkness_limit" else "face_confidence"
            self.assertFalse(_is_ha_truthy(tpl.render(trigger={"id": other_trig})))


if __name__ == "__main__":
    unittest.main()
