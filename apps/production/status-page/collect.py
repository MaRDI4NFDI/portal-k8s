"""Status collector for the MaRDI portal status page (stdlib only)."""
import json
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

ALERTS_URL = ("http://kube-prometheus-kube-prome-alertmanager.kube-prometheus.svc:9093"
              "/api/v2/alerts?active=true&silenced=false&inhibited=false")
PROMETHEUS_URL = ("http://kube-prometheus-kube-prome-prometheus.kube-prometheus.svc:9090"
                  "/api/v1/query_range?")
CONNECTIONS_QUERY = ('sum(traefik_open_connections'
                     '{namespace="production",entrypoint="websecure"})')
CONNECTIONS_HOURS = 48
CONNECTIONS_STEP = 15 * 60  # seconds; the interval of the CronJob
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


def get_json(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/sparql-results+json, application/json"})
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


def open_connections(get, now):
    """Open HTTPS connections now and every 15 minutes before, as [time, number] pairs.

    Prometheus keeps the samples, so nothing has to be stored between runs.
    """
    end = int(now.timestamp())
    reply = get(PROMETHEUS_URL + urllib.parse.urlencode({
        "query": CONNECTIONS_QUERY, "step": CONNECTIONS_STEP,
        "start": end - CONNECTIONS_HOURS * 3600, "end": end}))
    result = reply["data"]["result"]
    if not result:
        raise ValueError("no samples")
    return [[datetime.fromtimestamp(t, timezone.utc).strftime(ISO), int(float(value))]
            for t, value in result[0]["values"]]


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
        up, total = days.get(day, [0, 0])
        days[day] = [up + (1 if item["ok"] else 0), total + 1]
        history[key] = days
    return history


def main(output=None, get=get_json, now=None, hello=doip_hello):
    output = output or os.environ.get("OUTPUT", "/work/status.json")
    now = now or datetime.now(timezone.utc)

    items = {key: {"group": "public", "name": name,
                   "ok": check_service(key, url, reply_ok, get, hello)}
             for key, name, url, reply_ok in SERVICES}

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
            "items": items,
            "history": history,
        }, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
