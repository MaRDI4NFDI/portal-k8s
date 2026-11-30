"""Run: python3 -m unittest discover -s tests/status-page"""
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__),
                                "../../apps/production/status-page"))
import collect  # noqa: E402

collect.SLEEP = lambda s: None
NOW = datetime(2026, 11, 30, 16, 5, tzinfo=timezone.utc)
WIKI = {"query": {"statistics": {"pages": 5}}}
ASK = {"head": {}, "boolean": True}
SEARCH = {"search": [{"id": "Q1"}], "success": 1}
HELLO = {"operation": "hello", "status": "ok"}
FDO = {"@id": "https://portal.mardi4nfdi.de/entity/Q1"}
PROM = {"data": {"result": [{"values": [[1796051100, "900"], [1796054700, "1615"]]}]}}
EMPTY = {"schema": 1, "history": {}}


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", None, None)


def fake_get(wiki=WIKI, search=SEARCH, wdqs=ASK, qlever=ASK, doip=HELLO, fdo=FDO,
             alerts=(), prom=PROM, previous=EMPTY):
    def get(url):
        if "wbsearchentities" in url:
            value = search
        elif "api.php" in url:
            value = wiki
        elif "query.portal" in url:
            value = wdqs
        elif "qlever.portal" in url:
            value = qlever
        elif "doip.portal" in url:
            value = doip
        elif "fdo.portal" in url:
            value = fdo
        elif "query_range" in url:
            value = prom
        elif "alertmanager" in url:
            value = alerts
        else:
            value = previous
        if isinstance(value, Exception):
            raise value
        return value
    return get


class CollectTest(unittest.TestCase):
    def run_main(self, hello=lambda host, port: True, **kw):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "status.json")
            rc = collect.main(path, fake_get(**kw), NOW, hello)
            if not os.path.exists(path):
                return rc, None
            with open(path) as f:
                return rc, json.load(f)

    def test_empty_history(self):
        rc, s = self.run_main(alerts=[{"labels": {"severity": "warning"}},
                                      {"labels": {"severity": "none"}}])
        self.assertEqual(rc, 0)
        self.assertEqual(s["generated_at"], "2026-11-30T16:05:00Z")
        self.assertEqual(
            [i["name"] for i in s["items"].values()],
            ["Wikibase", "Search", "WDQS", "QLever", "DOIP server", "FDO server"])
        self.assertTrue(all(i["ok"] for i in s["items"].values()))
        self.assertEqual(s["alerts"], {"warning": 1, "critical": 0})
        self.assertEqual(s["history"]["web.wdqs"], {"2026-11-30": [1, 1]})

    def test_bad_replies_are_down(self):
        for bad in ({"error": {"code": "internal_api_error"}}, [], None,
                    http_error(503), TimeoutError()):
            with self.subTest(bad=bad):
                _, s = self.run_main(wiki=bad, search=bad, wdqs=bad, qlever=bad,
                                     doip=bad, fdo=bad)
                self.assertFalse(any(i["ok"] for i in s["items"].values()))

    def test_empty_triple_store_is_down(self):
        _, s = self.run_main(wdqs={"boolean": False})
        self.assertFalse(s["items"]["web.wdqs"]["ok"])
        self.assertTrue(s["items"]["web.wikibase"]["ok"])

    def test_search_without_results_is_down(self):
        _, s = self.run_main(search={"search": [], "success": 1})
        self.assertFalse(s["items"]["web.search"]["ok"])
        self.assertTrue(s["items"]["web.wikibase"]["ok"])

    def test_doip_needs_http_and_tcp(self):
        def refused(host, port):
            raise ConnectionRefusedError
        for hello in (lambda host, port: False, refused):
            _, s = self.run_main(hello=hello)
            self.assertEqual([k for k, i in s["items"].items() if not i["ok"]], ["web.doip"])
        _, s = self.run_main(doip={"operation": "hello", "status": "error"})
        self.assertFalse(s["items"]["web.doip"]["ok"])

    def test_retry_once_with_a_new_request_id(self):
        replies, urls = [TimeoutError(), ASK], []

        def get(url):
            urls.append(url)
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.assertTrue(collect.check_service("k", "u?{id}", collect.ask_ok, get, None))
        self.assertEqual(len(set(urls)), 2)
        self.assertNotIn("{id}", "".join(urls))

    def test_new_service_keeps_the_history_of_the_others(self):
        prev = {"schema": 1, "history": {"web.wdqs": {"2026-11-29": [24, 24]}}}
        _, s = self.run_main(previous=prev)
        self.assertEqual(s["history"]["web.wdqs"],
                         {"2026-11-29": [24, 24], "2026-11-30": [1, 1]})
        self.assertEqual(s["history"]["web.qlever"], {"2026-11-30": [1, 1]})

    def test_alertmanager_down(self):
        rc, s = self.run_main(alerts=OSError())
        self.assertEqual((rc, s["alerts"]), (0, None))

    def test_connections(self):
        _, s = self.run_main()
        self.assertEqual(s["connections"], [["2026-11-30T15:05:00Z", 900],
                                            ["2026-11-30T16:05:00Z", 1615]])

    def test_connections_unavailable(self):
        for bad in (OSError(), {}, {"data": {"result": []}},
                    {"data": {"result": [{"values": [[1796054700, "NaN"]]}]}}):
            with self.subTest(bad=bad):
                rc, s = self.run_main(prom=bad)
                self.assertEqual((rc, s["connections"]), (0, None))
                self.assertTrue(all(i["ok"] for i in s["items"].values()))

    def test_connections_query_covers_48_hours_in_15_minute_steps(self):
        urls = []
        collect.open_connections(lambda u: urls.append(u) or PROM, NOW)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)
        self.assertEqual(int(q["end"][0]) - int(q["start"][0]), 48 * 3600)
        self.assertEqual((int(q["end"][0]), q["step"]), (int(NOW.timestamp()), ["900"]))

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
