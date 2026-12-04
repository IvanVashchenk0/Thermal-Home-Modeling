# Talon residential campaigns

This is a deployment template, not a record of a successful Talon run. Confirm
the current partition, job limits, storage policy, Python module, and EnergyPlus
installation with Talon before submitting. EnergyPlus must have its `ExampleFiles`
and `WeatherData` directories. The five research EPWs under
`data/weather/research/` are ignored by Git and must be copied separately. The
matching Washington Dulles EPW must be available under EnergyPlus `WeatherData`.

## Configure

From the repository checkout, install Python 3.11+ and dependencies in a Linux
environment, then export absolute paths. Choose input/output roots on an approved
filesystem with enough quota. Check that the selected executable reports the
expected EnergyPlus version and that `residential-batch --dry-run` finds all six
stations and exactly 1,728 unique cases.

```sh
export THM_PYTHON=/verified/path/to/venv/bin/python
export ENERGYPLUS_EXE=/verified/path/to/energyplus
export THM_INPUT_ROOT=/verified/writable/path/input
export THM_OUTPUT_ROOT=/verified/writable/path/output
"$THM_PYTHON" main.py residential-batch --config examples/residential_all_cities.json --sampling full_factorial --fresh --dry-run
```

The Slurm script is `scripts/talon_residential.sbatch`. It requests one node and
one task, runs Python in the foreground, and writes separate `slurm-*.out` and
`slurm-*.err` logs in the submission directory. It appends `--workers auto` and
does not use the detached `--background` mode. Slurm sends a warning signal ten
minutes before the time limit, when supported; the Python CLI stops scheduling,
waits for active cases, preserves their records, and exits nonzero. Slurm may
terminate work before active simulations finish if the remaining time is too
short. Resume from the saved batch afterward.

The script intentionally does not specify a partition, module, CPU count,
memory, or time. Supply verified values at submission. These are **examples**:

```sh
sbatch --export=ALL --cpus-per-task=4 --mem=16G --time=02:00:00 \
  scripts/talon_residential.sbatch --count 1 --sampling balanced --seed 42 --fresh

sbatch --export=ALL --cpus-per-task=4 --mem=16G --time=04:00:00 \
  scripts/talon_residential.sbatch --config examples/residential_validation_12.json --fresh

sbatch --export=ALL --cpus-per-task=8 --mem=32G --time=08:00:00 \
  scripts/talon_residential.sbatch --count 50 --sampling balanced --seed 42 --fresh

sbatch --export=ALL --cpus-per-task=16 --mem=64G --time=24:00:00 \
  scripts/talon_residential.sbatch --config examples/residential_all_cities.json --sampling full_factorial --fresh
```

The CPU, memory, and time values above are placeholders, not measured Talon
requirements. Add `--partition=...` only after verifying the correct partition.
Run stages in order; inspect Slurm `MaxRSS`, process count, wall time, filesystem
use, EnergyPlus warnings, and data integrity before increasing scale. Avoid
overlapping campaigns that share output roots unless their combined allocated
resources and filesystem load have been reviewed.

## Verify, recover, resume

```sh
"$THM_PYTHON" main.py residential-verify --batch "$THM_OUTPUT_ROOT/batches/residential_ID"
"$THM_PYTHON" main.py residential-recover --batch "$THM_OUTPUT_ROOT/batches/residential_ID"
sbatch --export=ALL --cpus-per-task=4 --mem=16G --time=04:00:00 \
  scripts/talon_residential.sbatch --resume-batch "$THM_OUTPUT_ROOT/batches/residential_ID"
```

Verification exits zero only when every saved case has a successful unique
record, CSV and Parquet match the records, and the generated model and raw files
pass traceability and completion checks. Recovery should be invoked only after
the original job has stopped; it rewrites derived CSV/Parquet and reconciles the
manifest from indexed records. A partial or failed batch remains incomplete.
Resume creates a new attempt from saved cases and catalog snapshots and reuses
validated successful results. Do not pass `--fresh` on resume.

