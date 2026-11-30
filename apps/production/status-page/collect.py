"""Hourly status collector for the MaRDI portal status page (stdlib only)."""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

USER_AGENT = "mardi-status-page"
ISO = "%Y-%m-%dT%H:%M:%SZ"
HISTORY_DAYS = 30
SLEEP = time.sleep

ALERTS_URL = ("http://kube-prometheus-kube-prome-alertmanager.kube-prometheus.svc:9093"
              "/api/v2/alerts?active=true&silenced=false&inhibited=false")
PREVIOUS_URL = ("https://raw.githubusercontent.com/MaRDI4NFDI/portal-status"
                "/data/status.json")


def wikibase_ok(reply):
    """The API reports errors with HTTP 200, so look for the actual data."""
    return isinstance(reply["query"]["statistics"]["pages"], int)


def wdqs_ok(reply):
    return reply["boolean"] is True


# (key, name, url, reply check)
SERVICES = [
    # The API, not a wiki page: Varnish can serve pages while MediaWiki is down.
    ("web.wikibase", "Wikibase",
     "https://portal.mardi4nfdi.de/w/api.php?action=query&meta=siteinfo"
     "&siprop=statistics&format=json",
     wikibase_ok),
    # The SPARQL endpoint, not the UI: the UI loads while the backend is down.
    ("web.wdqs", "WDQS",
     "https://query.portal.mardi4nfdi.de/sparql?"
     + urllib.parse.urlencode({"query": "ASK { ?s ?p ?o }"}),
     wdqs_ok),
]


def _log(source, exc):
    print(f"{source}: {type(exc).__name__}", file=sys.stderr)


def get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/sparql-results+json, application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def check_service(key, url, reply_ok, get):
    for attempt in range(2):
        try:
            if reply_ok(get(url)):
                return True
            print(f"{key}: unexpected reply", file=sys.stderr)
        except Exception as exc:
            _log(key, exc)
        if attempt == 0:
            SLEEP(5)
    return False


def count_alerts(alerts):
    counts = {"warning": 0, "critical": 0}
    for alert in alerts:
        severity = (alert.get("labels") or {}).get("severity")
        if severity in counts:
            counts[severity] += 1
    return counts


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


def main(output=None, get=get_json, now=None):
    output = output or os.environ.get("OUTPUT", "/work/status.json")
    now = now or datetime.now(timezone.utc)

    items = {key: {"group": "public", "name": name,
                   "ok": check_service(key, url, reply_ok, get)}
             for key, name, url, reply_ok in SERVICES}

    try:
        alerts = count_alerts(get(ALERTS_URL))
    except Exception as exc:
        _log("alertmanager", exc)
        alerts = None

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
            "items": items,
            "history": history,
        }, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
