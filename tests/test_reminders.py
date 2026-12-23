import copy
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import upt_watch as u

SQ = {"id": "1", "slug": "a", "name": "1st Test Squadron", "url": "https://x/a", "component": "Air National Guard",
      "location": "Denver", "wing": "W", "aircraft": "C-130", "UPT": True}


def job(deadline):
    return {"id": "9", "type": "UPT", "aircraft": "C-130", "deadline": deadline, "url": "https://x/9"}


class Reminders(unittest.TestCase):
    def setUp(self):
        os.environ.pop("REMIND_DAYS", None)
        os.environ["SITE_TZ"] = "America/Denver"
        self.state = {"squadrons": {}, "jobs": {}, "last_checked": None}

    def run_at(self, now, deadline="Jan 31, 2027"):
        first = self.state["last_checked"] is None
        alerts = u.update_state(self.state, [SQ], {"a": [job(deadline)]}, set(), now)
        self.state = copy.deepcopy(self.state)
        return alerts + ([] if first else u.deadline_reminders(self.state, now))

    def test_one_reminder_at_each_point(self):
        sent = []
        self.run_at("2027-01-01T18:00:00+00:00")
        for day in range(2, 32):
            for hour in (0, 9, 18, 21):
                sent += [(day, a.split(":")[0]) for a in self.run_at(f"2027-01-{day:02}T{hour:02}:17:00+00:00")]
        self.assertEqual(sent, [(17, "CLOSES IN 14 DAYS"), (24, "CLOSES IN 7 DAYS"), (29, "CLOSES IN 2 DAYS")])

    def test_waits_until_morning(self):
        self.run_at("2027-01-01T18:00:00+00:00")
        self.assertEqual(self.run_at("2027-01-17T10:17:00+00:00"), [])   # 3:17 AM in Denver
        self.assertEqual(len(self.run_at("2027-01-17T15:17:00+00:00")), 1)  # 8:17 AM

    def test_new_posting_is_not_also_a_reminder(self):
        self.run_at("2027-01-01T18:00:00+00:00")
        self.state["jobs"].clear()
        alerts = self.run_at("2027-01-22T18:00:00+00:00")
        self.assertEqual([a.split()[0] for a in alerts], ["NEW"])

    def test_extended_deadline_starts_over(self):
        self.run_at("2027-01-01T18:00:00+00:00")
        self.assertEqual(len(self.run_at("2027-01-30T18:00:00+00:00")), 1)
        self.assertIn("DEADLINE CHANGED", self.run_at("2027-01-30T21:00:00+00:00", "Mar 31, 2027")[0])
        self.assertIn("CLOSES IN 14 DAYS", self.run_at("2027-03-17T18:00:00+00:00", "Mar 31, 2027")[0])

    def test_off_and_no_deadline(self):
        self.run_at("2027-01-01T18:00:00+00:00", "Open Until Filled")
        self.assertEqual(self.run_at("2027-01-30T18:00:00+00:00", "Open Until Filled"), [])
        self.state["jobs"]["9"]["deadline"] = "Jan 31, 2027"
        os.environ["REMIND_DAYS"] = "off"
        self.assertEqual(u.deadline_reminders(self.state, "2027-01-30T18:00:00+00:00"), [])


if __name__ == "__main__":
    unittest.main()
