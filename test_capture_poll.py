import datetime
import unittest

import capture_poll as cp

UTC = datetime.timezone.utc
INDEX = {"days": {"2026-12-08": {"rids": [1, 2]}}}


def at(h, m=0):  # JST h:m の時刻（UTC に直す）
    return datetime.datetime(2026, 12, 9, h, m, tzinfo=cp.JST).astimezone(UTC)


def item(rid, now, ago_min):
    return {"_id": rid, "created": (now - datetime.timedelta(minutes=ago_min)).isoformat().replace("+00:00", "Z")}


class DecideTest(unittest.TestCase):
    def test_new_item_fires(self):
        now = at(14, 23)
        self.assertEqual(cp.decide([item(3, now, 20)], INDEX, now), (True, "new", 1))

    def test_known_item_does_not_fire(self):
        now = at(14, 23)
        self.assertEqual(cp.decide([item(2, now, 20)], INDEX, now), (False, "none", 0))

    def test_old_unindexed_item_does_not_fire_forever(self):
        now = at(14, 23)
        self.assertEqual(cp.decide([item(9, now, 4 * 60)], INDEX, now), (False, "none", 0))

    def test_nightly_window_is_skipped(self):
        for h, m in ((3, 0), (4, 9), (5, 29)):
            now = at(h, m)
            self.assertEqual(cp.decide([item(3, now, 5)], INDEX, now)[:2], (False, "nightly_window"))

    def test_window_edges_are_open(self):
        for h, m in ((2, 59), (5, 30)):
            now = at(h, m)
            self.assertTrue(cp.decide([item(3, now, 5)], INDEX, now)[0])

    def test_lookback_boundary(self):
        now = at(14, 23)
        self.assertTrue(cp.decide([item(3, now, 2 * 60 + 59)], INDEX, now)[0])
        self.assertFalse(cp.decide([item(3, now, 3 * 60 + 1)], INDEX, now)[0])

    def test_unreadable_created_is_skipped_not_fatal(self):
        now = at(14, 23)
        bad = [{"_id": 7}, {"_id": 8, "created": ""}, {"_id": 9, "created": None}, item(3, now, 5)]
        self.assertEqual(cp.decide(bad, INDEX, now), (True, "new", 1))

    def test_busy_when_recent_publish_branch(self):
        now = at(14, 23)
        ts = (now - datetime.timedelta(minutes=30)).strftime("%Y%m%d%H%M%S")
        self.assertEqual(cp.decide([item(3, now, 20)], INDEX, now, ("abc\trefs/heads/claude/publish-%s-123" % ts).split())[:2], (False, "busy"))

    def test_old_publish_branch_is_not_busy(self):
        now = at(14, 23)
        ts = (now - datetime.timedelta(minutes=46)).strftime("%Y%m%d%H%M%S")
        self.assertTrue(cp.decide([item(3, now, 20)], INDEX, now, ("abc\trefs/heads/claude/publish-%s-123" % ts).split())[0])
        self.assertTrue(cp.decide([item(3, now, 20)], INDEX, now, ["refs/heads/claude/publish-garbage"])[0])

    def test_busy_when_index_changed_recently(self):
        now = at(14, 23)
        recent = now - datetime.timedelta(minutes=30)
        old = now - datetime.timedelta(minutes=46)
        self.assertEqual(cp.decide([item(3, now, 20)], INDEX, now, [], recent)[:2], (False, "busy"))
        self.assertTrue(cp.decide([item(3, now, 20)], INDEX, now, [], old)[0])
        self.assertTrue(cp.decide([item(3, now, 20)], INDEX, now, [], None)[0])

    def test_string_ids_still_match_index(self):
        now = at(14, 23)
        self.assertFalse(cp.decide([item("2", now, 20)], INDEX, now)[0])

    def test_prompt_pins_light_backfill_command(self):
        s = open("cloud_routine_prompt.md", encoding="utf-8").read()
        self.assertIn("backfill.py --target $TARGET --limit 0 --timeout 480 --max-total 1140", s)

    def test_empty_index_and_items(self):
        now = at(14, 23)
        self.assertEqual(cp.decide([], {}, now), (False, "none", 0))


if __name__ == "__main__":
    unittest.main()
