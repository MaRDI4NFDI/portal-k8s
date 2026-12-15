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
LATENCY = {"0.5": "0.0591", "0.95": "0.91649", "0.99": "10"}
AVERAGE = {"data": {"result": [{"value": [1796054700, "1234.56"]}]}}
READY = {"data": {"result": [{"value": [1796054700, "1"]}]}}
NOT_READY = {"data": {"result": [{"value": [1796054700, "0"]}]}}
EMPTY = {"schema": 1, "history": {}}


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", None, None)


def fake_get(wiki=WIKI, search=SEARCH, wdqs=ASK, qlever=ASK, doip=HELLO, fdo=FDO,
             alerts=(), prom=PROM, previous=EMPTY,
             health=True, worker=READY, database=READY, latency=LATENCY, average=AVERAGE):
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
        elif url.endswith("/api/health"):
            value = health
        elif "prefect-worker" in url:
            value = worker
        elif "postgresql" in url:
            value = database
        elif "request_duration" in url:
            value = latency
            if isinstance(value, dict) and "0.5" in value:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
                quantile = query.split("(")[1].split(",")[0]
                value = {"data": {"result": [{"values": [[1796054700, value[quantile]]]}]}}
        elif "avg_over_time" in url:
            value = average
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


def flow(last="COMPLETED", planned=True, late=False, paused=False, active=True):
    return {"last": last, "planned": planned, "late": late,
            "paused": paused, "active": active}


def fake_post(flows):
    def post(path, body):
        if isinstance(flows, Exception):
            raise flows
        if path == "/deployments/filter":
            assert body["work_pools"]["name"]["any_"] == ["prod-k8s-pool"]
            return [{"id": i, "paused": f["paused"], "schedules": [{"active": f["active"]}]}
                    for i, f in enumerate(flows)][body["offset"]:body["offset"] + body["limit"]]
        runs = body["flow_runs"]
        f = flows[runs["deployment_id"]["any_"][0]]
        # expected_start_time is kept when a run is rescheduled or retried, so it must not be used.
        assert "expected_start_time" not in runs
        when = runs.get("next_scheduled_start_time", {})
        if "after_" in when:
            return [{}] if f["planned"] else []
        if "before_" in when:
            assert when["before_"] == "2026-11-30T15:05:00Z"
            return [{}] if f["late"] else []
        return [{"state_type": f["last"]}] if f["last"] else []
    return post


