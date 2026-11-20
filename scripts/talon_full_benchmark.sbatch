#!/usr/bin/env bash
#SBATCH --job-name=thermal-v37-benchmark
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --output=slurm-%x-%j.out
#SBATCH --error=slurm-%x-%j.err
#SBATCH --signal=B:USR1@600
set -euo pipefail
cd "${SLURM_SUBMIT_DIR:?Submit from the checkout}"
: "${THM_PYTHON:?Set Python}"
: "${THM_FULL_OUTPUT_ROOT:?Set persistent full-model output root}"
: "${THM_BUILDER_ARCHIVE:?Set private source zip}"
: "${ENERGYPLUS_EXE:?Set EnergyPlus 26.2}"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
selection="$THM_FULL_OUTPUT_ROOT/benchmark-selection-$SLURM_JOB_ID"
batch="$THM_FULL_OUTPUT_ROOT/benchmark-$SLURM_JOB_ID"
"$THM_PYTHON" main.py full-model sample --benchmark --output "$selection"
# Print measured filesystem candidates while retaining all models and outputs persistently.
printf 'SLURM_TMPDIR=%s TMPDIR=%s\n' "${SLURM_TMPDIR:-unset}" "${TMPDIR:-unset}"
df -h "$THM_FULL_OUTPUT_ROOT" "${SLURM_TMPDIR:-/tmp}"
exec "$THM_PYTHON" main.py full-model run --selection "$selection" --output "$batch" --workers auto --fresh
