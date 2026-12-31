import os
import sys
import unittest
from datetime import datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from models.core_model import (
    BDT,
    compute_schedule_status,
    minutes_to_ampm,
    parse_time_to_minutes,
)


class TestCoreSchedule(unittest.TestCase):
    def test_parse_and_format_ampm(self):
        self.assertEqual(parse_time_to_minutes("12:00 AM"), 0)
        self.assertEqual(parse_time_to_minutes("10:00 AM"), 600)
        self.assertEqual(parse_time_to_minutes("12:00 PM"), 720)
        self.assertEqual(parse_time_to_minutes("10:00 PM"), 1320)
        self.assertEqual(parse_time_to_minutes("22:30"), 1350)
        self.assertEqual(minutes_to_ampm(0), "12:00 AM")
        self.assertEqual(minutes_to_ampm(720), "12:00 PM")
        self.assertEqual(minutes_to_ampm(1320), "10:00 PM")

    def test_daytime_window_10am_to_10pm(self):
        # 2:30 PM BDT -> active, sleeping in 7h 30m
        now = datetime(2026, 12, 31, 14, 30, 0, tzinfo=BDT)
        st = compute_schedule_status("SCHEDULED_10_22", 600, 1320, now_bdt=now)
        self.assertTrue(st["in_active_window"])
        self.assertFalse(st["should_sleep"])
        self.assertEqual(st["next_event"], "SLEEP")
        self.assertEqual(st["seconds_until_next"], 7 * 3600 + 30 * 60)

        # 11:00 PM BDT -> sleep window, waking in 11h
        night = datetime(2026, 12, 31, 23, 0, 0, tzinfo=BDT)
        st_n = compute_schedule_status("SCHEDULED_10_22", 600, 1320, now_bdt=night)
        self.assertFalse(st_n["in_active_window"])
        self.assertTrue(st_n["should_sleep"])
        self.assertEqual(st_n["next_event"], "WAKE")
        self.assertEqual(st_n["seconds_until_next"], 11 * 3600)

    def test_midnight_end_window_12pm_to_12am(self):
        # 12:00 PM (720) -> 12:00 AM (0)
        aft = datetime(2026, 12, 31, 14, 30, 0, tzinfo=BDT)
        st = compute_schedule_status("SCHEDULED_10_22", 720, 0, now_bdt=aft)
        self.assertTrue(st["in_active_window"])
        self.assertFalse(st["should_sleep"])
        self.assertEqual(st["next_event"], "SLEEP")
        self.assertEqual(st["next_event_label"], "12:00 AM")
        self.assertEqual(st["seconds_until_next"], 9 * 3600 + 30 * 60)

        # 2:00 AM BDT -> sleep window, waking at 12:00 PM (10h)
        early = datetime(2026, 12, 31, 2, 0, 0, tzinfo=BDT)
        st_e = compute_schedule_status("SCHEDULED_10_22", 720, 0, now_bdt=early)
        self.assertFalse(st_e["in_active_window"])
        self.assertTrue(st_e["should_sleep"])
        self.assertEqual(st_e["next_event"], "WAKE")
        self.assertEqual(st_e["next_event_label"], "12:00 PM")
        self.assertEqual(st_e["seconds_until_next"], 10 * 3600)

    def test_pre_wake_grace_and_full_24_7(self):
        # 9:59 AM BDT with 10:00 AM start -> pre-wake grace, should NOT sleep
        grace = datetime(2026, 12, 31, 9, 59, 0, tzinfo=BDT)
        st_g = compute_schedule_status("SCHEDULED_10_22", 600, 1320, now_bdt=grace)
        self.assertFalse(st_g["should_sleep"])
        self.assertEqual(st_g["next_event"], "SLEEP")

        st_full = compute_schedule_status("FULL_24_7", 600, 1320, now_bdt=grace)
        self.assertFalse(st_full["is_scheduled"])
        self.assertFalse(st_full["should_sleep"])
        self.assertEqual(st_full["next_event"], "NONE")


if __name__ == "__main__":
    unittest.main()
