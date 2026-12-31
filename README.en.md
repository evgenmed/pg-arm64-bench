# PostgreSQL on ARM64 under CPU contention

**English** · [Русский](README.md)

Can the time it takes two processes to exchange a byte predict how much a PostgreSQL query will slow down?

**Pipe latency alone was a poor predictor.** In experiment A, a round trip took almost eight times as long under load, while the query took only 4.55% longer. In experiment B, the query took 4.47 times as long even though the guest reported 0.0% steal time in every available sample.

[Hetzner CAX11 → CAX21 migration guide (Russian)](MIGRATION.md) · [Script](migrate.py) · Experimental. Moving the Primary IPv4 requires both VMs to be off.

## Results at `nice 19`

Both experiments ran on GitHub Actions. The Python probe ran at `nice 19` and PostgreSQL at `nice 0`. Each value is the median of five runs with no added load or with the highest load tested.

| Experiment and metric | Baseline | Peak load | Change |
|---|---:|---:|---:|
| A · Ping-pong | 15 µs | 118 µs | 7.87× |
| A · Python loop | 249 ms | 844 ms | 3.39× |
| **A · PostgreSQL** | **176.0 ms** | **184.0 ms** | **+4.55%** |
| B · Ping-pong | 1 129 µs | 6 587 µs | 5.83× |
| B · Python loop | 60 ms | 308 ms | 5.13× |
| **B · PostgreSQL** | **44.3 ms** | **198.1 ms** | **4.47×** |

In A, switching the probe to `nice 0` changed the picture again. Pipe latency rose from 14 to 1,990 µs (142×), while SQL time rose from 175.6 to 183.6 ms (+4.6%). The increase in SQL time at `nice 19` was 8 ms in A and 153.8 ms in B.

> Compare each experiment with its own baseline. B uses QEMU TCG software emulation. The workloads, worker counts and priorities also differ. These absolute timings do not predict performance on KVM, physical Ampere hardware or any particular VPS.

## How the load changed the results

Both experiments used two of the runner's four vCPUs for the test. Background workers ran a tight Python loop (`while True: pass`). The query scanned the entire table and returned 10% of its rows. After warm-up, a control plan confirmed that all table pages were in PostgreSQL shared buffers.

Read each row from left to right as load increases. Each metric has its own linear scale starting at zero. Bar length shows the median of five runs. Color identifies the Python probe's priority.

### A · Inside the runner VM

The Linux scheduler could see PostgreSQL and all competing workers. With the probe at `nice 19`, adding one worker reduced pipe latency from 15 to 8 µs. Adding a second raised it to 118 µs.

![A at both priorities. At nice 19 the loop took 249, 254 and 844 ms while SQL took 176, 175.3 and 184 ms.](charts/a.en.svg)

### B · Outside the guest OS

The host ran 0, 1 or 3 workers per QEMU vCPU thread (0, 2 or 6 total). Both the table and the result set were 100 times smaller than in A.

![B at both priorities. At nice 19 the pipe took 1129, 5691 and 6587 µs, the loop 60, 134 and 308 ms, and SQL 44.3, 93.6 and 198.1 ms.](charts/b.en.svg)

## Monitor your own VM