## Frozen 41,472-case native benchmark

Use a separate Talon checkout and a new input/output root for this attempt. On your
workstation, package the reviewed Git revision and copy it to the designated
checkout. Set `THM_REVIEWED_REV` to that revision, `THM_TALON_SSH` to your Talon SSH
login or alias, and `THM_TALON_CHECKOUT` to a new absolute checkout directory on Talon.

```bash
THM_ARCHIVE="$(mktemp -d)/thermal-home-modeling.tar.gz"
git archive --format=tar.gz --output="$THM_ARCHIVE" "$THM_REVIEWED_REV"
ssh "$THM_TALON_SSH" mkdir -p "$THM_TALON_CHECKOUT"
scp "$THM_ARCHIVE" "$THM_TALON_SSH:$THM_TALON_CHECKOUT/source.tar.gz"
ssh "$THM_TALON_SSH" tar -xzf "$THM_TALON_CHECKOUT/source.tar.gz" -C "$THM_TALON_CHECKOUT"
```

A checkout installed from an archive has no Git metadata. Record the reviewed
revision used to produce the archive in the benchmark notes. A Git checkout
records its commit and dirty status automatically when Git is available.

On Talon, load the site-approved Python 3.11+ environment, then install the
project dependencies and point to the existing EnergyPlus 26.2.0 installation
and six approved TMYx files. Set `THM_TALON_CHECKOUT`, `ENERGYPLUS_EXE`, and
`THM_WEATHER_ROOT` to the verified Talon paths. Choose a storage location with
sufficient quota for the complete raw and indexed results.

```bash
cd "$THM_TALON_CHECKOUT"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export THM_PYTHON="$PWD/.venv/bin/python"
export THM_10PCT_SELECTION="$HOME/thm-data/selections/v37-10percent-20261204-093725/selected_cases.csv"
THM_ATTEMPT_ROOT="$(mktemp -d "${THM_BENCHMARK_STORAGE:?Set the approved absolute storage directory}/v37-10percent.XXXXXX")"
export THM_INPUT_ROOT="$THM_ATTEMPT_ROOT/input"
export THM_OUTPUT_ROOT="$THM_ATTEMPT_ROOT/output"
export ENERGYPLUS_EXE THM_WEATHER_ROOT
export THM_CHECKPOINT_INTERVAL=300 THM_PROGRESS_INTERVAL=60
"${ENERGYPLUS_EXE:?Set the verified EnergyPlus 26.2.0 executable}" --version
test -r "${THM_WEATHER_ROOT:?Set the approved TMYx weather directory}"
```

Submit only after both guards succeed. Leave the companion `pilot_spec.json`
beside the selection. The dry run checks its hash, count, row identities, and
ordering as loaded from the CSV. Execution verifies the approved weather file
hashes before starting EnergyPlus.

```bash
(
  set -euo pipefail
  printf '%s  %s\n' \
    '29fa4b6a2be210fbec9d078de07d0a426c3e16458d77c291387d1e95d7fb23b8' \
    "$THM_10PCT_SELECTION" | sha256sum -c -
  "$THM_PYTHON" main.py residential-batch --model-kind v37 \
    --selection "$THM_10PCT_SELECTION" --weather-root "$THM_WEATHER_ROOT" --fresh --dry-run \
    | "$THM_PYTHON" -c 'import json, sys; sys.exit(0 if json.load(sys.stdin)["selected_configurations"] == 41472 else "Expected 41,472 cases")'
  sbatch --export=ALL --parsable --nodes=1 --ntasks=1 --cpus-per-task=36 \
    --mem=64G --time=03:00:00 scripts/talon_residential.sbatch --model-kind v37 \
    --selection "$THM_10PCT_SELECTION" --weather-root "$THM_WEATHER_ROOT" --fresh
)
```

The job prints the batch directory in its first residential progress line.
Set `JOB_ID` to the number returned by `sbatch` and `BATCH_DIR` to that logged
directory. Use the small JSON file for repeated monitoring.

