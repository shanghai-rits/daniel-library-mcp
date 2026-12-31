import unittest

import library
import live


class SnapshotTests(unittest.TestCase):
    def test_preview_does_not_change_live_map(self):
        draft = live.seed()
        item = next(r for r in draft["locations"] if r["call_start"] == "N607")
        item.update(name="Preview only", aliases="sandbox-room")
        route = live.install(draft, query={"destination": "sandbox-room", "accessible": True})
        self.assertEqual(route["destination"]["name"], "Preview only")
        self.assertEqual(route["destination"]["id"], item["id"])
        self.assertTrue(route["totals"]["step_free"])
        self.assertNotEqual(library.find_location("N607")["name"], "Preview only")

    def test_reject_invalid_edits(self):
        for field, value in [("x", -100), ("floor", "9F"), ("call_start", "orphan")]:
            draft = live.seed()
            draft["locations"][0][field] = value
            with self.assertRaises(ValueError):
                live.install(draft)
        draft = live.seed()
        draft["corridors"]["5F"]["edges"].append(["missing", "wp1"])
        with self.assertRaises(ValueError):
            live.install(draft)


if __name__ == "__main__":
    unittest.main()
