#!/usr/bin/env python3
"""Linux CPU and PostgreSQL probe. See README for setup."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time


def ping_pong_us(n=4000):
    r, w = os.pipe()
    rr, ww = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(w)
        os.close(rr)
        for _ in range(n):
            if not os.read(r, 1):
                os._exit(1)
            os.write(ww, b"x")
        os._exit(0)
    start = time.perf_counter()
    os.close(r)
    os.close(ww)
    try:
        for _ in range(n):
            os.write(w, b"x")
            if not os.read(rr, 1):
                raise RuntimeError("pipe closed")
        return (time.perf_counter() - start) * 1e6 / n
    finally:
        os.close(w)
        os.close(rr)
        os.waitpid(pid, 0)


def shares(state):
    with open("/proc/stat") as f:
        now = list(map(int, f.readline().split()[1:9]))
    busy = steal = "-"
    try:
        old = json.loads(state.read_text())
        d = [a - b for a, b in zip(now, old)]
        total = sum(d)
        if len(d) == 8 and min(d) >= 0 and total:
            busy = "%.0f" % (100 * (total - d[3] - d[4]) / total)
            steal = "%.1f" % (100 * d[7] / total)
    except (OSError, ValueError, TypeError):
        pass
    state.write_text(json.dumps(now))
    return busy, steal


INIT = """
BEGIN;
CREATE SCHEMA cpu_probe;
CREATE TABLE cpu_probe.bench AS
SELECT i, i % 1000 AS v FROM generate_series(1,300000) AS i;
COMMIT;
ANALYZE cpu_probe.bench;
"""
QUERY = """EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)
SELECT i, v FROM cpu_probe.bench WHERE v < 100;
"""


def psql(sql):
    return subprocess.run(
        ["psql", "-X", "-qAt", "-w", "-v", "ON_ERROR_STOP=1"],
        input="SET lock_timeout='2s'; SET statement_timeout='15s';\n" + sql,
        env=dict(os.environ, PGCONNECT_TIMEOUT="5", PGAPPNAME="cpu_probe"),
        check=True, text=True, stdout=subprocess.PIPE, timeout=45
    ).stdout


def measure():
    result = psql("BEGIN READ ONLY; SET LOCAL jit=off; "
                  "SET LOCAL max_parallel_workers_per_gather=0;\n"
                  + QUERY + "SELECT 'MEASURE';\n" + QUERY + "COMMIT;")
    report = json.loads(result.split("MEASURE\n", 1)[1])[0]
    p = report["Plan"]
    hits, reads = p["Shared Hit Blocks"], p["Shared Read Blocks"]
    rows = p["Actual Rows"]
    if (p["Node Type"] != "Seq Scan" or rows != 30000 or
            p.get("Rows Removed by Filter", 0) != 270000 or not hits + reads):
        raise ValueError("unexpected plan or table contents")
    return (f"sql_ms={report['Execution Time']:.3f} sql_rows={rows} "
            f"sql_hit={hits} sql_read={reads} sql_ram={int(reads == 0)}")


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("log", nargs="?", default="cpu_probe.log")
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--init", action="store_true", help="create the benchmark table once")
mode.add_argument("--cpu-only", action="store_true", help="skip PostgreSQL")
args = parser.parse_args()
if args.init:
    try:
        psql(INIT)
    except (OSError, subprocess.SubprocessError) as e:
        sys.exit(str(e))
    sys.exit(0)

with open(args.log, "a") as log:
    try:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("probe already running for this log")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pings = [ping_pong_us() for _ in range(6)]
    # Keep at module level for comparison with the original Python probe.
    start = time.perf_counter()
    x = 0
    for i in range(2_000_000):
        x += i * i % 7
    loop = (time.perf_counter() - start) * 1000
    busy, steal = shares(Path(args.log + ".stat"))
    load = Path("/proc/loadavg").read_text().split()[0]
    sql = "sql=skipped"
    status = 0
    if not args.cpu_only:
        try:
            sql = measure()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as e:
            print(e, file=sys.stderr)
            sql, status = "sql=error", 1
    line = (f"{stamp} pipe_us_med={statistics.median(pings):.0f} "
            f"pipe_us_max={max(pings):.0f} loop_ms={loop:.0f} load={load} "
            f"busy={busy}% steal={steal}% nice={os.nice(0)} {sql}")
    print(line, file=log)
    print(line)
sys.exit(status)