[CPU probe](cpu_probe.py) appends one log entry per invocation. It runs independently of experiments A and B. To reproduce the experiments, skip to [Run the benchmarks](#run-the-benchmarks).

### First run

Use a regular account on the database server. You need Linux, Python 3.8 or later, the PostgreSQL client tools and access to PostgreSQL (tested with 16.2). The script uses only the Python standard library. This example assumes local authentication, matching Linux and PostgreSQL usernames and permission to create databases.

**Use a dedicated test database. Keep initialization out of the production application database.**

```bash
git clone https://github.com/evgenmed/pg-arm64-bench.git
cd pg-arm64-bench
export PGDATABASE=probe_test
createdb probe_test
python3 cpu_probe.py --init
nice -n 19 python3 cpu_probe.py probe.log
```

Without `CREATEDB`, ask an administrator for an empty database where you can create a schema. Skip `createdb` and set `PGDATABASE` to that database. For other connections set `PGHOST`, `PGPORT` and `PGUSER`. If needed, use `~/.pgpass` with permissions set to 600. The client never prompts for a password.

Only `--init` creates the `cpu_probe` schema and its 300,000-row `bench` table (about 11 MiB). Repeating initialization fails without overwriting the table. Routine runs require CONNECT on the database, USAGE on the schema and SELECT on the table.

### Run every ten minutes

If you cloned the repository into your home directory, add these lines with `crontab -e`. Include any extra connection variables from the manual run and make sure cron can find `psql` on its PATH.

```cron
PGDATABASE=probe_test
*/10 * * * * cd "$HOME/pg-arm64-bench" && nice -n 19 python3 cpu_probe.py probe.log >>/dev/null 2>>probe.err
```

`probe.log` records the UTC start time. `probe.log.stat` stores the previous CPU counters. A log lock prevents overlapping runs that use the same file. On SQL failure the probe logs CPU metrics and `sql=error`, then exits with status 1. To skip PostgreSQL, run `nice -n 19 python3 cpu_probe.py --cpu-only probe.log`.

### Interpret the log

Example from x86-64 with PostgreSQL 16.2 (last fields only).

```text
nice=19 sql_ms=15.912 sql_rows=30000 sql_hit=1344 sql_read=0 sql_ram=1
```

The probe runs `SELECT i, v FROM cpu_probe.bench WHERE v < 100` twice in one read-only transaction using `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`. The first pass warms the cache. It consumes resources and can evict other pages. The second measures a sequential scan with JIT and parallelism disabled.

- **sql_ms** measures server execution time on the second pass. PostgreSQL produces 30,000 rows but sends only the plan. Connection setup, planning and result transfer to the application are excluded.
- **sql_ram=1** means all page accesses hit shared buffers (`sql_hit`) and `sql_read=0`. Analyze samples with `sql_ram=0` separately because reads may involve the OS cache or storage.
- **pipe_us_med** and **pipe_us_max** give the median and maximum of six batch averages in microseconds, each covering 4,000 round trips. **loop_ms** measures two million Python iterations. **nice** applies to the probe. PostgreSQL retains its own priority.
- **load** is the one-minute load average. **busy** and **steal** are percentages since the previous run. The original busy formula includes steal. Both fields are absent from the first sample.

When comparing VMs, match Python and PostgreSQL versions, priority and sampling interval. Compare daily medians and 95th percentiles. Align spikes with slow queries and site response times in UTC. If `loop_ms` and `sql_ms` rise together with `sql_ram=1`, check CPU contention, quotas and steal time. A pipe spike alone cannot diagnose a slow website.

## Code and logs

Measurements from December 31, 2026. The [workflow directory](.github/workflows/) contains all three workflows. The links below point to the revisions used for each run.

| Test | Source | Log |
|---|---|---|
| Linux contention on ARM64 | [pg-arm64.yml](https://github.com/evgenmed/pg-arm64-bench/blob/ad1b6af095060f81e6bde46c116b2e5861d090c4/.github/workflows/pg-arm64.yml) | [Run 52916550668](https://github.com/evgenmed/pg-arm64-bench/actions/runs/52916550668) |
| Nested virtualization check | [arm-kvm-check.yml](https://github.com/evgenmed/pg-arm64-bench/blob/d26be81666b79b349d4614f3d7f99ccc0979a108/.github/workflows/arm-kvm-check.yml) | [Run 52918502203](https://github.com/evgenmed/pg-arm64-bench/actions/runs/52918502203) |
| QEMU vCPU thread contention | [arm-guest.yml](https://github.com/evgenmed/pg-arm64-bench/blob/aab82319511d7d54c35b9369b8164fd1300aa662/.github/workflows/arm-guest.yml) | [Run 52920655805](https://github.com/evgenmed/pg-arm64-bench/actions/runs/52920655805) |

## Run the benchmarks

1. Open [Actions](https://github.com/evgenmed/pg-arm64-bench/actions) in a repository where you can run workflows or in your own fork.
2. Select **PostgreSQL ARM64 benchmark** for A or **ARM64 guest - external vCPU contention (QEMU TCG, no KVM)** for B. Choose **Run workflow** on `main`. The KVM check runs separately.
3. Check the architecture, CPU model, PostgreSQL version and job status in the log. Each benchmark should produce 30 measurement rows, 10 `placement` rows and a `COMPLETE` marker.
4. Compare conditions within one run. Repeat the entire workflow several times and record the run IDs. Runner CPU models can vary.

The YAML files contain the experiment code. Each job creates a temporary database with synthetic data. No external PostgreSQL connection, SSH access or repository secrets are required. Pushing a change to the corresponding workflow also triggers it. README edits do not.

## Test environment

| Parameter | A · Runner VM | B · Linux guest |
|---|---|---|
| Runner | Ubuntu 24.04 ARM64, Neoverse-N2 | Ubuntu 24.04 ARM64, Neoverse-N2 |
| Execution | Native ARM64 on runner CPUs 0 and 1 | QEMU 8.2.2 TCG, Cortex-A72, 2 vCPUs, 4 GB |
| PostgreSQL | 16.16 | 16.16 |
| shared_buffers | 768 MB | 768 MB |
| Table rows / result rows | 3,000,000 / 300,000 | 30,000 / 3,000 |
| Table pages in shared buffers | 13,312 | 192 |
| Pipe round trips | 6 × 4,000 | 6 × 100 |
| Python loop iterations | 2,000,000 | 20,000 |
| Workers | 0, 1 or 2 total at nice 15 | 0, 1 or 3 per vCPU thread at nice 0 |

The core model comes from `lscpu`. It does not uniquely identify a commercial processor. A [separate run](https://github.com/evgenmed/pg-arm64-bench/actions/runs/52918442248) reported Neoverse-V3.

### Why QEMU TCG?

The ARM64 runners tested with Ubuntu 22.04, 24.04 and 26.04 lacked `/dev/kvm`. The kernel reported `HYP mode not available`. A successful diagnostic job means the check ran. Only `KVM_CREATE_VM succeeded` confirms KVM availability. None of the three checks produced that message.

In the [first full-size attempt](https://github.com/evgenmed/pg-arm64-bench/actions/runs/52918953517), even the baseline query took 54.3 seconds under emulation. The job timed out. The completed B run used a smaller table, fewer exchanges and a shorter loop. The results exclude the incomplete run.

## Methodology

### Query and warm-up

This example shows A. For B, the upper bound of `generate_series` is 30,000.

```sql
SET max_parallel_workers_per_gather = 0;
SET jit = off;

CREATE UNLOGGED TABLE bench AS
SELECT i, i % 1000 AS v
FROM generate_series(1, 3000000) AS i;

SELECT i, v FROM bench WHERE v < 100;

EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)
SELECT i, v FROM bench WHERE v < 100;
```

The query scans an unindexed table and returns 10% of its rows. After warm-up, the control plan showed a sequential scan and a 100% shared buffer hit rate for table pages in both experiments. We checked the plan once before each series.

The benchmark times `cursor.execute()` with `time.perf_counter()` on a single psycopg2 connection. This includes delivery to the local client and excludes any subsequent Python `fetchall()`. A uses local TCP and B uses a Unix socket. The control EXPLAIN is timed separately and excluded from the medians.

### Metrics and ordering

- **Pipe latency** measures a one-byte round trip between two Python processes over two pipes. Divide each batch duration by its round-trip count, then take the median and maximum of six averages. This includes system calls and scheduling. The maximum describes a batch average, not the slowest individual exchange.
- **Loop time** covers the top-level Python expression `x += i * i % 7`, including interpreter work and CPU wait.
- **DB CPU and queue time** come from changes in the first two fields of `/proc/<pid>/schedstat` for the PostgreSQL backend inside the OS under test, sampled around the query and converted from nanoseconds to milliseconds.
- **Nice** applies to the Python probe and its child. PostgreSQL stays at nice 0.
- **Placement** is a separate test without added load. The parent stays on CPU 0 and the child alternates between CPU 0 and CPU 1. The order varies across repetitions.

Each of five rounds covers all six load and priority combinations in shuffled order. Python runs first in rounds 0, 2 and 4. SQL runs first in rounds 1 and 3. Measurements are paired and sequential. Medians include all five observations per condition. Each slowdown factor divides the loaded median by the unloaded median at the same probe priority.

## A · Contention inside Linux

PostgreSQL and the pipe test use CPUs 0 and 1 of the runner's four vCPUs. The first worker runs on CPU 0 and the second on CPU 1. Both run at nice 15 under the same scheduler as PostgreSQL.

| Total workers | Nice | Pipe (µs) | Loop (ms) | SQL (ms) | DB CPU (ms) | DB queue (ms) |
|---:|---:|---:|---:|---:|---:|---:|
| 0 | 0 | 14 | 256 | 175.6 | 175.2 | 0.0 |
| 0 | 19 | 15 | 249 | 176.0 | 175.7 | 0.0 |
| 1 | 0 | 8 | 255 | 175.6 | 175.3 | 0.2 |
| 1 | 19 | 8 | 254 | 175.3 | 175.0 | 0.1 |
| 2 | 0 | 1990 | 265 | 183.6 | 175.1 | 8.1 |
| 2 | 19 | 118 | 844 | 184.0 | 175.6 | 8.5 |

With two workers, the difference between 1,990 and 118 µs in pipe latency barely affected query time. With one worker the exchange actually sped up. Process placement could explain this, but we did not trace migrations during the main experiment.

## B · Contention outside the guest OS

The runner hosts a separate ARM64 Linux kernel. QMP `query-cpus-fast` identifies the two vCPU threads. Each is pinned to its own runner CPU alongside its competing workers. The other QEMU threads initially use the remaining CPUs. No extra workers run inside the guest.

| Workers per vCPU | Nice | Pipe (µs) | Loop (ms) | SQL (ms) | DB CPU (ms) | DB queue (ms) | vCPU wait |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 0 | 1133 | 56 | 45.1 | 43.9 | 0.0 | 0.04% |
| 0 | 19 | 1129 | 60 | 44.3 | 43.0 | 0.0 | 0.04% |
| 1 | 0 | 5802 | 120 | 102.2 | 97.1 | 0.9 | 71.80% |
| 1 | 19 | 5691 | 134 | 93.6 | 88.9 | 0.2 | 70.98% |
| 3 | 0 | 6717 | 269 | 203.0 | 191.9 | 1.0 | 78.51% |
| 3 | 19 | 6587 | 308 | 198.1 | 187.4 | 0.6 | 78.21% |

**vCPU wait** uses host-side changes in both QEMU threads' `schedstat` counters between LOAD and RESULT. For each repetition the percentage is `100 × Σqueue / (Σrun + Σqueue)`. The table reports the median of five percentages. The interval includes load stabilization, Python and SQL. The denominator excludes sleep. This percentage describes the whole interval and cannot be attributed to a single query.

The guest derives steal time from the aggregate `/proc/stat` line between consecutive Python probes. The first sample has no baseline. All 29 subsequent readings rounded to 0.0%. These intervals can overlap the previous condition and do not align with SQL timing. Under TCG, guest CPU accounting cannot directly measure physical CPU time on the runner.

## Process placement

Median microseconds per round trip across five observations for each placement.

| Environment | Both on CPU 0 | CPUs 0 and 1 | Separate / same |
|---|---:|---:|---:|
| A · ARM64 | 8.072 | 14.468 | 1.79× |
| B · QEMU TCG | 1423.089 | 1339.890 | 0.94× |

Even the direction of the effect differs. TCG results cannot estimate hardware core wake-up latency.

## Limitations

With external contention on the emulator threads, SQL time reached 4.50× baseline at nice 0. The short guest-side queue concealed the scale of host-side waiting. This illustrates one possible mechanism for slowdowns.

These experiments cannot identify the cause of delays on another server. We had no access to GitHub's physical hypervisor, hardware-assisted nested virtualization or other tenants' data. The two setups differ in multiple ways. A KVM follow-up would require access to the host's vCPU threads and simultaneous measurements inside the guest and on the host.

## Raw measurements

The CSV blocks use decimal points and come from successful run logs. In A, `k` counts all workers and the round number follows the order of six-row blocks. In B, `k` counts workers **per vCPU**. Each RESULT row includes the following pair of HOST counter records. The pipe test measures a full exchange rather than a single context switch.

<details>
<summary>ARM64 Linux runner · 30 paired measurements and 10 placement tests</summary>

```csv
round,k,nice,pipe_med_us,pipe_max_us,loop_ms,sql_ms,backend_cpu_ms,backend_queue_ms
0,0,0,15,15,256,174.7,174.5,0
0,2,19,114,1210,900,185.5,175.7,8.8
0,0,19,15,15,249,176.7,176.4,0
0,1,0,8,8,262,181.9,181.1,0.4
0,1,19,8,9,249,175.3,175,0.1
0,2,0,1988,1993,265,179.5,174.1,5.2
1,2,19,386,772,841,181.2,175.7,5.3
1,1,19,8,9,249,174.4,174.1,0
1,0,0,15,15,249,175.6,175.2,0.2
1,1,0,8,8,260,175.6,175.3,0
1,2,0,1990,1994,265,184.2,175.1,8.9
1,0,19,15,15,249,175.4,175.1,0
2,0,0,14,15,267,175.7,175.4,0
2,1,0,8,8,249,174.9,174.4,0.2
2,2,19,118,1165,844,184,175.1,8.7
2,2,0,1990,1992,262,179.4,175,4.2
2,1,19,8,9,254,175.2,174.8,0.2
2,0,19,15,15,256,176,175.7,0
3,2,0,1977,1981,254,184,175.1,8.6
3,0,0,14,14,249,175.4,175,0.1
3,1,0,8,8,255,176.1,175.7,0.1
3,0,19,14,15,255,175,174.7,0
3,1,19,8,9,256,176,175.7,0
3,2,19,116,541,857,184.2,175.4,8.5
4,1,19,8,9,256,175.5,175,0.3
4,0,0,14,15,269,175.6,175.3,0
4,1,0,8,8,249,175.4,174.9,0.2
4,2,0,1991,1994,277,183.6,175.2,8.1
4,2,19,256,1240,843,182.1,175.6,6.2
4,0,19,15,15,249,176.4,176.2,0
```

```csv
parent_cpu,child_cpu,pipe_med_us
0,0,8.256
0,1,14.541
0,1,14.471
0,0,8.146
0,0,8.033
0,1,14.4
0,1,14.455
0,0,8.072
0,0,8.023
0,1,14.468
```

</details>

<details>
<summary>QEMU TCG Linux guest · 30 paired measurements and 10 placement tests</summary>

```csv
round,k,nice,pipe_med_us,pipe_max_us,loop_ms,sql_ms,backend_cpu_ms,backend_queue_ms,vcpu0_run_ms,vcpu0_queue_ms,vcpu1_run_ms,vcpu1_queue_ms
0,0,0,1070,1094,57,44.4,42.2,0,837.7,0.4,1404.4,0.2
0,3,19,6484,6704,286,199.9,187.4,5.1,1110.9,4293.5,1589,5652.4
0,0,19,1105,1120,71,44,42.8,0,628.4,0.1,1604.2,0.2
0,1,0,5434,6420,120,112.7,100,7.1,793,3007,1773,3526.2
0,1,19,5828,6235,133,87,83.9,0.2,828.2,2926.9,1798.8,3572.3
0,3,0,6717,7359,214,206.4,191.9,1.4,1730.4,5818,1071.7,4431.9
1,1,0,5927,6646,134,102.2,97.1,0.7,804.1,3140.8,1881.7,3715.9
1,3,0,7047,7205,310,182.5,178.9,1.1,1096.6,4495.3,1790.1,6295.3
1,3,19,6658,7127,308,164.9,162.8,0,1583.1,5533,1261.3,4663
1,1,19,5691,5789,156,95,88.9,1.8,813,2861.7,1831.3,3474.2
1,0,0,1124,1155,55,45.1,43.9,0.1,633.1,0.6,1621,0.2
1,0,19,1127,1154,63,44.3,43,0,646.3,0.6,1620.3,0.4
2,0,19,1129,1146,60,45.2,43.9,0,630,0.2,1623.2,0.2
2,1,19,5280,6144,201,93.6,91.4,2.6,1077.9,2892,1609.9,3452.3
2,1,0,5481,5738,113,117.7,109.3,3.4,1031.8,2899.6,1653.6,3433.3
2,3,0,6221,6687,246,206.1,203.2,1,1250.5,4394,1616,5614
2,0,0,1173,1183,56,45.3,44.1,0,1467.5,0.3,857.9,0.4
2,3,19,6622,7276,351,217.4,202.2,3,1346.3,4925.5,1561,5255.8
3,3,0,6945,7116,269,178.7,170.6,0.2,1279.3,4761.9,1668.1,6007.1
3,0,0,1160,1188,53,45.9,44.2,0,1586.5,0.4,682.9,1.8
3,1,19,5646,6237,124,98.4,94.3,0,1847.2,3575.7,824.7,2959.4
3,1,0,5802,6497,127,97,93.4,0.2,1825.3,3608.2,795.1,3032.9
3,0,19,1132,1163,51,43.5,42,0,1398.7,0.6,825.1,1.1
3,3,19,6397,7024,224,179.4,168.4,0.1,1076.6,4078.8,1602.6,5538.5
4,0,0,1133,1168,67,44.5,43.5,0,1465.3,0.2,817.9,1.2
4,3,19,6587,7369,322,198.1,188,0.6,1549.8,5443.8,1315.5,4868.8
4,1,0,6040,6754,119,90.1,86.2,0.9,1835.5,3758.2,845.3,3111.4
4,3,0,6628,7281,276,203,196.5,0.4,1091.2,4194.3,1742.6,6036.3
4,1,19,5710,6076,134,92.6,88.4,0.2,1037.1,3057.3,1627.7,3530.7
4,0,19,1141,1148,54,45.3,44,0,1384.5,0.3,881.8,0.9
```

```csv
parent_cpu,child_cpu,pipe_med_us
0,0,1423.089
0,1,1334.152
0,1,1339.89
0,0,1428.012
0,0,1412.336
0,1,1348.534
0,1,1345.4
0,0,1428.155
0,0,1412.684
0,1,1334.6
```

</details>
