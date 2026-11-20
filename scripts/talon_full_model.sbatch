#!/usr/bin/env bash
#SBATCH --job-name=thermal-full-v37
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --output=slurm-%x-%j.out
#SBATCH --error=slurm-%x-%j.err
#SBATCH --signal=B:USR1@600
set -euo pipefail
cd "${SLURM_SUBMIT_DIR:?Submit from the project checkout}"
: "${THM_PYTHON:?Set the Python executable}"
: "${ENERGYPLUS_EXE:?Set the EnergyPlus 26.2 executable}"
: "${THM_BUILDER_ARCHIVE:?Set the private v3.7 archive path}"
: "${SLURM_CPUS_PER_TASK:?Supply --cpus-per-task up to 36}"
if (( SLURM_CPUS_PER_TASK > 36 )); then
  echo 'This workflow supports allocations up to 36 CPUs' >&2
  exit 2
fi
# Prevent numerical libraries from multiplying CPU use inside each worker.
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
printf 'Job %s allocated %s CPUs on %s\n' "$SLURM_JOB_ID" "$SLURM_CPUS_PER_TASK" "$SLURMD_NODENAME"
printf 'Scratch candidates SLURM_TMPDIR=%s TMPDIR=%s\n' "${SLURM_TMPDIR:-unset}" "${TMPDIR:-unset}"
df -h . "${SLURM_TMPDIR:-/tmp}"
exec "$THM_PYTHON" main.py full-model run "$@" --workers auto
