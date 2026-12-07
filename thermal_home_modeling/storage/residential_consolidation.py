"""Consolidate verified v3.7 main-study batches into one research dataset."""

import csv
import json
import math
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from thermal_home_modeling.energyplus.residential_native import VARIABLES
from thermal_home_modeling.errors import StorageError
from thermal_home_modeling.experiments import residential_native_design as design
from thermal_home_modeling.storage.residential_campaign import CHUNK_ROWS, MANIFEST_VERSION, read_manifest
from thermal_home_modeling.storage.residential_compact import retention_policy
from thermal_home_modeling.storage.residential_integrity import _verify_current
from thermal_home_modeling.utilities.files import atomic_destination, atomic_directory, file_digest, write_json


SOURCE_FIELDS = {
    **dict.fromkeys(("batch_id", "simulation_id", "case_id", "city_id", "weather_file", "house_id", "wall_id",
                     "model_kind", "window_id", "resolved_parameters", "city"), pa.string()),
    **dict.fromkeys(("attic_r_ip", "orientation_deg", "wwr_percent"), pa.float64()),
    "climate_zone": pa.int64(), "success": pa.bool_(), "cached": pa.bool_(), "status": pa.string(),
    "runtime_seconds": pa.float64(), "original_runtime_seconds": pa.float64(), "warning_count": pa.int64(),
    **dict.fromkeys(("warnings_json", "error_type", "error_message", "input_signature", "catalog_revision",
                     "generated_input", "output_directory", "result_path", "energyplus_version",
                     "stage_timings_json"), pa.string()),
}
for metric in VARIABLES:
    SOURCE_FIELDS.update({metric: pa.float64(), f"{metric}_units": pa.string(),
                          f"{metric}_frequency": pa.string(), f"{metric.removesuffix('_j')}_kwh": pa.float64()})
PROVENANCE_FIELDS = ("artifact_retention", "model_sha256", "sql_sha256", "weather_sha256", "native_catalog_sha256",
                     "generator_revision", "generator_sha256", "parser_configuration", "executable_sha256")
SCHEMA = pa.schema(list(SOURCE_FIELDS.items()) + [(field, pa.string()) for field in PROVENANCE_FIELDS])


def _validate_case(row, expected, spec):
    if expected is None:
        raise StorageError(f"Case outside the native matrix: {row['case_id']}")
    if (row["model_kind"] != "v37" or row["city_id"] != expected["city"].lower().replace(" ", "_")
            or any(row[key] != expected[field] for key, field in (
                ("house_id", "house"), ("wall_id", "wall"), ("window_id", "window"),
                ("wwr_percent", "wwr"), ("orientation_deg", "orient"), ("attic_r_ip", "attic")))):
        raise StorageError(f"Scientific factors differ for {row['case_id']}")
    parameters = row["resolved_parameters"]
    if parameters and json.loads(parameters) not in ({}, design.resolved_main_parameters(expected, spec)):
        raise StorageError(f"Resolved parameters differ for {row['case_id']}")


def _validate_science(row, result):
    if set(row) != SOURCE_FIELDS.keys():
        raise StorageError(f"Incompatible native dataset columns in {row['batch_id']}")
    if (row["success"] is not True or type(row["cached"]) is not bool
            or row["status"] != ("Cached" if row["cached"] else "Complete")
            or row["error_type"] is not None or row["error_message"] is not None
            or row["energyplus_version"] != result["energyplus_version"]):
        raise StorageError(f"Invalid successful status or engine version for {row['case_id']}")
    if result["outputs"].keys() != VARIABLES.keys():
        raise StorageError(f"Unexpected native outputs for {row['case_id']}")
    for metric, output in result["outputs"].items():
        value = output["value"]
        if (type(value) not in (int, float) or not math.isfinite(value)
                or row[metric] != value or row[f"{metric}_units"] != "J" or output["units"] != "J"
                or row[f"{metric}_frequency"] != "Run Period" or output["frequency"] != "Run Period"
                or row[f"{metric.removesuffix('_j')}_kwh"] != value / 3_600_000):
            raise StorageError(f"Incompatible annual output {metric} for {row['case_id']}")


