import ast
from datetime import datetime, timedelta, timezone
import json
import os
import re
import unittest
import yaml
from jinja2.nativetypes import NativeEnvironment


def _make_jinja_env():
    env = NativeEnvironment()
    env.tests["match"] = lambda val, pat: bool(re.match(pat, str(val)))
    env.tests["search"] = lambda val, pat: bool(re.search(pat, str(val)))
    env.tests["defined"] = lambda val: val is not None and not isinstance(val, type(env.undefined()))
    env.filters["to_json"] = lambda val: json.dumps(val)
    env.filters["from_json"] = lambda val: json.loads(val)
    env.filters["regex_findall"] = lambda val, pat, flags=0: re.findall(pat, str(val), flags)
    env.filters["regex_replace"] = (
        lambda val, pat="", rep="", ignorecase=False: re.sub(
            pat, rep, str(val), flags=(re.IGNORECASE if ignorecase else 0)
        )
    )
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


class TestVGNSyncAndAlerts(unittest.TestCase):
    def setUp(self):
        self.env = _make_jinja_env()
        with open("ha-scripts/scripts/vgn_bus_sync_calendar.yaml", "r", encoding="utf-8") as f:
            self.sync_script = yaml.safe_load(f)
        with open("ha-scripts/automations/vgn_bus_departure_background_update.yaml", "r", encoding="utf-8") as f:
            self.bg_auto = yaml.safe_load(f)
        with open("ha-scripts/automations/vgn_bus_departure_alerts.yaml", "r", encoding="utf-8") as f:
            self.alerts_auto = yaml.safe_load(f)

    def _ha_globals(self, states_map=None, now_dt=None):
        states_map = states_map or {}
        now_dt = now_dt or datetime(2026, 12, 15, 7, 10, 0, tzinfo=timezone.utc)

        def _as_datetime(val):
            if isinstance(val, datetime):
                return val
            if not val:
                return None
            try:
                return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            except Exception:
                try:
                    return datetime.strptime(str(val), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except Exception:
                    return None

        def _as_timestamp(val, default=None):
            dt = _as_datetime(val)
            if dt is None:
                return default
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()

        def _as_local(dt):
            return dt

        def _states(entity_id):
            return states_map.get(entity_id, "unknown")

        def _is_state(entity_id, val):
            return str(states_map.get(entity_id)) == str(val)

        return {
            "now": lambda: now_dt,
            "timedelta": timedelta,
            "as_datetime": _as_datetime,
            "as_timestamp": _as_timestamp,
            "as_local": _as_local,
            "states": _states,
            "is_state": _is_state,
        }

    def test_vgn_sync_queries_slices_and_date_scoping(self):
        seq = self.sync_script["vgn_bus_sync_calendar"]["sequence"]
        vars_block = seq[1]["variables"]
        ctx = self._ha_globals()
        ctx["sync_date"] = "20261215"
        ctx["target_calendar"] = "calendar.bus_scedule"

        target_date_iso = _parse_val(
            self.env.from_string(vars_block["target_date_iso"]).render(
                {**ctx, "date_str": self.env.from_string(vars_block["date_str"]).render(ctx)}
            )
        )
        self.assertEqual(target_date_iso, "2026-12-15")

        queries = vars_block["queries"]
        amberg_slices = [q for q in queries if q["id"] == "de:09361:19500"]
        self.assertGreaterEqual(len(amberg_slices), 13)
        self.assertFalse(amberg_slices[0]["overlap_dedup"])
        self.assertTrue(all(q["overlap_dedup"] is True for q in amberg_slices[1:]))

        # First calendar.get_events pre-fetches full target day before loop
        prefetch = seq[2]
        self.assertEqual(prefetch["action"], "calendar.get_events")
        self.assertIn("cal_start_dt", prefetch["data"]["start_date_time"])

    def test_vgn_sync_handles_null_destination_exact_line_match_and_minute_dedup(self):
        repeat_seq = self.sync_script["vgn_bus_sync_calendar"]["sequence"][3]["repeat"]["sequence"]
        events_vars = repeat_seq[2]["variables"]

        ctx = self._ha_globals()
        ctx["cal_entity"] = "calendar.bus_scedule"
        ctx["stop_item"] = {
            "id": "de:09361:19500",
            "name": "Amberg Bahnhof",
            "lines": ["486", "456"],
            "dir_filter": "sulzbach",
            "overlap_dedup": True,
        }
        ctx["existing_calendar_data"] = {
            "calendar.bus_scedule": {
                "events": [
                    {
                        "summary": "Bus 486 - Sulzbach-Rosenberg",
                        "start": "2026-12-15T14:00:30+00:00",  # Same minute (14:00)
                    }
                ]
            }
        }
        existing_sigs = _parse_val(self.env.from_string(events_vars["existing_signatures"]).render(ctx))
        ctx["existing_signatures"] = existing_sigs

        ctx["raw_events"] = [
            # Line 486 at same minute 14:00:00 -> deduplicated against existing 14:00:30!
            {
                "transportation": {"number": "Bus 486", "destination": None, "direction": "Sulzbach-Rosenberg", "product": {"name": "Bus"}},
                "departureTimePlanned": "2026-12-15T14:00:00+00:00",
            },
            # Line 4860 must NOT match '486' in ['486', '456']!
            {
                "transportation": {"number": "4860", "destination": {"name": "Sulzbach-Rosenberg"}, "product": {"name": "Bus"}},
                "departureTimePlanned": "2026-12-15T14:15:00+00:00",
            },
            # Valid Line 456 with null destination falling back to direction
            {
                "transportation": {"number": "456", "destination": None, "direction": "Sulzbach-Rosenberg", "product": {"name": "Bus"}},
                "departureTimePlanned": "2026-12-15T14:30:45+00:00",
            },
        ]

        created = _parse_val(self.env.from_string(events_vars["events_to_create"]).render(ctx))
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["summary"], "Bus 456 - Sulzbach-Rosenberg")
        self.assertEqual(created[0]["start"], "2026-12-15 14:30:00")

    def test_vgn_background_update_baseline_handles_outbound_and_return_and_holiday_pause(self):
        # Holiday pause condition at automation top level
        top_conds = self.bg_auto["conditions"]
        self.assertTrue(
            any("eg_holiday_marker" in str(c) for c in top_conds),
            "Background update must pause when Holiday Mode is on",
        )

        # Evaluate baseline_countdowns across outbound & return watches
        actions = self.bg_auto["actions"]
        vars_action = actions[2]["variables"]
        now_dt = datetime(2026, 12, 15, 13, 0, 0, tzinfo=timezone.utc)
        ctx = self._ha_globals(now_dt=now_dt)
        ctx["now_ts"] = now_dt.timestamp()
        ctx["transit_watches"] = actions[0]["variables"]["transit_watches"]
        ctx["events"] = [
            {
                "summary": "Bus 486 - Amberg",
                "description": "Type: Bus | Line: 486 | Direction: Amberg | Stop: H (de:09371:18017)",
                "start": "2026-12-15T13:18:00+00:00",
            },
            {
                "summary": "Bus 486 - Sulzbach-Rosenberg",
                "description": "Type: Bus | Line: 486 | Direction: Sulzbach-Rosenberg | Stop: Amberg Bahnhof (de:09361:19500)",
                "start": "2026-12-15T13:25:00+00:00",
            },
            {
                "summary": "Bus 456 - Sulzbach-Rosenberg",
                "description": "Type: Bus | Line: 456 | Direction: Sulzbach-Rosenberg | Stop: Amberg Bahnhof (de:09361:19500)",
                "start": "2026-12-15T13:42:00+00:00",
            },
        ]

        baselines = _parse_val(self.env.from_string(vars_action["baseline_countdowns"]).render(ctx))
        by_helper = {item["helper"]: item["value"] for item in baselines}
        self.assertEqual(by_helper["input_number.vgn_bus_486_minutes"], 18)
        self.assertEqual(by_helper["input_number.vgn_bus_back_486_minutes"], 25)
        self.assertEqual(by_helper["input_number.vgn_bus_back_456_minutes"], 42)
        self.assertEqual(by_helper["input_number.vgn_bus_456_minutes"], -1)

    def test_vgn_background_update_detects_cancellation_and_5min_delay(self):
        # Locate live_info template structurally inside actions[4]["then"]
        live_info_tpl = None
        for step in self.bg_auto["actions"][4]["then"]:
            if isinstance(step, dict) and "repeat" in step:
                for sub in step["repeat"]["sequence"]:
                    if isinstance(sub, dict) and "then" in sub:
                        inner = sub["then"][0]["repeat"]["sequence"]
                        live_info_tpl = inner[0]["variables"]["live_info"]
                        break
        self.assertIsNotNone(live_info_tpl)

        now_dt = datetime(2026, 12, 15, 7, 0, 0, tzinfo=timezone.utc)
        ctx = self._ha_globals(now_dt=now_dt)
        ctx["now_ts"] = now_dt.timestamp()
        ctx["w_line"] = "486"
        ctx["w_dir"] = "amberg"
        ctx["raw_events"] = [
            {
                "transportation": {"number": "486", "destination": {"name": "Amberg"}},
                "departureTimePlanned": "2026-12-15T07:10:00+00:00",
                "departureTimeEstimated": "2026-12-15T07:17:00+00:00",
                "isCancelled": True,
            }
        ]
        live_info = _parse_val(self.env.from_string(live_info_tpl).render(ctx))
        self.assertTrue(live_info["cancelled"])
        self.assertEqual(live_info["delay"], 7)
        self.assertEqual(live_info["mins"], 17)

    def test_vgn_alerts_dedup_180s_and_direction_aware_override(self):
        cond_tpl = self.alerts_auto["conditions"][0]["value_template"]
        now_dt = datetime(2026, 12, 15, 7, 0, 0, tzinfo=timezone.utc)

        # Case 1: direction-aware mute '-486@07:10@amberg' suppresses outbound 486 at 07:10
        states = {
            "input_boolean.vgn_bus_486_alerts_enabled": "on",
            "input_text.vgn_bus_alert_overrides": "-486@07:10@amberg",
            "input_number.vgn_bus_486_last_announced_ts": str(now_dt.timestamp() - 600),
        }
        ctx = self._ha_globals(states_map=states, now_dt=now_dt)
        ctx["trigger"] = {
            "calendar_event": {
                "summary": "Bus 486 - Amberg",
                "description": "Type: Bus | Line: 486 | Direction: Amberg",
                "start": "2026-12-15T07:10:00+00:00",
            }
        }
        self.assertFalse(_parse_val(self.env.from_string(cond_tpl).render(ctx)))

        # Case 2: outbound mute does NOT mute return Sulzbach bus at same time!
        states["input_boolean.vgn_bus_back_486_alerts_enabled"] = "on"
        ctx2 = self._ha_globals(states_map=states, now_dt=now_dt)
        ctx2["trigger"] = {
            "calendar_event": {
                "summary": "Bus 486 - Sulzbach-Rosenberg",
                "description": "Type: Bus | Line: 486 | Direction: Sulzbach-Rosenberg",
                "start": "2026-12-15T07:10:00+00:00",
            }
        }
        self.assertTrue(_parse_val(self.env.from_string(cond_tpl).render(ctx2)))

        # Case 3: recently announced outbound < 180s does NOT suppress return bus,
        # while recently announced return < 180s DOES suppress duplicate return trigger
        states["input_number.vgn_bus_486_last_announced_ts"] = str(now_dt.timestamp() - 60)
        self.assertTrue(_parse_val(self.env.from_string(cond_tpl).render(ctx2)))
        states["input_number.vgn_bus_back_486_last_announced_ts"] = str(now_dt.timestamp() - 60)
        self.assertFalse(_parse_val(self.env.from_string(cond_tpl).render(ctx2)))


if __name__ == "__main__":
    unittest.main()