```bash
tail -F "slurm-thermal-residential-${JOB_ID}.err"
"$THM_PYTHON" -m json.tool "$BATCH_DIR/progress.json"
watch -n 30 -x -- "$THM_PYTHON" -m json.tool "$BATCH_DIR/progress.json"
squeue -j "$JOB_ID"
sstat -j "${JOB_ID}.batch" --format=JobID,AveCPU,AveRSS,MaxRSS,MaxDiskRead,MaxDiskWrite
sacct -j "$JOB_ID" --format=JobID,State,ExitCode,ElapsedRaw,AllocCPUS,MaxRSS,TotalCPU,CPUTimeRAW
quota -s
df -h "$THM_ATTEMPT_ROOT"
du -sh "$THM_INPUT_ROOT" "$THM_OUTPUT_ROOT"
```

Run the recursive storage measurement sparingly. Compare new executions per
minute and worker occupancy across the run. The application divides summed
EnergyPlus process wall time by execution wall time times worker count.
For Slurm CPU utilization, divide `TotalCPU` converted to seconds by
`CPUTimeRAW` on the corresponding accounting row. Slurm can undercount child
CPU time when a step is interrupted.

To request a graceful drain from the login node, signal just the batch process.

```bash
scancel --batch --signal=USR1 "$JOB_ID"
```

The same shutdown path handles batch SIGINT, SIGUSR1, and SIGTERM. The
coordinator stops new submissions and preserves successful active results as
time permits. The ten-minute Slurm signal is the available drain window.
Forced termination or a stalled filesystem can prevent finalization. Once the
submission files exist, a new attempt can resume even if initial preparation
never finished. Run verification or export recovery through Slurm for large
batches because they read the indexed records and raw artifacts.

```bash
srun --ntasks=1 --cpus-per-task=2 --mem=8G --time=01:00:00 \
  "$THM_PYTHON" main.py residential-verify --batch "$BATCH_DIR"
srun --ntasks=1 --cpus-per-task=2 --mem=8G --time=01:00:00 \
  "$THM_PYTHON" main.py residential-recover --batch "$BATCH_DIR"
sbatch --export=ALL --nodes=1 --ntasks=1 --cpus-per-task=36 --mem=64G --time=03:00:00 \
  scripts/talon_residential.sbatch --resume-batch "$BATCH_DIR"
```

Recover only after the writer exits. Recovery can rebuild a partial export and
return nonzero because the campaign is incomplete. Resume creates a new batch
and validates cache candidates against the saved study inputs and raw outputs.
Before the full matrix, confirm sustained throughput near 396 new runs per
minute across the 41,472 cases, stable worker occupancy and MaxRSS, successful
verification and trial resume, and adequate quota and inode headroom based on
the measured per-case footprint. Benchmark cache workers at 1, 4, 8, and 16 on
the intended Talon filesystem before tuning that setting.

The CLI flags `--checkpoint-interval` and `--progress-interval` take seconds.
`--cache-validation-workers` takes a positive worker count and defaults to four,
capped by the allocated CPUs. These flags override the corresponding
`THM_CHECKPOINT_INTERVAL`, `THM_PROGRESS_INTERVAL`, and
`THM_CACHE_VALIDATION_WORKERS` environment or `.env` settings. Run reusable
cache trials one at a time against the same completed batch.

```bash
sbatch --export=ALL --nodes=1 --ntasks=1 --cpus-per-task=36 --mem=64G --time=03:00:00 \
  scripts/talon_residential.sbatch --resume-batch "$BATCH_DIR" --cache-validation-workers 1
```

Repeat with 4, 8, and 16 after the preceding trial exits. Compare cache-index
and cache-validation wall time and the checksum and SQLite worker totals in
each trial's `batch_summary.json`.

References
[UND HPC storage guidance](https://undhpc.gitlab.io/Info_and_FAQ/HPC_info.html),
[Slurm batch signals](https://slurm.schedmd.com/sbatch.html#OPT_signal), and
[Slurm accounting](https://slurm.schedmd.com/sacct.html).
