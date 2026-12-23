import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import upt_watch as u

PUSH = {"NTFY_TOPIC": "t"}
EMAIL = {"EMAIL_TO": "me@x.com", "SMTP_USER": "bot@x.com", "SMTP_PASSWORD": "abcd efgh"}


class Alerts(unittest.TestCase):
    def run_notify(self, env, alerts, queue, fail=()):
        sent = {}

        def sender(name):
            def send(items):
                if name in fail:
                    raise OSError("down")
                sent[name] = items
            return send
        channels = {n: (sender(n), needs) for n, (_, needs) in u.CHANNELS.items()}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(u, "CHANNELS", channels):
            return sent, u.notify(alerts, queue)

    def test_only_what_is_set_up(self):
        self.assertEqual(self.run_notify(PUSH, ["A"], {})[0], {"push": ["A"]})
        self.assertEqual(self.run_notify(EMAIL, ["A"], {})[0], {"email": ["A"]})
        self.assertEqual(self.run_notify({**PUSH, **EMAIL}, ["A"], {})[0], {"push": ["A"], "email": ["A"]})
        self.assertEqual(self.run_notify({}, ["A"], {}), ({}, {}))

    def test_failure_retries_only_that_one(self):
        sent, failed = self.run_notify({**PUSH, **EMAIL}, ["A"], {}, fail=("email",))
        self.assertEqual((sent, failed), ({"push": ["A"]}, {"email": ["A"]}))
        sent, failed = self.run_notify({**PUSH, **EMAIL}, ["B"], failed)
        self.assertEqual((sent, failed), ({"push": ["B"], "email": ["A", "B"]}, {}))

    def test_nothing_to_send_and_old_queue(self):
        self.assertEqual(self.run_notify(PUSH, [], {}), ({}, {}))
        self.assertEqual(self.run_notify(PUSH, [], ["old"])[0], {"push": ["old"]})


if __name__ == "__main__":
    unittest.main()
