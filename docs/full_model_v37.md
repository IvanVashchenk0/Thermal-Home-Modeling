# Native v3.7 research models in the residential pipeline

Production uses `residential-batch --model-kind v37`. The existing residential batch coordinator, worker limits, EnergyPlus runner, JSON records, exports, recovery and verifier handle both model versions. V0 remains the default. Its input serialization and assumption snapshot retain the historical V0 values.

The native generator emits EnergyPlus 26.2 IDFs directly. IDF is the retained native text format because the source's ordered fields can be reproduced exactly without a conversion process. Geometry, materials, Kiva, gains, schedules, infiltration, ventilation, heat recovery and ideal loads are retained. Only the simple-glazing study path is included. The source GUI, product-specific layer-by-layer tools, batch scripts and reporting functions are excluded from the native module.

Research definitions extend `catalogs/residential_v0_assumptions.json` under `v37`. This section contains the cities, six house configurations, materials/walls, study glazing, city attic eligibility, operation defaults, geometry constants and approved EPW hashes. The immutable workbook catalog remains the source of the previously approved research values. The main matrix uses all twelve study walls and windows in each city and enumerates 414,720 distinct research identities.

The original ZIP is reference evidence stored separately. Production requires the repository, an EnergyPlus 26.2 installation, approved EPWs and the saved selection. The duplicate full-model runner, archive-backed catalog, per-case transition and separate Slurm scripts have been removed. `full-model verify/recover` remains for historical campaign artifacts.

## Frozen pilot and private inputs

Keep `selected_cases.csv` and its existing `pilot_spec.json` together. The 4,320-row pilot CSV is preserved byte-for-byte with SHA-256 `deb3a594ef8ed3820e4020c5b73771c3a606990f1633e533ce67b7efb9820950`. Original research case IDs remain in every result. Native execution signatures include configuration, generator, catalog, weather, engine and parser definitions. These signatures deliberately differ from the earlier adapter signatures.

Copy the six approved TMYx EPWs once to a persistent weather directory. Copy the pilot and the existing 72-case benchmark selection as private input files. These generated selections and EPWs remain outside public Git. File names and hashes must match the native catalog. All cases retain raw outputs.

## Workstation validation and measured performance

Six representative cases cover every city and house configuration, including slabs, conditioned basements, two-story houses, R-70 insulation and heat recovery. Their physical objects match saved v3.7 reference models after normalization of optional trailing blank fields. All 24 annual energy comparisons have zero difference. The same EnergyPlus 26.2.0 executable and EPW bytes were used for both paths. Boston retains the reference psychrometric warning for physical review.

| Measurement | Previous adapter | Native residential pipeline |
|---|---:|---:|
| Cases / workers | 6 / 4 | 6 / 4 |
| End-to-end wall time, seconds | 23.945 | 4.810 |
| EnergyPlus, summed worker-seconds | 17.685 | 14.546 |
| Transition, summed worker-seconds | 60.008 | 0 |
| Native model generation, summed worker-seconds | Included below | 0.00405 |
| Generation including transition, summed worker-seconds | 60.127 | — |
| SQLite parsing, summed worker-seconds | 0.02821 | 0.02353 |
| Hashing, measured seconds | 0.06187 | 0.00220 SQL hashing, plus shared preparation |
| Input file operations, summed worker-seconds | Included in generation | 0.01947 |
| Shared native preparation wall time, seconds | — | 0.01456 |
| Checkpoint wall time, seconds | Included in exports | 0.00274 |
| Export time, seconds | 0.08190 | 0.06820 |
| Final old-path verification, seconds | 0.10196 | Measured separately by verifier |

Nested old-path measurements overlap. Summed worker durations are not additive wall time. The native wall time is the original batch summary's application measurement, including preparation and exports. The old measurement wraps its full campaign call and includes final verification. Both are fresh local runs. Host load and simulator durations vary. These measurements identify conversion overhead locally, while the Talon job 316378 logs remain unavailable for job-specific attribution.

