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

For these full-retention commands, verification exits zero only when every saved case has a successful unique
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
/usr/lpp/mmfs/bin/mmlsquota -u "$USER" fs7700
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

## Remaining 373,248 native v3.7 cases

Use Bash for the commands below. Review the compact-retention change and deploy
its commit to Talon. Set `THM_REVIEWED_REV` to that commit, `THM_TALON_SSH` to
your login or SSH alias, and `THM_TALON_CHECKOUT` to a new absolute Talon path.
This transfers a bundle with Git metadata so the jobs record the deployed
revision.

```bash
THM_DEPLOY_TMP="$(mktemp -d)"
THM_REVIEWED_REV="$(git rev-parse "$THM_REVIEWED_REV")"
git merge-base --is-ancestor "$THM_REVIEWED_REV" HEAD
git bundle create "$THM_DEPLOY_TMP/thm.bundle" HEAD
scp "$THM_DEPLOY_TMP/thm.bundle" "$THM_TALON_SSH:thm-v37-$THM_REVIEWED_REV.bundle"
ssh "$THM_TALON_SSH" git clone "thm-v37-$THM_REVIEWED_REV.bundle" "$THM_TALON_CHECKOUT"
ssh "$THM_TALON_SSH" git -C "$THM_TALON_CHECKOUT" checkout --detach "$THM_REVIEWED_REV"
```

On Talon, set `ENERGYPLUS_EXE` and `THM_WEATHER_ROOT` to the same EnergyPlus
26.2.0 executable and approved weather directory used for the completed batch.
Set `THM_ORIGINAL_BATCH` to that batch's actual directory from the previous job
log. Keep its original input and output paths accessible for raw verification.
Talon reports GPFS quota usage with `/usr/lpp/mmfs/bin/mmlsquota`. Use `df -P` to
confirm `fs7700` covers the run directory and use the GPFS `USR` row to check
usage. Both shards must use the same user quota. The intended budget is
**67.9 GB** after reserving **30 GB**
out of the reported **97.9 GB** free, or **181,917 bytes per additional case**
including filesystem overhead. All budget figures here use decimal bytes.

```bash
cd "$THM_TALON_CHECKOUT"
export PYTHONPATH="$PWD"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export THM_PYTHON="$PWD/.venv/bin/python"
export THM_RUN_ROOT="${THM_RUN_ROOT:?Set the existing campaign root containing selections and trial-selection}"
export THM_CHECKPOINT_INTERVAL=300 THM_PROGRESS_INTERVAL=60
export THM_QUOTA_FILESYSTEM=fs7700
export ENERGYPLUS_EXE THM_WEATHER_ROOT THM_ORIGINAL_BATCH
export THM_TALON_PARTITION="${THM_TALON_PARTITION:-talon}"
mkdir -p "$THM_RUN_ROOT/logs"
"$ENERGYPLUS_EXE" --version
/usr/lpp/mmfs/bin/mmlsquota -u "$USER" "$THM_QUOTA_FILESYSTEM"
```

### One 720-case gzip validation against job 322929

Set `THM_FULL_TRIAL_BATCH` to the saved full-retention batch directory from
job **322929**. Use the same executable and absolute weather path as that job.
The commands use the existing 720-case selection under `trial-selection`
and the two existing production CSVs under `selections`.
New compact runs save individual results and indexed records as `.json.gz`.
Existing compact `.json` checkpoints remain usable for resume and verification.