def consolidate_native_batches(original_batch, shard_batches, destination):
    """Verify each source, then publish both views of its complete, unique union."""
    batches = [Path(batch).expanduser().resolve() for batch in (original_batch, *shard_batches)]
    if len(batches) < 3 or len(set(batches)) != len(batches):
        raise StorageError("Provide the original batch and at least two distinct shard batches")
    matrix = design.main_research_matrix()
    spec, original = design.read_original_selection(batches[0] / "selected_cases.csv", matrix)
    seen_cases, seen_signatures, seen_runs = set(), set(), set()
    provenance = None
    weather_by_city = {}
    reports = []
    buffer = []
    destination = Path(destination).expanduser().resolve()
    with atomic_directory(destination) as staging:
        csv_path, parquet_path = staging / "batch_results.csv", staging / "batch_results.parquet"
        with atomic_destination(csv_path) as csv_temp, atomic_destination(parquet_path) as parquet_temp, \
                csv_temp.open("w", newline="", encoding="utf-8") as csv_file, pq.ParquetWriter(parquet_temp, SCHEMA) as parquet:
            writer = csv.DictWriter(csv_file, fieldnames=SCHEMA.names, lineterminator="\n")
            writer.writeheader()

            def flush():
                if buffer:
                    parquet.write_table(pa.Table.from_pylist(buffer, schema=SCHEMA))
                    writer.writerows(buffer)
                    buffer.clear()

            def collect(row, result, effective):
                nonlocal provenance
                _validate_science(row, result)
                case_id = row["case_id"]
                _validate_case(row, matrix.get(case_id), spec)
                if (case_id in original) != is_original:
                    raise StorageError(f"Case {case_id} belongs to a different selection")
                if (case_id in seen_cases or row["input_signature"] in seen_signatures
                        or row["simulation_id"] in seen_runs):
                    raise StorageError(f"Duplicate configuration, signature or simulation: {case_id}")
                engine = manifest["energyplus"]
                if (result["inputs"] != effective["configuration"] or result["energyplus_version"] != engine["version"]
                        or effective["executable_sha256"] != engine["executable_sha256"]
                        or row["catalog_revision"] != result["catalog_revision"]
                        or result["catalog_revision"] != manifest["catalog_revision"]):
                    raise StorageError(f"Result differs from batch provenance: {case_id}")
                common = {key: effective[key] for key in (
                    "generator_revision", "generator_sha256", "parser_configuration", "executable_sha256")}
                common.update(native_catalog_sha256=effective["catalog"], energyplus_version=engine["version"],
                              catalog_revision=result["catalog_revision"])
                if provenance is None:
                    provenance = common
                if provenance != common:
                    raise StorageError(f"Inconsistent model provenance for {case_id}")
                weather = effective["weather_sha256"]
                city = row["city_id"]
                city_name = matrix[case_id]["city"]
                if (weather != design.approved_weather_sha256(city_name)
                        or weather_by_city.setdefault(city, weather) != weather):
                    raise StorageError(f"Inconsistent approved weather for {city}")
                seen_cases.add(case_id)
                seen_signatures.add(row["input_signature"])
                seen_runs.add(row["simulation_id"])
                buffer.append(dict(row, artifact_retention=retention, model_sha256=result["model_sha256"],
                                   sql_sha256=result["sql_sha256"], weather_sha256=weather,
                                   **{key: common[key] for key in PROVENANCE_FIELDS if key in common}))
                if len(buffer) == CHUNK_ROWS:
                    flush()

            for index, directory in enumerate(batches):
                is_original = index == 0
                manifest = read_manifest(directory)
                retention = retention_policy(manifest)
                if manifest.get("schema_version") != MANIFEST_VERSION or (is_original and retention != "full"):
                    raise StorageError(f"Expected an indexed native batch with the original in full retention: {directory}")
                report = _verify_current(directory, manifest, on_verified=collect)
                if not report["complete"]:
                    raise StorageError(f"Batch verification failed for {directory}: {'; '.join(report['errors'][:5])}")
                if is_original and report["indexed_records"] != len(original):
                    raise StorageError("Source batch does not contain the full original selection")
                reports.append(dict(batch_id=manifest["batch_id"], directory=str(directory),
                                    git=manifest.get("git"), verification_mode=report["verification_mode"],
                                    count=report["indexed_records"],
                                    selection_sha256=file_digest(directory / "selected_cases.csv")))
            if len(seen_cases) != len(matrix):
                raise StorageError(f"Campaign coverage is incomplete: {len(seen_cases):,} of {len(matrix):,} cases")
            flush()
        report = dict(count=len(seen_cases), complete=True, unique=True, sources=reports,
                      provenance=provenance, weather_sha256_by_city=weather_by_city,
                      csv_sha256=file_digest(csv_path), parquet_sha256=file_digest(parquet_path))
        write_json(staging / "consolidation.json", report, durable=True)
    return report
