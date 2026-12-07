"""Prepare paired native trials and report parity and allocated storage."""

import argparse
from collections import Counter
import json
from itertools import chain
import math
from pathlib import Path
import statistics
import subprocess
import sys

from thermal_home_modeling.energyplus.residential_native import VARIABLES
from thermal_home_modeling.experiments.residential_native_design import (
    MATRIX_COUNT, ORIGINAL_COUNT, enumerate_native_rows, write_native_selection,
)
from thermal_home_modeling.storage.residential_campaign import iter_records, read_manifest
from thermal_home_modeling.storage.residential_integrity import verify_batch
from thermal_home_modeling.utilities.files import read_json


def prepare(destination, count):
    if count <= 0 or count > MATRIX_COUNT or count % 6 or count == 4320:
        raise ValueError("Use a positive multiple of six within the matrix, excluding the frozen 4,320-case pilot size")
    counts = Counter()
    selected = []
    for row in sorted(enumerate_native_rows(), key=lambda row: row["case_id"]):
        if counts[row["city"]] < count // 6:
            counts[row["city"]] += 1
            selected.append(row)
        if len(selected) == count:
            break
    return write_native_selection(destination, selected, {}, algorithm="native-retention-preflight-v1")


def allocated(path):
    if not path.exists():
        return 0
    return 1024 * int(subprocess.check_output(("du", "-sk", str(path)), text=True).split()[0])


def record_usage(paths):
    count = compressed = logical = allocated_bytes = 0
    for path in paths:
        info = path.stat()
        count += 1
        compressed += path.suffix == ".gz"
        logical += info.st_size
        allocated_bytes += info.st_blocks * 512
    return dict(count=count, compressed=compressed, logical_bytes=logical, allocated_bytes=allocated_bytes)


def sample(batch, root):
    manifest = read_manifest(batch)
    verification = verify_batch(batch)
    summary = json.loads((batch / "batch_summary.json").read_text())
    count = verification["indexed_records"]
    if not verification["complete"] or not count or summary["failed"] or summary["cached_cases"]:
        raise ValueError(f"Preflight requires a verified, fresh, successful batch: {batch}")
    results = {}
    simulation_paths = []
    peak_raw = 0
    for row in iter_records(batch, manifest):
        result_path = Path(row["result_path"])
        result = read_json(result_path)
        simulation_paths.append(result_path)
        values = {field: row[field] for metric in VARIABLES
                  for field in (metric, f"{metric.removesuffix('_j')}_kwh")}
        results[row["case_id"]] = dict(values, model_sha256=result["model_sha256"],
                                       input_signature=row["input_signature"])
        if verification["verification_mode"] == "full_raw_artifacts":
            peak_raw = max(peak_raw, allocated(Path(row["output_directory"]))
                           + allocated(Path(row["generated_input"]).parent))
    total = allocated(root)
    fixed = sum(allocated(batch / name) for name in ("catalog_snapshot.json", "mapping_snapshot.json",
                "assumptions_snapshot.json", "submission.json", "pilot_spec.json", "experiment.json",
                "batch_manifest.json", "batch_summary.json", "progress.json"))
    views = sum(allocated(batch / f"batch_results.{kind}") for kind in ("csv", "parquet"))
    indexed = batch / "records"
    return results, dict(count=count, verification_mode=verification["verification_mode"], allocated_bytes=total,
                         simulation_records=record_usage(simulation_paths),
                         indexed_records=record_usage(chain(indexed.glob("*.json"), indexed.glob("*.json.gz"))),
                         fixed_bytes=fixed, case_bytes=(total - fixed) / count, export_bytes_per_case=views / count,
                         peak_raw_and_generated_bytes=peak_raw, paths=sum(1 for _ in root.rglob("*")),
                         wall_throughput=summary["new_successful_simulations_per_minute"],
                         effective_energyplus_concurrency=summary["effective_energyplus_concurrency"],
                         workers=summary["max_workers"], cleanup_worker_seconds=summary[
                             "stage_timings_worker_seconds"].get("compact_cleanup_seconds", 0))


