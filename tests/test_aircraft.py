import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import upt_watch as u

GROUPS = {
    "heavy": "C-130 KC-135 C-17 KC-46 C-5 B-52 B-1 B-2 C-40 KC-10 E-3 E-8 MC-12 C-12 C-32 HC-130 AC-130 RC-135 P-8",
    "fighter": "F-16 F-35 F-22 F-15 F-15C F-15E F-15EX A-10 OA-1K",
    "helo": "HH-60 H-60 MH-139 UH-1 CV-22",
    "drone": "MQ-9 RQ-4",
    "trainer": "T-6 T-38 T-1",
}


class AircraftGroups(unittest.TestCase):
    def test_every_aircraft(self):
        for group, names in GROUPS.items():
            for name in names.split():
                self.assertEqual(u._aircraft_group(name), group, name)

    def test_lists_and_unknowns(self):
        self.assertEqual(u._aircraft_group("KC-135, KC-46"), "heavy")
        self.assertEqual(u._aircraft_group(""), "other")
        self.assertEqual(u._aircraft_group("Glider"), "other")


if __name__ == "__main__":
    unittest.main()
