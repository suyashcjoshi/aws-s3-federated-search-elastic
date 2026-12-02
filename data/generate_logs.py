#!/usr/bin/env python3
"""Generate synthetic web access logs for the ES|QL Data Federation demo.

Writes three things under --out (default: data):

  archive/year=YYYY/month=MM/part-0000.parquet
      The "S3 files": 12 months of logs that are never ingested.
      Upload this folder to S3 and register it as the dataset web_logs_archive.

  live/web_logs.bulk.ndjson
      The "live index": the last 7 days, in Elasticsearch _bulk format.
      Load it into the index web_logs.

  live/known_bad_ips.bulk.ndjson
      A small lookup list for the optional LOOKUP JOIN query.

Both sides share one schema, so a single FROM can read them together:

  @timestamp        date
  client_ip         keyword
  method            keyword
  url_path          keyword
  status            long
  bytes             long
  response_time_ms  long

The planted story: one IP (203.0.113.42) sends a burst of failed logins in the
last hour of the live data, so it looks new there. The archive shows it has
been quietly probing /login for about 8 months.

All IP addresses come from ranges reserved for documentation and testing.
"""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

ATTACKER_IP = "203.0.113.42"
ATTACK_MONTHS = 8  # calendar months before the current month in which the IP first appears
ATTACK_MONTHLY_HITS = [15, 22, 30, 41, 55, 70, 90, 120, 100]  # oldest month first
ATTACK_LIVE_HITS = 600  # burst in the last hour of the live data

PATHS = ["/", "/products", "/products/detail", "/cart", "/checkout", "/login", "/api/search", "/static/app.js"]
PATH_WEIGHTS = [0.22, 0.18, 0.20, 0.07, 0.04, 0.06, 0.13, 0.10]
PATH_METHOD = {"/cart": "POST", "/checkout": "POST", "/login": "POST"}

SCHEMA = pa.schema(
    [
        ("@timestamp", pa.timestamp("ms", tz="UTC")),
        ("client_ip", pa.string()),
        ("method", pa.string()),
        ("url_path", pa.string()),
        ("status", pa.int64()),
        ("bytes", pa.int64()),
        ("response_time_ms", pa.int64()),
    ]
)

KNOWN_BAD_IPS = [
    (ATTACKER_IP, "credential-stuffing"),
    ("203.0.113.77", "scanner"),
    ("203.0.113.130", "scanner"),
    ("192.0.2.15", "botnet"),
    ("192.0.2.201", "spam-source"),
]


def to_ms(dt):
    return int(dt.timestamp() * 1000)


