"""Status collector for the MaRDI portal status page (stdlib only)."""
import base64
import json
import math
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

USER_AGENT = "mardi-status-page"
ISO = "%Y-%m-%dT%H:%M:%SZ"
HISTORY_DAYS = 30
TIMEOUT = 12  # seconds; Varnish gives up on the wiki after 10
SLEEP = time.sleep
CLOCK = time.monotonic

ALERTS_URL = ("http://kube-prometheus-kube-prome-alertmanager.kube-prometheus.svc:9093"
              "/api/v2/alerts?active=true&silenced=false&inhibited=false")
PROMETHEUS_URL = "http://kube-prometheus-kube-prome-prometheus.kube-prometheus.svc:9090/api/v1"
CONNECTIONS_QUERY = ('sum(traefik_open_connections'
                     '{namespace="production",entrypoint="websecure"})')
# Average of the same 15-minute samples over the last 7 days.
CONNECTIONS_AVERAGE_QUERY = f"avg_over_time({CONNECTIONS_QUERY}[7d:15m])"
# Every sample covers the 15 minutes before it, so that no request is left out.
LATENCY_QUERY = ('histogram_quantile({quantile}, sum(rate('
                 'traefik_entrypoint_request_duration_seconds_bucket'
                 '{{namespace="production",entrypoint="websecure"}}[15m])) by (le))')
LATENCY_QUANTILES = (0.5, 0.95, 0.99)
GRAPH_HOURS = 48
GRAPH_STEP = 15 * 60  # seconds; the interval of the CronJob
PREFECT_URL = "http://prefect-server.prefect.svc:4200/api"
PREFECT_POOL = "prod-k8s-pool"  # staging uses the same server with another work pool
PREFECT_FINAL = ["COMPLETED", "FAILED", "CRASHED", "CANCELLED"]
PREFECT_LATE = timedelta(hours=1)
PREFECT_BUDGET = 60  # seconds for all flow queries, so that a slow Prefect cannot stop the job
PREFECT_PAGE = 200  # most deployments that one request returns
# Number of ready pods, 0 or more; no result means unknown.
WORKER_QUERY = ('sum(kube_deployment_status_replicas_ready'
                '{namespace="production",deployment="prefect-worker"})')
DATABASE_QUERY = ('sum(kube_pod_status_ready'
                  '{namespace="prefect",pod=~"postgresql-.*",condition="true"})')
PREVIOUS_URL = ("https://raw.githubusercontent.com/MaRDI4NFDI/portal-status"
                "/data/status.json")


def wikibase_ok(reply):
    """The API reports errors with HTTP 200, so look for the actual data."""
    return isinstance(reply["query"]["statistics"]["pages"], int)


def search_ok(reply):
    return len(reply["search"]) > 0


def ask_ok(reply):
    return reply["boolean"] is True


def doip_ok(reply):
    return reply["operation"] == "hello" and reply["status"] == "ok"


def fdo_ok(reply):
    return reply["@id"].endswith("/Q1")


ASK_QUERY = "/sparql?" + urllib.parse.urlencode({"query": "ASK { ?s ?p ?o }"})
WIKI_API = "https://portal.mardi4nfdi.de/w/api.php?format=json&requestid={id}"

# (key, name, url, reply check). "{id}" is replaced by a new value for every request:
# Varnish caches an error page for 30 s, so a retry would only see the same error.
SERVICES = [
    # The API, not a wiki page: Varnish can serve pages while MediaWiki is down.
    ("web.wikibase", "Wikibase",
     WIKI_API + "&action=query&meta=siteinfo&siprop=statistics", wikibase_ok),
    ("web.search", "Search",
     WIKI_API + "&action=wbsearchentities&search=algebra&language=en&limit=1", search_ok),
    # The SPARQL endpoint, not the UI: the UI loads while the backend is down.
    ("web.wdqs", "WDQS", "https://query.portal.mardi4nfdi.de" + ASK_QUERY, ask_ok),
    ("web.qlever", "QLever", "https://qlever.portal.mardi4nfdi.de" + ASK_QUERY, ask_ok),
    ("web.doip", "DOIP server", "https://doip.portal.mardi4nfdi.de/doip/hello", doip_ok),
    ("web.fdo", "FDO server", "https://fdo.portal.mardi4nfdi.de/fdo/Q1", fdo_ok),
]

# Services that must also answer a DOIP hello on their TCP port: key -> (host, port).
DOIP_ENDPOINTS = {"web.doip": ("doip.portal.mardi4nfdi.de", 3567)}
# DOIP header: version, message type, operation, flags, object id length, payload length.
DOIP_HEADER = struct.Struct(">BBBBHI")
DOIP_VERSION, DOIP_REQUEST, DOIP_RESPONSE, DOIP_HELLO = 0x02, 0x01, 0x02, 0x01


def _log(source, exc):
    print(f"{source}: {type(exc).__name__}", file=sys.stderr)