```bash
set -o pipefail
: "${THM_FULL_TRIAL_BATCH:?Set the saved batch directory from Slurm job 322929}"
THM_FULL_TRIAL_ROOT="${THM_FULL_TRIAL_ROOT:-$(dirname "$(dirname "$(dirname "$THM_FULL_TRIAL_BATCH")")")}"
THM_GZIP_TRIAL="$(mktemp -d "$THM_RUN_ROOT/gzip-trial.XXXXXX")"
THM_GZIP_JOB=$(THM_INPUT_ROOT="$THM_GZIP_TRIAL/input" THM_OUTPUT_ROOT="$THM_GZIP_TRIAL/output" \
  sbatch --wait --parsable --export=ALL --partition="$THM_TALON_PARTITION" --cpus-per-task=36 --mem=64G \
    --time=00:15:00 --job-name=v37-gzip-trial --output="$THM_GZIP_TRIAL/slurm-%j.out" \
    --error="$THM_GZIP_TRIAL/slurm-%j.err" scripts/talon_residential.sbatch \
    --model-kind v37 --retention compact --fresh \
    --selection "$THM_RUN_ROOT/trial-selection/selected_cases.csv" --weather-root "$THM_WEATHER_ROOT" \
    --quota-filesystem "$THM_QUOTA_FILESYSTEM" --quota-stop-bytes 167000000000)
printf 'Compact validation job %s\n' "$THM_GZIP_JOB"
THM_GZIP_BATCH=$(find "$THM_GZIP_TRIAL/output/batches" -mindepth 1 -maxdepth 1 -type d -print -quit)
srun --partition="$THM_TALON_PARTITION" --ntasks=1 --cpus-per-task=2 --mem=8G --time=00:15:00 \
  "$THM_PYTHON" scripts/validate_v37_retention.py compare \
  --full-batch "$THM_FULL_TRIAL_BATCH" --full-root "$THM_FULL_TRIAL_ROOT" \
  --compact-batch "$THM_GZIP_BATCH" --compact-root "$THM_GZIP_TRIAL" \
  | tee "$THM_GZIP_TRIAL/report.json"
```

The comparison verifies both batches and checks exact parity for configurations,
input signatures, model hashes, and annual J and kWh values. It reports actual
GPFS allocated bytes for each run tree and for the individual and indexed JSON
records. The compact projection includes exports, consolidation, diagnostics,
overhead, and the quota drain reserve.

Run the following storage gate after the comparison succeeds. Both production
shards can be submitted immediately once it reports a quota threshold.

```bash
unset THM_QUOTA_STOP_BYTES
THM_QUOTA_STOP_BYTES=$("$THM_PYTHON" - "$THM_GZIP_TRIAL/report.json" "$THM_QUOTA_FILESYSTEM" <<'PY'
import json
from pathlib import Path
import sys
from thermal_home_modeling.storage.residential_quota import quota_used_bytes

report = json.loads(Path(sys.argv[1]).read_text())
compact = report["compact"]
if report["equivalent_cases"] != 720 or not report["storage_pass"]:
    sys.exit("The 720-case parity and storage check must pass")
for kind in ("simulation_records", "indexed_records"):
    if compact[kind]["count"] != 720 or compact[kind]["compressed"] != 720:
        sys.exit(f"Expected 720 gzip records for {kind}")
if quota_used_bytes(sys.argv[2]) + report["projected_bytes"] > 170_000_000_000:
    sys.exit("Current quota usage plus projected campaign storage exceeds 170 GB")
print(report["quota_stop_bytes"])
PY
)
export THM_QUOTA_STOP_BYTES
```

### Manual submission and recovery

Each invocation below submits one independent node. To use a single allocation
at a time, submit the second shard after the first completes. At 403/minute
the planned execution is about 7.7 hours with both nodes or 15.4 hours in series,
plus queue, setup, and export time.

```bash
submit_shard() {
  local shard="$1"
  THM_INPUT_ROOT="$THM_RUN_ROOT/$shard/input" THM_OUTPUT_ROOT="$THM_RUN_ROOT/$shard/output" \
    sbatch --parsable --export=ALL --partition="$THM_TALON_PARTITION" --cpus-per-task=36 --mem=64G \
      --time=10:00:00 --job-name="v37-$shard" --output="$THM_RUN_ROOT/logs/%x-%j.out" \
      --error="$THM_RUN_ROOT/logs/%x-%j.err" scripts/talon_residential.sbatch \
      --model-kind v37 --retention compact --fresh --selection "$THM_RUN_ROOT/selections/$shard/selected_cases.csv" \
      --weather-root "$THM_WEATHER_ROOT" --quota-filesystem "$THM_QUOTA_FILESYSTEM" \
      --quota-stop-bytes "${THM_QUOTA_STOP_BYTES:?Pass the 720-case gzip validation and storage gate first}"
}
THM_SHARD_JOB_1=$(submit_shard shard-001)
THM_SHARD_JOB_2=$(submit_shard shard-002)
squeue -j "${THM_SHARD_JOB_1%%;*},${THM_SHARD_JOB_2%%;*}"
```

