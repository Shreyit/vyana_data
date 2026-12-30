"""Run every QuestDB query in the Grafana dashboards through Grafana and report errors / row counts.

Usage: uv run --env-file .env python scripts/check_dashboards.py   (Grafana on :3000, QuestDB on :9000)
Exit code 1 if any panel query errors.
"""

import json
import os
import sys
from pathlib import Path

import httpx

DASHBOARDS = Path(__file__).resolve().parents[1] / "infra" / "grafana" / "dashboards"


def panels(ps):
    for p in ps:
        yield p
        yield from panels(p.get("panels", []))


def main() -> int:
    grafana = httpx.Client(base_url="http://localhost:3000", auth=("admin", os.environ.get("VYANA_GRAFANA_PASSWORD", "admin")), timeout=30)
    iids = [r[0] for r in httpx.get("http://localhost:9000/exec",
                                    params={"query": "select distinct iid from vitals"}).json()["dataset"]]
    iid_list = ",".join(f"'{i}'" for i in iids) or "''"
    failed = 0
    for f in sorted(DASHBOARDS.glob("*.json")):
        doc = json.loads(f.read_text())
        if "panels" not in doc:
            print(f"== {f.name}: skipped (not a classic dashboard JSON, e.g. a Grafana v2 export)")
            continue
        print(f"== {f.name}")
        for p in panels(doc["panels"]):
            for t in p.get("targets", []):
                ds = t.get("datasource") or p.get("datasource") or {}
                if ds.get("uid") == "prometheus":
                    q = {"refId": "A", "datasource": ds, "expr": t.get("expr", ""), "instant": True}
                elif t.get("rawSql"):
                    sql = t["rawSql"].replace("${iid}", iid_list).replace("$iid", iid_list)
                    q = {"refId": "A", "datasource": ds, "rawSql": sql, "format": t.get("format", "time_series")}
                else:
                    continue
                q |= {"intervalMs": 10000, "maxDataPoints": 500}
                res = grafana.post("/api/ds/query", json={"queries": [q], "from": "now-15m", "to": "now"}).json()
                res = res.get("results", {}).get("A", {})
                rows = sum(len((fr.get("data", {}).get("values") or [[]])[0]) for fr in res.get("frames", []))
                err = res.get("error", "")
                failed += bool(err)
                print(f"  {'ERR' if err else 'ok '} {p.get('title', '')[:45]:45} rows={rows} {err[:160]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