The native pipeline writes one result and indexed record per completion. Progress checkpoints update the manifest. CSV/Parquet snapshots are written at completion, orderly interruption or explicit recovery. Full models are generated within the bounded worker pool. Weather/executable hashes and the cache index are shared across preparation. Per-case timings are retained in result JSON and indexed records, with campaign stage totals in `batch_summary.json`.

## Manual Talon commands

Pull the reviewed refactor revision after it is published. Set absolute Talon paths using the existing environment variables and site-specific module setup.

```sh
export THM_PYTHON=/absolute/path/to/venv/bin/python
export ENERGYPLUS_EXE=/absolute/path/to/EnergyPlus-26-2-0/energyplus
export THM_INPUT_ROOT=/persistent/path/native-v37/input
export THM_OUTPUT_ROOT=/persistent/path/native-v37/output
export THM_WEATHER_ROOT=/persistent/path/weather-tmyx
export THM_PILOT_SELECTION=/persistent/path/pilot/selected_cases.csv
export THM_BENCHMARK_SELECTION=/persistent/path/benchmark-selection/selected_cases.csv

"$THM_PYTHON" main.py residential-batch --model-kind v37 --dry-run
sha256sum "$THM_PILOT_SELECTION"
```

The dry run must report 414,720. Check the pilot checksum above. Run the small fresh benchmark through the original Slurm script. The memory/time below are initial benchmark allocations, which must be checked against your site's available limits.

```sh
sbatch --export=ALL --nodes=1 --ntasks=1 --cpus-per-task=36 --mem=64G --time=00:30:00 scripts/talon_residential.sbatch --model-kind v37 --selection "$THM_BENCHMARK_SELECTION" --weather-root "$THM_WEATHER_ROOT" --fresh
squeue -j JOB_ID
sacct -j JOB_ID --format=JobID,State,Elapsed,AllocCPUS,MaxRSS,TotalCPU
```

The existing script sets OMP, OpenBLAS and MKL threads to one and appends `--workers auto`. Effective workers follow the actual allocation, affinity, cgroup constraints and pending case count. Raw outputs remain persistent. Inspect `batch_summary.json` and per-case stage timings. Use measured memory, runtime and storage to choose pilot resources.

```sh
"$THM_PYTHON" main.py residential-verify --batch "$THM_OUTPUT_ROOT/batches/BENCHMARK_BATCH_ID"
sbatch --export=ALL --nodes=1 --ntasks=1 --cpus-per-task=36 --mem=MEASURED_MEMORY --time=MEASURED_TIME scripts/talon_residential.sbatch --model-kind v37 --selection "$THM_PILOT_SELECTION" --weather-root "$THM_WEATHER_ROOT" --fresh
"$THM_PYTHON" main.py residential-verify --batch "$THM_OUTPUT_ROOT/batches/PILOT_BATCH_ID"
"$THM_PYTHON" main.py residential-recover --batch "$THM_OUTPUT_ROOT/batches/PILOT_BATCH_ID"
sbatch --export=ALL --nodes=1 --ntasks=1 --cpus-per-task=36 --mem=MEASURED_MEMORY --time=MEASURED_TIME scripts/talon_residential.sbatch --resume-batch "$THM_OUTPUT_ROOT/batches/PILOT_BATCH_ID"
```

Resume uses saved cases and snapshots through the original pipeline. Successful cache candidates are checked against model/SQL hashes and annual outputs. Verification connects saved configuration, effective signature, generated model, weather, raw completion and SQL metrics to indexed records and CSV/Parquet. For native models it also reproduces the generated model from the resolved configuration using the installed native generator. Retain the matching repository revision when verifying historical native runs.

The native production selection loader currently supports the main study. Existing remodel and sensitivity designs and their completed data remain separate reference artifacts. Native execution for those studies requires a separate state-mapping extension before submission.