class CollectTest(unittest.TestCase):
    def run_main(self, hello=lambda host, port: True, flows=(flow(), flow()), **kw):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "status.json")
            rc = collect.main(path, fake_get(**kw), NOW, hello, fake_post(flows))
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
            ["Wikibase", "Search", "WDQS", "QLever", "DOIP server", "FDO server",
             "Server", "Worker", "Database", "Scheduler", "All components", "All flows"])
        self.assertTrue(all(i["ok"] for i in s["items"].values()))
        self.assertEqual(s["alerts"], {"warning": 1, "critical": 0})
        self.assertEqual(s["history"]["web.wdqs"], {"2026-11-30": [1, 1]})

    def test_bad_replies_are_down(self):
        for bad in ({"error": {"code": "internal_api_error"}}, [], None,
                    http_error(503), TimeoutError()):
            with self.subTest(bad=bad):
                _, s = self.run_main(wiki=bad, search=bad, wdqs=bad, qlever=bad,
                                     doip=bad, fdo=bad)
                self.assertFalse(any(i["ok"] for i in s["items"].values() if i["group"] == "public"))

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

    def test_connections_average_of_7_days(self):
        _, s = self.run_main()
        self.assertEqual(s["connections_avg_7d"], 1235)

    def test_connections_average_unavailable(self):
        for bad in (OSError(), {}, {"data": {"result": []}},
                    {"data": {"result": [{"value": [1796054700, "NaN"]}]}}):
            with self.subTest(bad=bad):
                rc, s = self.run_main(average=bad)
                self.assertEqual((rc, s["connections_avg_7d"]), (0, None))
                self.assertIsNotNone(s["connections"])

    def test_connections_average_query(self):
        urls = []
        collect.average_connections(lambda u: urls.append(u) or AVERAGE, NOW)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)
        self.assertIn("[7d:15m]", q["query"][0])
        self.assertEqual(q["time"], [str(int(NOW.timestamp()))])

    def test_latency(self):
        _, s = self.run_main()
        self.assertEqual(s["latency"], [["2026-11-30T16:05:00Z", 0.059, 0.916, 10.0]])

    def test_latency_skips_times_without_requests(self):
        def reply(*values):
            return {"data": {"result": [{"values": [list(v) for v in values]}]}}
        get = lambda url: reply((1796051100, "NaN"), (1796054700, "2"))
        self.assertEqual(collect.request_latency(get, NOW),
                         [["2026-11-30T16:05:00Z", 2.0, 2.0, 2.0]])

    def test_latency_unavailable(self):
        for bad in (OSError(), {}, {"data": {"result": []}},
                    {"0.5": "NaN", "0.95": "NaN", "0.99": "NaN"}):
            with self.subTest(bad=bad):
                rc, s = self.run_main(latency=bad)
                self.assertEqual((rc, s["latency"]), (0, None))
                self.assertIsNotNone(s["connections"])

    def test_latency_query_covers_the_time_between_samples(self):
        urls = []
        values = {"data": {"result": [{"values": [[1796054700, "1"]]}]}}
        collect.request_latency(lambda u: urls.append(u) or values, NOW)
        queries = [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query) for u in urls]
        self.assertEqual(len(queries), 3)
        for q in queries:
            self.assertIn("[15m]", q["query"][0])
            self.assertEqual((int(q["end"][0]) - int(q["start"][0]), q["step"]),
                             (48 * 3600, ["900"]))

    def prefect(self, **kw):
        rc, s = self.run_main(**kw)
        self.assertEqual(rc, 0)
        return {k.split(".")[1]: i["ok"] for k, i in s["items"].items()
                if i["group"] == "prefect"}, s

    def test_prefect_ok(self):
        ok, s = self.prefect()
        self.assertEqual(set(ok.values()), {True})
        self.assertEqual(s["flows"],
                         {"total": 2, "last_ok": 2, "scheduled": 2, "late": 0, "ok": 2})

    def test_prefect_flow_problems(self):
        for bad, scheduler in ((flow(last="FAILED"), True), (flow(last="CRASHED"), True),
                               (flow(last=None), True), (flow(late=True), True),
                               (flow(planned=False), False)):
            with self.subTest(bad=bad):
                ok, s = self.prefect(flows=(flow(), bad))
                self.assertEqual((ok["flows"], ok["scheduler"], ok["components"]),
                                 (False, scheduler, scheduler))
                self.assertEqual((s["flows"]["ok"], s["flows"]["total"]), (1, 2))

    def test_prefect_ignores_paused_and_unscheduled(self):
        ok, s = self.prefect(flows=(flow(), flow(None, paused=True), flow(None, active=False)))
        self.assertEqual((ok["flows"], s["flows"]["total"]), (True, 1))

    def test_prefect_reads_all_pages(self):
        _, s = self.prefect(flows=tuple(flow() for _ in range(401)))
        self.assertEqual(s["flows"]["total"], 401)

    def test_prefect_without_scheduled_flows(self):
        prev = {"schema": 1, "history": {"prefect.scheduler": {"2026-11-29": [96, 96]}}}
        ok, s = self.prefect(flows=(), previous=prev)
        self.assertEqual((ok["scheduler"], ok["components"], ok["flows"]), (None, True, None))
        self.assertEqual(s["history"]["prefect.scheduler"], {"2026-11-29": [96, 96]})

    def test_prefect_login_fails(self):
        ok, s = self.prefect(flows=http_error(401))
        self.assertEqual((ok["server"], ok["scheduler"], ok["components"], ok["flows"]),
                         (True, None, None, None))
        self.assertIsNone(s["flows"])
        self.assertEqual(s["history"]["prefect.flows"], {})

    def test_slow_prefect_is_unknown_and_stops_early(self):
        clock, calls = [0], []
        post = fake_post(tuple(flow() for _ in range(50)))

        def slow(path, body):
            calls.append(path)
            clock[0] += 9
            return post(path, body)
        old = collect.CLOCK
        collect.CLOCK = lambda: clock[0]
        try:
            items, flows = collect.collect_prefect(fake_get(), slow, NOW)
        finally:
            collect.CLOCK = old
        self.assertIsNone(flows)
        self.assertEqual([items[f"prefect.{k}"]["ok"] for k in
                          ("server", "scheduler", "components", "flows")],
                         [True, None, None, None])
        self.assertLessEqual(len(calls), 7)

    def test_prefect_component_down_or_unknown(self):
        ok, _ = self.prefect(worker=NOT_READY, database=OSError())
        self.assertEqual((ok["worker"], ok["database"], ok["components"]), (False, None, False))
        ok, _ = self.prefect(database={"data": {"result": []}})
        self.assertEqual((ok["database"], ok["components"]), (None, None))
        ok, _ = self.prefect(health=OSError(), flows=OSError())
        self.assertEqual((ok["server"], ok["components"], ok["flows"]), (False, False, None))

    def test_prefect_post_sends_the_login_and_publishes_nothing_of_it(self):
        seen = []
        old = collect.get_json
        collect.get_json = lambda url, **kw: seen.append((url, kw))
        os.environ["PREFECT_AUTH_STRING"] = "user:pa:ss"
        try:
            collect.prefect_post("/x", {"a": 1})
        finally:
            collect.get_json = old
            del os.environ["PREFECT_AUTH_STRING"]
        self.assertEqual(seen[0][1]["headers"], {"Authorization": "Basic dXNlcjpwYTpzcw=="})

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