def get_json(url, timeout=TIMEOUT, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/sparql-results+json, application/json",
        "Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def doip_hello(host, port, timeout=TIMEOUT):
    """Send a DOIP hello over TLS; True when the server answers it with a response."""
    context = ssl.create_default_context()
    # The server uses a self-signed certificate (CN=localhost), so it cannot be verified.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host) as conn:
            conn.sendall(DOIP_HEADER.pack(DOIP_VERSION, DOIP_REQUEST, DOIP_HELLO, 0, 0, 0))
            reply = b""
            while len(reply) < DOIP_HEADER.size:
                chunk = conn.recv(DOIP_HEADER.size - len(reply))
                if not chunk:
                    return False
                reply += chunk
    version, msg_type, operation = DOIP_HEADER.unpack(reply)[:3]
    return (version, msg_type, operation) == (DOIP_VERSION, DOIP_RESPONSE, DOIP_HELLO)


def check(key, probe):
    for attempt in range(2):
        try:
            if probe():
                return True
            print(f"{key}: unexpected reply", file=sys.stderr)
        except Exception as exc:
            _log(key, exc)
        if attempt == 0:
            SLEEP(5)
    return False


def check_service(key, url, reply_ok, get, hello):
    if not check(key, lambda: reply_ok(get(url.replace("{id}", str(time.time_ns()))))):
        return False
    if key not in DOIP_ENDPOINTS:
        return True
    return check(f"{key} tcp", lambda: hello(*DOIP_ENDPOINTS[key]))


def count_alerts(alerts):
    counts = {"warning": 0, "critical": 0}
    for alert in alerts:
        severity = (alert.get("labels") or {}).get("severity")
        if severity in counts:
            counts[severity] += 1
    return counts


def samples(get, query, now):
    """Values of a query now and every 15 minutes before, as (timestamp, value) pairs.

    Prometheus keeps the samples, so nothing has to be stored between runs.
    """
    end = int(now.timestamp())
    reply = get(PROMETHEUS_URL + "/query_range?" + urllib.parse.urlencode({
        "query": query, "step": GRAPH_STEP,
        "start": end - GRAPH_HOURS * 3600, "end": end}))
    result = reply["data"]["result"]
    if not result:
        raise ValueError("no samples")
    return [(t, float(value)) for t, value in result[0]["values"]]


def iso_time(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(ISO)


def open_connections(get, now):
    """Open HTTPS connections as [time, number] pairs."""
    return [[iso_time(t), int(value)] for t, value in samples(get, CONNECTIONS_QUERY, now)]


def average_connections(get, now):
    """Average number of open HTTPS connections over the last 7 days, rounded."""
    reply = get(PROMETHEUS_URL + "/query?" + urllib.parse.urlencode({
        "query": CONNECTIONS_AVERAGE_QUERY, "time": int(now.timestamp())}))
    value = float(reply["data"]["result"][0]["value"][1])
    if not math.isfinite(value):
        raise ValueError("no samples")
    return round(value)


def request_latency(get, now):
    """Request duration in seconds as [time, p50, p95, p99] lists.

    Times without requests (NaN) are left out.
    """
    series = [dict(samples(get, LATENCY_QUERY.format(quantile=q), now))
              for q in LATENCY_QUANTILES]
    out = []
    for t in sorted(series[0]):
        values = [s.get(t, math.nan) for s in series]
        if all(math.isfinite(v) for v in values):
            out.append([iso_time(t)] + [round(v, 3) for v in values])
    if not out:
        raise ValueError("no samples")
    return out


def prefect_post(path, body):
    auth = base64.b64encode(os.environ["PREFECT_AUTH_STRING"].encode()).decode()
    return get_json(PREFECT_URL + path, body=body, headers={"Authorization": f"Basic {auth}"})


def pods_ready(get, query):
    reply = get(PROMETHEUS_URL + "/query?" + urllib.parse.urlencode({"query": query}))
    return float(reply["data"]["result"][0]["value"][1]) > 0


def prefect_flows(post, now):
    """Numbers of the scheduled flows: total, last run OK, next run planned, overdue, OK.

    Raises TimeoutError when the queries take longer than PREFECT_BUDGET.
    """
    end = CLOCK() + PREFECT_BUDGET

    def query(path, body):
        if CLOCK() > end:
            raise TimeoutError
        return post(path, body)

    counts = {"total": 0, "last_ok": 0, "scheduled": 0, "late": 0, "ok": 0}
    iso = now.strftime(ISO)
    overdue = (now - PREFECT_LATE).strftime(ISO)
    deployments = []
    while True:
        page = query("/deployments/filter", {
            "work_pools": {"name": {"any_": [PREFECT_POOL]}},
            "limit": PREFECT_PAGE, "offset": len(deployments)})
        deployments += page
        if len(page) < PREFECT_PAGE:
            break
    for dep in deployments:
        if dep["paused"] or not any(s["active"] for s in dep["schedules"]):
            continue

        def runs(types, sort, **when):
            flow_runs = {"deployment_id": {"any_": [dep["id"]]},
                         "state": {"type": {"any_": types}}}
            if when:  # not expected_start_time: a retry or rescheduled run keeps the old one
                flow_runs["next_scheduled_start_time"] = when
            return query("/flow_runs/filter", {"flow_runs": flow_runs, "sort": sort, "limit": 1})

        last = runs(PREFECT_FINAL, "START_TIME_DESC")
        last_ok = bool(last) and last[0]["state_type"] == "COMPLETED"
        planned = bool(runs(["SCHEDULED"], "NEXT_SCHEDULED_START_TIME_ASC", after_=iso))
        late = bool(runs(["SCHEDULED"], "NEXT_SCHEDULED_START_TIME_ASC", before_=overdue))
        counts["total"] += 1
        counts["last_ok"] += last_ok
        counts["scheduled"] += planned
        counts["late"] += late
        counts["ok"] += last_ok and planned and not late
    return counts


def attempt(source, func):
    """The result of func, or None (unknown) when it cannot be determined."""
    try:
        return func()
    except Exception as exc:
        _log(source, exc)
        return None


def all_ok(values):
    """False when one is False, otherwise None (unknown) when one is None."""
    return False if False in values else None if None in values else True


def collect_prefect(get, post, now):
    """Items and flow numbers of the workflow server. "ok" is None when unknown."""
    parts = [
        ("server", "Server", check("prefect.server", lambda: get(PREFECT_URL + "/health") is True)),
        ("worker", "Worker", attempt("prometheus worker", lambda: pods_ready(get, WORKER_QUERY))),
        ("database", "Database",
         attempt("prometheus database", lambda: pods_ready(get, DATABASE_QUERY))),
    ]
    flows = attempt("prefect flows", lambda: prefect_flows(post, now))
    flows_ok = None
    if flows is None:
        parts.append(("scheduler", "Scheduler", None))
    elif flows["total"]:
        # A working scheduler keeps a planned run for every scheduled flow.
        parts.append(("scheduler", "Scheduler", flows["scheduled"] == flows["total"]))
        flows_ok = flows["ok"] == flows["total"]
    components = all_ok([ok for _, _, ok in parts])
    if flows is not None and not flows["total"]:
        # Nothing is scheduled: unknown (keeps its history), but no fault of the components.
        parts.append(("scheduler", "Scheduler", None))
    parts.append(("components", "All components", components))
    parts.append(("flows", "All flows", flows_ok))
    return {f"prefect.{key}": {"group": "prefect", "name": name, "ok": ok}
            for key, name, ok in parts}, flows


def fetch_previous(get, attempts=3):
    """The last published status. Raises when it cannot be read or is not valid.

    HTTP 404 is an error too: GitHub can return it although the file exists, and
    starting over would lose the history.
    """
    for attempt in range(1, attempts + 1):
        try:
            previous = get(PREVIOUS_URL)
            if previous["schema"] != 1 or not isinstance(previous["history"], dict):
                raise ValueError("not a status file")
            return previous
        except Exception as exc:
            _log("previous", exc)
            if attempt == attempts:
                raise
            SLEEP(5)


def merge_history(previous, items, today):
    old = previous["history"]
    cutoff = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    day = today.isoformat()
    history = {}
    for key, item in items.items():
        days = {d: list(v) for d, v in (old.get(key) or {}).items() if d > cutoff}
        if item["ok"] is not None:  # None: unknown, not counted
            up, total = days.get(day, [0, 0])
            days[day] = [up + (1 if item["ok"] else 0), total + 1]
        history[key] = days
    return history


def main(output=None, get=get_json, now=None, hello=doip_hello, post=prefect_post):
    output = output or os.environ.get("OUTPUT", "/work/status.json")
    now = now or datetime.now(timezone.utc)

    items = {key: {"group": "public", "name": name,
                   "ok": check_service(key, url, reply_ok, get, hello)}
             for key, name, url, reply_ok in SERVICES}
    prefect, flows = collect_prefect(get, post, now)
    items.update(prefect)

    try:
        alerts = count_alerts(get(ALERTS_URL))
    except Exception as exc:
        _log("alertmanager", exc)
        alerts = None

    try:
        connections = open_connections(get, now)
    except Exception as exc:
        _log("prometheus", exc)
        connections = None

    try:
        connections_avg_7d = average_connections(get, now)
    except Exception as exc:
        _log("prometheus connections average", exc)
        connections_avg_7d = None

    try:
        latency = request_latency(get, now)
    except Exception as exc:
        _log("prometheus latency", exc)
        latency = None

    try:
        previous = fetch_previous(get)
        history = merge_history(previous, items, now.date())
    except Exception as exc:
        # Publishing now would overwrite the stored history; keep the old file instead.
        _log("history", exc)
        print("previous status unusable, nothing written", file=sys.stderr)
        return 1

    with open(output, "w") as f:
        json.dump({
            "schema": 1,
            "generated_at": now.strftime(ISO),
            "alerts": alerts,
            "connections": connections,
            "connections_avg_7d": connections_avg_7d,
            "latency": latency,
            "items": items,
            "flows": flows,
            "history": history,
        }, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