def slurm_performance(job, log, summary):
    seconds = 0.0
    if job:
        # Select the top-level job row so batch and extern steps are counted once.
        accounting = subprocess.check_output(
            ("sacct", "-n", "-P", "-j", job, "-o", "JobIDRaw,TotalCPU,CPUTimeRAW,State,ExitCode"), text=True)
        accounting_rows = [line.split("|") for line in accounting.splitlines() if line.split("|")[0] == job]
        if len(accounting_rows) != 1:
            raise ValueError(f"Expected one Slurm accounting row for {job}")
        _, total_cpu, cpu_time, state, exit_code = accounting_rows[0]
        if state != "COMPLETED" or exit_code != "0:0":
            raise ValueError(f"Slurm trial {job} did not complete successfully")
        days, separator, clock = total_cpu.partition("-")
        if separator:
            seconds = 86400 * int(days)
        else:
            clock = days
        for value, factor in zip(reversed(clock.split(":")), (1, 60, 3600), strict=False):
            seconds += factor * float(value)
        summary["slurm_cpu_efficiency"] = seconds / int(cpu_time)
    if log:
        rates = []
        for line in log.read_text().splitlines():
            if "phase=executing" not in line or " execution_recent_per_min=" not in line:
                continue
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            complete, total = map(int, fields["completed"].split("/"))
            recent = fields["execution_recent_per_min"]
            if 0.1 <= complete / total <= 0.9 and recent != "None":
                rates.append(float(recent))
        summary["steady_throughput_samples"] = len(rates)
        summary["steady_throughput"] = statistics.median(rates) if rates else None


def compare(args):
    full, full_summary = sample(args.full_batch, args.full_root)
    compact, compact_summary = sample(args.compact_batch, args.compact_root)
    if (full_summary["verification_mode"] != "full_raw_artifacts"
            or compact_summary["verification_mode"] != "compact_records"
            or full != compact):
        raise ValueError("Paired trials differ in case coverage, model hashes, signatures or annual outputs")
    slurm_performance(args.full_job, args.full_log, full_summary)
    slurm_performance(args.compact_job, args.compact_log, compact_summary)
    remaining = MATRIX_COUNT - ORIGINAL_COUNT
    case_bytes = compact_summary["case_bytes"]
    selection_per_case = allocated(args.compact_batch / "selected_cases.csv") / len(compact)
    log_per_case = allocated(args.compact_log) / len(compact) if args.compact_log else 1024
    final_exports = math.ceil((compact_summary["export_bytes_per_case"] + 1024) * MATRIX_COUNT)
    failures = math.ceil(0.01 * remaining) * full_summary["peak_raw_and_generated_bytes"]
    # Allow two missed 30-second polls and their command timeouts, two active
    # worker pools, and a second export pair during recovery or replacement.
    drain = max(3_000_000_000, math.ceil(
        (72 + 800 * 70 / 60) * full_summary["peak_raw_and_generated_bytes"] + final_exports))
    subtotal = math.ceil((case_bytes + selection_per_case + log_per_case) * remaining
                         + 2 * compact_summary["fixed_bytes"] + final_exports + failures)
    projected = math.ceil(subtotal * 1.2) + drain
    report = dict(equivalent_cases=len(compact), full=full_summary, compact=compact_summary,
                  projected_bytes=projected, projected_bytes_per_additional_case=projected / remaining,
                  projected_paths=math.ceil(1.2 * compact_summary["paths"] / len(compact) * remaining),
                  budget_bytes=67_900_000_000, drain_allowance_bytes=drain, quota_stop_bytes=170_000_000_000 - drain,
                  storage_pass=projected <= 67_900_000_000)
    full_rate = full_summary.get("steady_throughput")
    compact_rate = compact_summary.get("steady_throughput")
    if full_rate and compact_rate and min(full_summary["steady_throughput_samples"],
                                          compact_summary["steady_throughput_samples"]) >= 3 and args.compact_job:
        report["performance_pass"] = (
            full_summary["workers"] == compact_summary["workers"] == 36
            and compact_rate >= max(390, 0.95 * full_rate)
            and compact_summary["slurm_cpu_efficiency"] >= 0.9
            and compact_summary["effective_energyplus_concurrency"] >= 0.95
        )
    else:
        report["performance_pass"] = None
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    selection = modes.add_parser("prepare")
    selection.add_argument("--count", type=int, default=720)
    selection.add_argument("--destination", type=Path, required=True)
    comparison = modes.add_parser("compare")
    for policy in ("full", "compact"):
        comparison.add_argument(f"--{policy}-batch", type=Path, required=True)
        comparison.add_argument(f"--{policy}-root", type=Path, required=True)
        comparison.add_argument(f"--{policy}-job")
        comparison.add_argument(f"--{policy}-log", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        print(json.dumps(prepare(args.destination, args.count), indent=2))
        return 0
    report = compare(args)
    print(json.dumps(report, indent=2))
    performance_ok = not args.compact_job or report["performance_pass"] is True
    return 0 if report["storage_pass"] and performance_ok else 1


if __name__ == "__main__":
    sys.exit(main())
