import ast
from datetime import datetime, timedelta, timezone
import json
import re
import unittest
import yaml
from jinja2.nativetypes import NativeEnvironment


def _make_jinja_env():
    env = NativeEnvironment()
    env.tests["match"] = lambda val, pat: bool(re.match(pat, str(val)))
    env.tests["search"] = lambda val, pat: bool(re.search(pat, str(val)))
    env.tests["number"] = lambda val: isinstance(val, (int, float)) and not isinstance(val, bool)
    env.filters["to_json"] = lambda val: json.dumps(val)
    env.filters["timestamp_custom"] = lambda secs, fmt="%H:%M:%S", utc=False: datetime.fromtimestamp(
        int(secs), tz=timezone.utc
    ).strftime(fmt)
    return env


def _parse_val(rendered):
    if isinstance(rendered, (list, dict, int, float, bool)):
        return rendered
    if isinstance(rendered, str):
        try:
            return ast.literal_eval(rendered.strip())
        except Exception:
            return rendered.strip()
    return rendered


class TestSafetyAndClimate(unittest.TestCase):
    def setUp(self):
        self.env = _make_jinja_env()
        with open("ha-scripts/helpers/xsense_safety_health.yaml", "r", encoding="utf-8") as f:
            self.xsense_helper = yaml.safe_load(f)
        with open("ha-scripts/automations/xsense_smoke_co_emergency_alarm.yaml", "r", encoding="utf-8") as f:
            self.xsense_emergency = yaml.safe_load(f)
        with open("ha-scripts/helpers/main_door_combined_state.yaml", "r", encoding="utf-8") as f:
            self.main_door_helper = yaml.safe_load(f)
        with open("ha-scripts/scripts/radiator_cap_timer.yaml", "r", encoding="utf-8") as f:
            self.rad_cap = yaml.safe_load(f)
        with open("ha-scripts/scripts/radiator_start_or_extend.yaml", "r", encoding="utf-8") as f:
            self.rad_extend = yaml.safe_load(f)
        with open("ha-scripts/helpers/appliance_eta.yaml", "r", encoding="utf-8") as f:
            self.eta_helper = yaml.safe_load(f)
        with open("ha-scripts/automations/dehumidifier_runtime_tracker.yaml", "r", encoding="utf-8") as f:
            self.dehum_tracker = yaml.safe_load(f)

    def _ha_globals(self, states_map=None, attrs_map=None, now_dt=None):
        states_map = states_map or {}
        attrs_map = attrs_map or {}
        now_dt = now_dt or datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)

        def _as_datetime(val):
            if isinstance(val, datetime):
                return val
            try:
                return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            except Exception:
                return None

        def _as_timestamp(val, default=None):
            dt = _as_datetime(val)
            if dt is None:
                return default
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()

        def _today_at(time_str):
            parts = [int(p) for p in str(time_str).split(":")]
            return now_dt.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0, microsecond=0)

        return {
            "now": lambda: now_dt,
            "today_at": _today_at,
            "timedelta": timedelta,
            "as_datetime": _as_datetime,
            "as_timestamp": _as_timestamp,
            "as_local": lambda dt: dt,
            "states": lambda eid: states_map.get(eid, "unknown"),
            "state_attr": lambda eid, a: attrs_map.get((eid, a)),
            "is_state": lambda eid, val: str(states_map.get(eid)) == str(val),
        }

    def test_xsense_safety_health_all_17_devices_and_hub_offline_suppression(self):
        sensor_cfg = self.xsense_helper["template"][0]["sensor"][0]
        self.assertEqual(sensor_cfg["default_entity_id"], "sensor.xsense_safety_issues")

        # Build baseline healthy states for all 17 X-Sense devices (16 smoke + 1 CO 0d, 0e absent)
        ids = [f"{i:08x}" for i in range(1, 0x13) if i != 0x0e]
        self.assertEqual(len(ids), 17)
        states = {}
        for dev in ids:
            is_co = dev.endswith("0d")
            prefix = f"binary_sensor.{'carbon_monoxide' if is_co else 'smoke'}_alarm_sbs5015498072_{dev}"
            states[f"{prefix}_{'co' if is_co else 'smoke'}_status"] = "off"
            states[f"{prefix}_{'co' if is_co else 'smoke'}_fault_status"] = "off"
            states[f"{prefix}_battery_status"] = "off"
            states[f"{prefix}_end_of_life"] = "off"
            states[f"{prefix}_online_status"] = "on"

        ctx_ok = self._ha_globals(states)
        self.env.tests["is_state"] = lambda eid, val: str(states.get(eid)) == str(val)
        self.assertEqual(_parse_val(self.env.from_string(sensor_cfg["state"]).render(ctx_ok)), 0)
        self.assertEqual(str(self.env.from_string(sensor_cfg["icon"]).render(ctx_ok)).strip(), "mdi:shield-check")

        # 14 devices offline -> hub_offline >= 12 collapses count to 1 issue (avoiding 14x storm)
        for dev in ids[:14]:
            is_co = dev.endswith("0d")
            prefix = f"binary_sensor.{'carbon_monoxide' if is_co else 'smoke'}_alarm_sbs5015498072_{dev}"
            states[f"{prefix}_online_status"] = "off"
        ctx_hub_off = self._ha_globals(states)
        self.env.tests["is_state"] = lambda eid, val: str(states.get(eid)) == str(val)
        self.assertEqual(_parse_val(self.env.from_string(sensor_cfg["state"]).render(ctx_hub_off)), 1)
        self.assertTrue(_parse_val(self.env.from_string(sensor_cfg["attributes"]["hub_offline"]).render(ctx_hub_off)))
        self.assertEqual(str(self.env.from_string(sensor_cfg["icon"]).render(ctx_hub_off)).strip(), "mdi:shield-alert")

        # Active CO alarm switches icon immediately to mdi:smoke-detector-alert (no this.state lag!)
        states["binary_sensor.carbon_monoxide_alarm_sbs5015498072_0000000d_co_status"] = "on"
        self.env.tests["is_state"] = lambda eid, val: str(states.get(eid)) == str(val)
        self.assertEqual(
            str(self.env.from_string(sensor_cfg["icon"]).render(self._ha_globals(states))).strip(),
            "mdi:smoke-detector-alert",
        )

    def test_xsense_emergency_alarm_never_touches_main_door_lock(self):
        raw = yaml.dump(self.xsense_emergency)
        self.assertNotIn("lock.main_door", raw)
        self.assertNotIn("lock.unlock", raw)
        self.assertIn("script.announce_message", raw)
        self.assertIn("light.office_lamp", raw)

    def test_main_door_combined_state_transitions(self):
        tpl = self.main_door_helper["template"][0]["sensor"][0]["state"]
        cases = [
            ({"lock.main_door": "jammed", "binary_sensor.main_door": "off"}, "Jammed"),
            ({"lock.main_door": "unavailable", "binary_sensor.main_door": "unavailable"}, "Unavailable"),
            ({"lock.main_door": "unlocked", "binary_sensor.main_door": "off", "input_select.main_door_operation_state": "Locking"}, "Locking"),
            ({"lock.main_door": "locked", "binary_sensor.main_door": "off", "input_select.main_door_operation_state": "Unlocking"}, "Unlocking"),
            ({"lock.main_door": "unlocked", "binary_sensor.main_door": "on", "input_select.main_door_operation_state": "Stable"}, "Open"),
            ({"lock.main_door": "unlocked", "binary_sensor.main_door": "off", "input_select.main_door_operation_state": "Stable"}, "Closed"),
            ({"lock.main_door": "locked", "binary_sensor.main_door": "off", "input_select.main_door_operation_state": "Stable"}, "Locked"),
        ]
        for states, expected in cases:
            rendered = str(self.env.from_string(tpl).render(self._ha_globals(states))).strip()
            self.assertEqual(rendered, expected, f"Failed for {states}")

    def test_radiator_cap_timer_no_modulo_zero_bug_and_extend_paused_state(self):
        cap_dur_tpl = self.rad_cap["radiator_cap_timer"]["sequence"][3]["else"][0]["data"]["duration"]
        # Exactly 1800s (30:00) must stay 00:30:00 (old `% 1800` gave 00:00:00 -> invalid!)
        self.assertEqual(str(self.env.from_string(cap_dur_tpl).render({"remaining_seconds": 1800})).strip(), "00:30:00")
        # 2500s -> capped to 00:30:00
        self.assertEqual(str(self.env.from_string(cap_dur_tpl).render({"remaining_seconds": 2500})).strip(), "00:30:00")
        # 65s -> preserved 00:01:05
        self.assertEqual(str(self.env.from_string(cap_dur_tpl).render({"remaining_seconds": 65})).strip(), "00:01:05")

        # Extend handles paused timer remaining HH:MM:SS
        ext_dur_tpl = self.rad_extend["radiator_start_or_extend"]["sequence"][1]["data"]["duration"]
        ctx = self._ha_globals(
            {"timer.kesser_oil_radiator_timer": "paused"},
            {("timer.kesser_oil_radiator_timer", "remaining"): "00:10:00"},
        )
        ctx["extension_seconds"] = 1800
        self.assertEqual(_parse_val(self.env.from_string(ext_dur_tpl).render(ctx)), 2400)

    def test_appliance_eta_default_entity_ids_and_formats(self):
        sensors = self.eta_helper["template"][0]["sensor"]
        washer_cfg = sensors[0]
        dryer_cfg = sensors[1]
        self.assertEqual(washer_cfg["default_entity_id"], "sensor.washer_eta")
        self.assertEqual(dryer_cfg["default_entity_id"], "sensor.dryer_eta")

        now_dt = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
        # Format 1: ISO finish timestamp
        ctx_iso = self._ha_globals(
            {"sensor.front_load_washer_current_status": "running", "sensor.front_load_washer_remaining_time": "2026-12-15T11:45:00+00:00"},
            now_dt=now_dt,
        )
        self.assertTrue(_parse_val(self.env.from_string(washer_cfg["availability"]).render(ctx_iso)))
        self.assertEqual(str(self.env.from_string(washer_cfg["state"]).render(ctx_iso)).strip(), "11:45")

        # Format 2: Numeric minutes
        ctx_min = self._ha_globals(
            {"sensor.dryer_current_status": "running", "sensor.dryer_remaining_time": "35"},
            {("sensor.dryer_remaining_time", "unit_of_measurement"): "min"},
            now_dt=now_dt,
        )
        self.assertEqual(str(self.env.from_string(dryer_cfg["state"]).render(ctx_min)).strip(), "10:35")

    def test_appliance_finished_ago_formatting_and_overnight_wrap(self):
        sensors = self.eta_helper["template"][0]["sensor"]
        washer_ago = sensors[2]
        dryer_ago = sensors[3]
        self.assertEqual(washer_ago["default_entity_id"], "sensor.washer_finished_ago")
        self.assertEqual(dryer_ago["default_entity_id"], "sensor.dryer_finished_ago")

        def _render_ago(cfg, status_ent, fin_ent, status, fin, now_dt):
            ctx = self._ha_globals({status_ent: status, fin_ent: fin}, now_dt=now_dt)
            avail = _parse_val(self.env.from_string(cfg["availability"]).render(ctx))
            val = str(self.env.from_string(cfg["state"]).render(ctx)).strip()
            return avail, val

        now_dt = datetime(2026, 12, 23, 8, 0, 0, tzinfo=timezone.utc)
        # < 1 min -> just now
        self.assertEqual(_render_ago(washer_ago, "sensor.front_load_washer_current_status", "input_text.washer_finished_time", "finished", "08:00", now_dt), (True, "08:00 · just now"))
        # 30 min -> 30m ago
        self.assertEqual(_render_ago(washer_ago, "sensor.front_load_washer_current_status", "input_text.washer_finished_time", "finished", "07:30", now_dt), (True, "07:30 · 30m ago"))
        # 75 min -> 1h 15m ago
        self.assertEqual(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "finished", "06:45", now_dt), (True, "06:45 · 1h 15m ago"))
        # 120 min -> 2h ago
        self.assertEqual(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "finished", "06:00", now_dt), (True, "06:00 · 2h ago"))
        # Overnight wrap: finished 23:50, now 00:20 -> 30m ago
        midnight_dt = datetime(2026, 12, 24, 0, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(_render_ago(washer_ago, "sensor.front_load_washer_current_status", "input_text.washer_finished_time", "finished", "23:50", midnight_dt), (True, "23:50 · 30m ago"))
        # Running or empty finish time -> unavailable; auto-power-off or offline after finishing -> persists finish time
        self.assertFalse(_render_ago(washer_ago, "sensor.front_load_washer_current_status", "input_text.washer_finished_time", "running", "07:30", now_dt)[0])
        self.assertEqual(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "off", "07:30", now_dt), (True, "07:30 · 30m ago"))
        self.assertEqual(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "unavailable", "07:30", now_dt), (True, "07:30 · 30m ago"))
        self.assertFalse(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "unavailable", "", now_dt)[0])
        self.assertFalse(_render_ago(dryer_ago, "sensor.dryer_current_status", "input_text.dryer_finished_time", "power_off", "", now_dt)[0])

        # Verify both dashboard cards wire finished_ago and ETA sensors
        for view_path in (
            "ha-views/templates/cards/washer_dryer_status.yaml",
            "ha-views/remote_dashboard/home_view_regions/washer.yaml",
        ):
            with open(view_path, encoding="utf-8") as f:
                raw = f.read()
            for eid in (
                "sensor.washer_finished_ago",
                "sensor.dryer_finished_ago",
                "sensor.washer_eta",
                "sensor.dryer_eta",
            ):
                self.assertIn(eid, raw, f"{view_path} missing {eid}")

    def test_dehumidifier_runtime_tracker_clamped_and_ignores_unavailable(self):
        trig = self.dehum_tracker["triggers"][0]
        self.assertEqual(trig["from"], "on")
        self.assertIn("unavailable", trig["not_to"])
        self.assertIn("unknown", trig["not_to"])

        val_tpl = self.dehum_tracker["actions"][0]["data"]["value"]
        now_dt = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
        ctx = self._ha_globals({"input_number.dehumidifier_run_time": "99.5"}, now_dt=now_dt)
        ctx["trigger"] = {"from_state": type("Obj", (), {"last_changed": now_dt - timedelta(hours=3)})()}
        self.assertEqual(_parse_val(self.env.from_string(val_tpl).render(ctx)), 100)


if __name__ == "__main__":
    unittest.main()