Set `SHARD` to the shard name and `JOB_ID` to its numeric job ID. Set
`BATCH_DIR` to the batch directory printed by that attempt in the log.

```bash
tail -F "$THM_RUN_ROOT/logs/v37-$SHARD-$JOB_ID.err"
watch -n 30 -x -- "$THM_PYTHON" -m json.tool "$BATCH_DIR/progress.json"
sacct -j "$JOB_ID" --format=JobID,State,ExitCode,ElapsedRaw,AllocCPUS,MaxRSS,TotalCPU,CPUTimeRAW
/usr/lpp/mmfs/bin/mmlsquota -u "$USER" "$THM_QUOTA_FILESYSTEM"
```

Each compact job samples the aggregate quota every 30 seconds. The progress
file includes the latest usage and threshold. Crossing the threshold or
missing two consecutive quota samples drains active workers, saves their
checkpoints, and exits with status 130. Derived partial exports are deferred
on quota stops. Restore headroom before resuming. If a manual drain is needed,
signal the batch process with the command below. Use the same roots on resume
and record the new batch directory for consolidation.

```bash
scancel --batch --signal=USR1 "$JOB_ID"

THM_INPUT_ROOT="$THM_RUN_ROOT/$SHARD/input" THM_OUTPUT_ROOT="$THM_RUN_ROOT/$SHARD/output" \
  sbatch --parsable --export=ALL --partition="$THM_TALON_PARTITION" --cpus-per-task=36 --mem=64G \
    --time=10:00:00 --job-name="v37-$SHARD" --output="$THM_RUN_ROOT/logs/%x-%j.out" \
    --error="$THM_RUN_ROOT/logs/%x-%j.err" scripts/talon_residential.sbatch --resume-batch "$BATCH_DIR"
```

### Verify and consolidate

Set `THM_SHARD_BATCH_1` and `THM_SHARD_BATCH_2` to the completed attempt for each
shard. Compact verification uses the durable results and both exports. The
consolidator also performs full raw-artifact verification of the original batch.
Use recovery only after the batch writer has stopped and sufficient quota space
is available to rebuild derived exports.

```bash
for batch in "$THM_SHARD_BATCH_1" "$THM_SHARD_BATCH_2"; do
  srun --partition="$THM_TALON_PARTITION" --ntasks=1 --cpus-per-task=2 --mem=8G --time=01:00:00 \
    "$THM_PYTHON" main.py residential-verify --batch "$batch"
done
# Rebuild derived views for a stopped attempt.
srun --partition="$THM_TALON_PARTITION" --ntasks=1 --cpus-per-task=2 --mem=8G --time=01:00:00 \
  "$THM_PYTHON" main.py residential-recover --batch "$BATCH_DIR"

srun --partition="$THM_TALON_PARTITION" --ntasks=1 --cpus-per-task=4 --mem=16G --time=02:00:00 \
  "$THM_PYTHON" main.py residential-consolidate --original-batch "$THM_ORIGINAL_BATCH" \
  --shard-batch "$THM_SHARD_BATCH_1" --shard-batch "$THM_SHARD_BATCH_2" --destination "$THM_RUN_ROOT/final"
"$THM_PYTHON" -m json.tool "$THM_RUN_ROOT/final/consolidation.json"
```

The final directory contains `batch_results.csv`, `batch_results.parquet`, and
`consolidation.json` with 414,720 verified case identities and both file hashes.

References
[UND HPC storage guidance](https://undhpc.gitlab.io/Info_and_FAQ/HPC_info.html),
[Slurm batch signals](https://slurm.schedmd.com/sbatch.html#OPT_signal), and
[Slurm accounting](https://slurm.schedmd.com/sacct.html).