def month_start(dt):
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def add_months(dt, n):
    index = dt.year * 12 + (dt.month - 1) + n
    return dt.replace(year=index // 12, month=index % 12 + 1)


def normal_traffic(rng, n, start_ms, end_ms, ip_pool):
    """Ordinary visitors: a mix of pages, mostly successful responses."""
    ts = rng.integers(start_ms, end_ms, size=n)
    ips = ip_pool[rng.integers(0, len(ip_pool), size=n)]
    paths = np.array(PATHS, dtype=object)[rng.choice(len(PATHS), size=n, p=PATH_WEIGHTS)]
    methods = np.array([PATH_METHOD.get(p, "GET") for p in paths], dtype=object)

    status = rng.choice([200, 304, 404, 500], size=n, p=[0.90, 0.05, 0.04, 0.01])
    is_login = paths == "/login"
    status[is_login] = rng.choice([200, 401], size=int(is_login.sum()), p=[0.93, 0.07])

    size = rng.integers(300, 60_000, size=n)
    size[status == 304] = 0
    latency = rng.gamma(shape=2.0, scale=45.0, size=n).astype(np.int64) + 5
    return ts, ips, methods, paths, status, size, latency


def attacker_traffic(rng, n, start_ms, end_ms):
    """The planted IP: failed logins only."""
    ts = rng.integers(start_ms, end_ms, size=n)
    return (
        ts,
        np.full(n, ATTACKER_IP, dtype=object),
        np.full(n, "POST", dtype=object),
        np.full(n, "/login", dtype=object),
        np.full(n, 401, dtype=np.int64),
        rng.integers(280, 340, size=n),
        rng.integers(20, 90, size=n),
    )


def combine(*parts):
    cols = [np.concatenate([p[i] for p in parts]) for i in range(7)]
    order = np.argsort(cols[0], kind="stable")
    return [c[order] for c in cols]


def to_table(cols):
    ts, ips, methods, paths, status, size, latency = cols
    return pa.table(
        [
            pa.array(ts, type=pa.timestamp("ms", tz="UTC")),
            pa.array(ips, type=pa.string()),
            pa.array(methods, type=pa.string()),
            pa.array(paths, type=pa.string()),
            pa.array(status, type=pa.int64()),
            pa.array(size, type=pa.int64()),
            pa.array(latency, type=pa.int64()),
        ],
        schema=SCHEMA,
    )


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data", help="output folder (default: data)")
    ap.add_argument("--now", help="end of the live data, ISO 8601 UTC, e.g. 2026-11-27T15:00:00 (default: current time)")
    ap.add_argument("--live-days", type=int, default=7, help="days of data in the live index (default: 7)")
    ap.add_argument("--archive-months", type=int, default=12, help="months of data in the S3 archive (default: 12)")
    ap.add_argument("--rows-per-month", type=int, default=100_000, help="archive rows per full month (default: 100000)")
    ap.add_argument("--live-rows", type=int, default=20_000, help="rows in the live index (default: 20000)")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    live_start = now - timedelta(days=args.live_days)
    rng = np.random.default_rng(args.seed)

    # Visitors come from 198.18.0.0/15, a range reserved for testing.
    ip_pool = np.array(
        [f"198.{18 + rng.integers(0, 2)}.{rng.integers(0, 256)}.{rng.integers(1, 255)}" for _ in range(5000)],
        dtype=object,
    )

    out = Path(args.out)
    archive_dir, live_dir = out / "archive", out / "live"
    live_dir.mkdir(parents=True, exist_ok=True)

    # ---- Archive: Parquet files in year=/month= folders -------------------
    last_month = month_start(live_start)
    first_attack_month = add_months(month_start(now), -ATTACK_MONTHS)
    archive_rows = 0
    attacker_archive_rows = 0
    print(f"Archive (S3 files) -> {archive_dir}")
    for i in range(args.archive_months - 1, -1, -1):
        m_start = add_months(last_month, -i)
        m_end = min(add_months(m_start, 1), live_start)
        full = (add_months(m_start, 1) - m_start).total_seconds()
        fraction = (m_end - m_start).total_seconds() / full
        if fraction <= 0:
            continue
        n = max(1, int(args.rows_per_month * fraction))
        parts = [normal_traffic(rng, n, to_ms(m_start), to_ms(m_end), ip_pool)]

        months_in = (m_start.year - first_attack_month.year) * 12 + (m_start.month - first_attack_month.month)
        hits = 0
        if 0 <= months_in < len(ATTACK_MONTHLY_HITS):
            hits = max(1, int(ATTACK_MONTHLY_HITS[months_in] * fraction))
            parts.append(attacker_traffic(rng, hits, to_ms(m_start), to_ms(m_end)))

        table = to_table(combine(*parts))
        folder = archive_dir / f"year={m_start.year}" / f"month={m_start.month:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, folder / "part-0000.parquet", compression="snappy", row_group_size=25_000)
        archive_rows += table.num_rows
        attacker_archive_rows += hits
        print(f"  year={m_start.year}/month={m_start.month:02d}  rows={table.num_rows:>7}  attacker_hits={hits}")

    # ---- Live index: last N days as _bulk NDJSON --------------------------
    burst_start = now - timedelta(hours=1)
    cols = combine(
        normal_traffic(rng, args.live_rows, to_ms(live_start), to_ms(now), ip_pool),
        attacker_traffic(rng, ATTACK_LIVE_HITS, to_ms(burst_start), to_ms(now)),
    )
    live_file = live_dir / "web_logs.bulk.ndjson"
    with live_file.open("w") as f:
        for ts, ip, method, path, status, size, latency in zip(*cols):
            f.write('{"index":{}}\n')
            f.write(
                json.dumps(
                    {
                        "@timestamp": iso(int(ts)),
                        "client_ip": ip,
                        "method": method,
                        "url_path": path,
                        "status": int(status),
                        "bytes": int(size),
                        "response_time_ms": int(latency),
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )

    bad_file = live_dir / "known_bad_ips.bulk.ndjson"
    with bad_file.open("w") as f:
        for ip, label in KNOWN_BAD_IPS:
            f.write('{"index":{}}\n')
            f.write(json.dumps({"client_ip": ip, "threat_label": label}, separators=(",", ":")) + "\n")

    print(f"\nLive index data -> {live_file}")
    print(f"  rows={len(cols[0])}  window={live_start.isoformat()} .. {now.isoformat()}")
    print(f"  attacker_hits={ATTACK_LIVE_HITS}, all after {burst_start.isoformat()}")
    print(f"Lookup list -> {bad_file}  rows={len(KNOWN_BAD_IPS)}")
    print(f"\nTotals: archive_rows={archive_rows}  attacker_in_archive={attacker_archive_rows}")
    print(f"Planted IP: {ATTACKER_IP}, first seen {first_attack_month.strftime('%B %Y')}")


if __name__ == "__main__":
    main()
