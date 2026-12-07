# Residential orchestration scalability

## Review and validation

The pre-change coordinator rebuilt a status list on every event, serialized the
manifest every two seconds or 25 completed cases, and replenished the pool
after running the completion callback. A successful batch exported the pair
of datasets twice. Cache validation performed filesystem, checksum, and SQLite
checks serially. The V0 foreground CLI could repeat validation during preflight.

Phase 1 adds timed checkpoints, incremental accounting, a separate progress
file, durable submissions, and one terminal dataset export. Phase 2 separates
the immutable case plan, compact manifest, numbered records, and exports. It
bounds cache validation and execution queues, replenishes workers before
aggregate work, and exports in fixed-size chunks. Source and destination
checkpoints retain atomic file replacement.

The suite ran against baseline `86a9d5af9100353b2de4eba217eabcfe416a1ab6`
and the independently saved Phase 1 revision. The baseline had 197 passes and
five skips. Phase 1 had 206 passes and five skips. Phase 2 had 218 passes and
five skips. The skipped tests require
opt-in or external real-run fixtures.

A six-case local run using EnergyPlus 26.2.0 compared the baseline to Phase 2.
The ordered input signatures, each generated IDF SHA-256, and all 24 annual
physical metric values matched exactly. Verification passed and resume reused
all six results. The 4,320-case frozen pilot retained its original SHA-256 and
passed the selection dry run. The 41,472-case selection is private on Talon.
Its supplied SHA-256 is pinned in the [submission runbook](talon.md#frozen-41472-case-native-benchmark).

A separate foreground CLI run received process-level SIGUSR1 with two active
EnergyPlus workers. It exited with status 130 after committing both results.
The resumed attempt validated and reused those two results and completed all
six cases.

## Synthetic coordinator benchmarks

The harness substitutes sleeping workers that write representative individual
records. It uses real configuration preparation, the coordinator, the
checkpoint writer, and the dataset exporter. The table uses the 20 ms worker
fixture on one macOS filesystem with eight effective workers. Timed-out runs
include the available samples and the partial terminal export. Times are
seconds and bytes are decimal megabytes. Resident memory is in MiB.

| Cases | Code | Committed | Preparation | Execution | Export phase | Checkpoint writes | Process peak RSS |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 4,320 | Baseline | 4,320 | 0.51 | 35.34 | 0.50 | 1,613.66 MB | 390.4 |
| 4,320 | Phase 1 | 4,320 | 0.77 | 16.11 | 0.37 | 18.42 MB | 197.8 |
| 4,320 | Phase 2 | 4,320 | 0.73 | 14.47 | 0.93 | 0.005 MB | 159.4 |
| 41,472 | Baseline, 65 s limit | 2,600 | 4.48 | 61.63 | 0.17 | 4,058.36 MB | 876.1 |
| 41,472 | Phase 1 | 41,472 | 6.73 | 157.79 | 3.49 | 177.16 MB | 1,001.7 |
| 41,472 | Phase 2 | 41,472 | 6.37 | 139.12 | 13.16 | 0.005 MB | 207.9 |
| 414,720 | Baseline, 90 s limit | 8 | 45.90 | 50.54 | 0.52 | 3,521.65 MB | 2,189.7 |

The 41,472-case baseline rewrote its manifest 106 times before stopping.
Phase 1 wrote three checkpoints in its complete run, spending 2.35 seconds on
aggregate checkpoint I/O. Phase 2 wrote three checkpoints in about 0.0013
seconds and a separate 26.6 MB ordered plan. Its longer export includes two
streaming passes over the checksummed records. That tradeoff reduced the
41,472-case process peak RSS by about 79% relative to Phase 1.

A serialization-only replay of saved checkpoints took a median of 0.21 s
for the final baseline 4,320-case checkpoint, 0.72 s for the partial baseline
41,472-case checkpoint, and 2.25 s for the final Phase 1 41,472-case checkpoint.
The corresponding compact Phase 2 41,472-case checkpoint took about 15 µs.
The replay measured JSON encoding alone, excluding filesystem writes.

Phase RSS was sampled every 250 ms. Baseline and Phase 1 were sampled in
separate replay trials. The 41,472-case Phase 1 memory replay used the
1 ms worker fixture. The partial 414,720-case baseline has only a lifetime
high-water mark.

| Cases and code | Preparation RSS | Execution RSS | Export RSS |
| --- | ---: | ---: | ---: |
| 4,320 baseline | 137.9 MiB | 362.2 MiB | 354.8 MiB |
| 4,320 Phase 1 | 136.7 MiB | 138.2 MiB | 179.3 MiB |
| 4,320 Phase 2 | 118.5 MiB | 119.7 MiB | 153.4 MiB |
| 41,472 baseline, partial memory replay | 288.2 MiB | 495.0 MiB | 313.0 MiB |
| 41,472 Phase 1 | 289.2 MiB | 302.6 MiB | 993.1 MiB |
| 41,472 Phase 2 | 117.8 MiB | 105.4 MiB | 207.3 MiB |

The following samples use five-second windows with cases waiting for workers.
Coordinator time includes callbacks and individual batch-record commits.
Occupancy includes the synthetic worker and its individual simulation-record
write. Baseline 41,472-case windows cover only the observed prefix.

| Cases and code | First / middle / last sampled window, seconds | Coordinator ms per result | Worker occupancy |
| --- | --- | --- | --- |
| 4,320 baseline | 0 / 15 / 30 | 2.93 / 7.57 / 8.12 | 69.5% / 52.3% / 59.4% |
| 4,320 Phase 1 | 0 / 5 / 10 | 0.55 / 0.69 / 0.63 | 95.6% / 94.7% / 94.9% |
| 4,320 Phase 2 | 0 / 5 | 0.61 / 0.64 | 93.9% / 93.8% |
| 41,472 baseline, observed prefix | 0 / 30 / 55 | 19.70 / 22.40 / 23.49 | 37.2% / 33.0% / 30.4% |
| 41,472 Phase 1 | 0 / 75 / 150 | 0.65 / 0.74 / 0.68 | 94.8% / 93.7% / 94.2% |
| 41,472 Phase 2 | 0 / 65 / 130 | 0.67 / 0.46 / 0.70 | 93.0% / 95.1% / 92.5% |

An isolated progress probe measured the legacy scan at 0.078, 0.727, and
8.30 ms per event at the three sizes. Current accounting took 0.00038,
0.00038, and 0.00043 ms per start and completion pair. An isolated scheduling
probe injected the same periodic 40 ms callback delay into both coordinator
event orders. Refilling before the callback increased measured worker
occupancy from 45.3% to 56.8% and reduced elapsed time from 2.55 to 2.04 seconds.

### Full-size Phase 2 stress run

The 414,720-case trial used the shorter 1 ms worker fixture to stress
scheduling and persistence. It completed without hitting its time limit.
The manifest and both dataset row counts matched 414,720. CSV and Parquet
totaled 657.0 MB. The Parquet file contained 102 row groups.

| Preparation | Execution | Export phase | Peak RSS by phase | Manifest writes |
| ---: | ---: | ---: | --- | ---: |
| 67.87 s | 295.97 s | 214.71 s | 99.9 / 91.2 / 241.8 MiB | 4.6 KB |

The one-time plan was 268.8 MB. In backlogged 15-second windows starting at
0, 135, and 270 seconds, coordinator time was 0.53, 0.62, and 1.16 ms per
result. Occupancy was 49.3%, 47.9%, and 46.0%. The short tasks exposed a
late coordinator slowdown. The 20 ms workload at 41,472 cases showed
stable occupancy across the sampled windows. The full-size run also
shows the cost of exporting hundreds of thousands of individual records.

### Cache revalidation sweep

Each trial reused the same 4,320 synthetic model, SQL, completion, and
provenance fixtures and validated every hit. The tiny SQLite fixture and the
workstation filesystem influence the results.

| Requested validators | Effective validators | Index wall time | Validation wall time |
| ---: | ---: | ---: | ---: |
| 1 | 1 | 0.67 s | 6.51 s |
| 4 | 4 | 0.62 s | 3.46 s |
| 8 | 8 | 0.44 s | 4.61 s |
| 16 | 8 | 0.66 s | 5.53 s |

Four was fastest on this host. The 16-worker request was capped by the
eight-core allocation. The repository default remains four until there is a
validation sweep on the Talon filesystem.

### Reproduce

Run against each saved code snapshot with the same Python environment. Use
new scratch directories so each orchestration trial has isolated records.

```bash
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-4320 --count 4320
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-41472 --count 41472
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-414720 --count 414720 --worker-seconds 0.001 --window 15 --timebox 1000
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-cache --count 4320 --cache-workers 1 4 8 16
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-progress --progress-probe
PYTHONPATH="$PWD" .venv/bin/python scripts/benchmark_residential.py /tmp/thm-scheduler --scheduler-probe
```

These timings measure orchestration on the workstation. Use the
[41,472-case Talon runbook](talon.md#frozen-41472-case-native-benchmark) to
measure EnergyPlus throughput, CPU-time utilization, and storage on Talon.
Phase 2 still keeps compact identity sets proportional to case count. Full
verification reads and reparses the retained raw outputs. The optional native
compact policy removes successful raw outputs after both checkpoints are
durable. Measure compact storage, inode demand, and throughput on Talon with
the [remaining-campaign preflight](talon.md#remaining-373248-native-v37-cases).
