"""Run: python3 -m unittest discover -s tests/status-page"""
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__),
                                "../../apps/production/status-page"))
import collect  # noqa: E402

collect.SLEEP = lambda s: None
NOW = datetime(2026, 11, 30, 16, 5, tzinfo=timezone.utc)
WIKI = {"query": {"statistics": {"pages": 5}}}
ASK = {"head": {}, "boolean": True}
EMPTY = {"schema": 1, "history": {}}


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", None, None)


def fake_get(wiki=WIKI, wdqs=ASK, alerts=(), previous=EMPTY):
    def get(url):
        if "api.php" in url:
            value = wiki
        elif "/sparql" in url:
            value = wdqs
        elif "alertmanager" in url:
            value = alerts
        else:
            value = previous
        if isinstance(value, Exception):
            raise value
        return value
    return get


class CollectTest(unittest.TestCase):
    def run_main(self, **kw):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "status.json")
            rc = collect.main(path, fake_get(**kw), NOW)
            if not os.path.exists(path):
                return rc, None
            with open(path) as f:
                return rc, json.load(f)

    def test_empty_history(self):
        rc, s = self.run_main(alerts=[{"labels": {"severity": "warning"}},
                                      {"labels": {"severity": "none"}}])
        self.assertEqual(rc, 0)
        self.assertEqual(s["generated_at"], "2026-11-30T16:05:00Z")
        self.assertEqual([i["name"] for i in s["items"].values()], ["Wikibase", "WDQS"])
        self.assertTrue(all(i["ok"] for i in s["items"].values()))
        self.assertEqual(s["alerts"], {"warning": 1, "critical": 0})
        self.assertEqual(s["history"]["web.wdqs"], {"2026-11-30": [1, 1]})

    def test_bad_replies_are_down(self):
        for bad in ({"error": {"code": "internal_api_error"}}, [], None,
                    http_error(503), TimeoutError()):
            with self.subTest(bad=bad):
                _, s = self.run_main(wiki=bad, wdqs=bad)
                self.assertFalse(any(i["ok"] for i in s["items"].values()))

    def test_empty_triple_store_is_down(self):
        _, s = self.run_main(wdqs={"boolean": False})
        self.assertFalse(s["items"]["web.wdqs"]["ok"])
        self.assertTrue(s["items"]["web.wikibase"]["ok"])

    def test_retry_once(self):
        replies = [TimeoutError(), ASK]

        def get(url):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.assertTrue(collect.check_service("k", "u", collect.wdqs_ok, get))

    def test_alertmanager_down(self):
        rc, s = self.run_main(alerts=OSError())
        self.assertEqual((rc, s["alerts"]), (0, None))

    def test_history_accumulates_and_expires(self):
        prev = {"schema": 1, "history": {
            "web.wdqs": {"2026-10-31": [24, 24], "2026-11-01": [24, 24],
                         "2026-11-30": [3, 4]}}}
        _, s = self.run_main(previous=prev, wdqs=OSError())
        self.assertEqual(s["history"]["web.wdqs"],
                         {"2026-11-01": [24, 24], "2026-11-30": [3, 5]})

    def test_unreadable_previous_writes_nothing(self):
        for prev in (http_error(404), http_error(500), OSError(), ["not a status"], {},
                     None, {"schema": 1}, {"schema": 1, "history": None},
                     {"schema": 2, "history": {}}):
            with self.subTest(prev=prev):
                self.assertEqual(self.run_main(previous=prev), (1, None))


if __name__ == "__main__":
    unittest.main()
