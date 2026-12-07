"""Verify residential batch indexes and rebuild their derived CSV/Parquet views."""

from contextlib import ExitStack
import csv
from itertools import chain
import json
import math
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.errors import StorageError, ThermalModelingError
from thermal_home_modeling.storage.residential_campaign import (
    CHUNK_ROWS, MANIFEST_VERSION, check_artifacts, export_records,
    frame_for_rows, iter_records, read_manifest,
)
from thermal_home_modeling.storage.residential_compact import read_compact_result, retention_policy
from thermal_home_modeling.storage.result_store import export_dataframe
from thermal_home_modeling.utilities.files import file_digest, fingerprint, write_json


def _records(directory: Path) -> tuple[dict, list[dict]]:
    try:
        manifest = json.loads((directory / "batch_manifest.json").read_text())
        if manifest.get("workflow") != "residential_v0":
            raise ValueError("not a residential batch")
        files = sorted((directory / "records").glob("*.json"))
        rows = []
        seen_indexes = set()
        for file in files:
            index = int(file.stem)
            if index in seen_indexes or index < 0 or index >= len(manifest["cases"]):
                raise ValueError(f"unexpected or duplicate record index: {file.name}")
            seen_indexes.add(index)
            row = json.loads(file.read_text())
            if row["batch_id"] != manifest["batch_id"] or row["input_signature"] != manifest["input_signatures"][index]:
                raise ValueError(f"record identity differs from manifest: {file.name}")
            for key, value in manifest["cases"][index].items():
                if row[key] != value:
                    raise ValueError(f"record input differs from saved case: {file.name}: {key}")
            rows.append(row)
        ids = [row["simulation_id"] for row in rows]
        signatures = [row["input_signature"] for row in rows]
        if len(ids) != len(set(ids)) or len(signatures) != len(set(signatures)):
            raise ValueError("duplicate simulation ID or input signature")
        return manifest, rows
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StorageError(f"Invalid residential batch records: {exc}") from exc


def _equal(left, right) -> bool:
    if pd.isna(left) and pd.isna(right):
        return True
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
        return math.isclose(float(left), float(right), rel_tol=1e-12, abs_tol=1e-12)
    return left == right


def _compare(label: str, actual: pd.DataFrame, expected: pd.DataFrame, errors: list[str]) -> None:
    if len(actual) != len(expected):
        errors.append(f"{label}: {len(actual)} rows; expected {len(expected)}")
        return
    if set(actual.columns) != set(expected.columns):
        errors.append(f"{label}: columns differ from indexed records")
        return
    if actual.simulation_id.duplicated().any() or set(actual.simulation_id) != set(expected.simulation_id):
        errors.append(f"{label}: simulation IDs are missing or duplicated")
        return
    actual = actual.set_index("simulation_id")
    expected = expected.set_index("simulation_id")
    for simulation_id, row in expected.iterrows():
        for column, value in row.items():
            if not _equal(actual.at[simulation_id, column], value):
                errors.append(f"{label}: {simulation_id} {column} differs from indexed record")
                return


def verify_batch(batch: Path) -> dict:
    """Check saved cases, indexes, exports, and successful raw artifacts."""
    directory = Path(batch).expanduser().resolve()
    manifest = read_manifest(directory)
    if manifest.get("schema_version") == MANIFEST_VERSION:
        return _verify_current(directory, manifest)
    if retention_policy(manifest) != "full":
        raise StorageError("Compact retention requires an indexed batch manifest")
    manifest, rows = _records(directory)
    errors = []
    if manifest.get("results") != rows:
        errors.append("batch manifest results differ from indexed records")
    if len(rows) != len(manifest["cases"]):
        errors.append(f"{len(rows)} indexed records for {len(manifest['cases'])} cases")
    if len(manifest["input_signatures"]) != len(manifest["cases"]) or len(set(manifest["input_signatures"])) != len(manifest["cases"]):
        errors.append("manifest input signatures are missing or duplicated")
    expected = frame_for_rows(rows)
    for label, path, reader in (("CSV", directory / "batch_results.csv", pd.read_csv),
                                ("Parquet", directory / "batch_results.parquet", pd.read_parquet)):
        if not path.is_file():
            errors.append(f"{label} export is missing")
            continue
        try:
            _compare(label, reader(path), expected, errors)
        except Exception as exc:
            errors.append(f"{label} export cannot be read: {exc}")
    failed = [row["simulation_id"] for row in rows if not row["success"]]
    if failed:
        errors.append(f"{len(failed)} simulations failed")
    for row in rows:
        _verify_raw(row, errors)
    return {"batch": str(directory), "verification_mode": "full_raw_artifacts",
            "expected_cases": len(manifest["cases"]), "indexed_records": len(rows),
            "failed_simulations": failed, "complete": not errors, "errors": errors}


def _verify_raw(row, errors):
    if not row["success"]:
        return
    try:
        model, raw, result_path = (Path(row[key]) for key in ("generated_input", "output_directory", "result_path"))
        result = json.loads(result_path.read_text())
        if (result["simulation_id"] != row["simulation_id"] or result["input_signature"] != row["input_signature"]
                or not result["success"] or result["inputs"] != {key: row[key] for key in result["inputs"]}):
            raise ValueError("result identity or inputs differ")
        from thermal_home_modeling.experiments.residential import case_outputs
        run_manifest = json.loads((model.parent/'run_manifest.json').read_text())
        if fingerprint(run_manifest['effective_inputs']) != result['input_signature']:
            raise ValueError('effective input signature differs')
        if file_digest(Path(result['inputs']['weather_file'])) != run_manifest['effective_inputs']['weather_sha256']:
            raise ValueError('weather checksum differs')
        if result['inputs'].get('model_kind') == 'v37':
            from thermal_home_modeling.models.residential import ResidentialInput
            from thermal_home_modeling.energyplus.residential_model import generate_residential_model
            expected_model = generate_residential_model(ResidentialInput(**result['inputs']), {}, {}, {}, result['energyplus_version'])
            if expected_model != model.read_text():
                raise ValueError('generated model differs from resolved configuration')
        if case_outputs(raw,model) != result['outputs']:
            raise ValueError('raw SQL metrics differ from result')
        for field, output in result['outputs'].items():
            if not math.isclose(float(row[field]),float(output['value']),rel_tol=1e-12,abs_tol=1e-12):
                raise ValueError('indexed metric differs from raw result')
        if file_digest(model) != result["model_sha256"] or file_digest(raw / "eplusout.sql") != result["sql_sha256"]:
            raise ValueError("model or SQL checksum differs")
        if not (raw / "eplusout.end").is_file() or not (raw / "eplusout.err").is_file():
            raise ValueError("EnergyPlus completion files are missing")
        if EnergyPlusRunner._check_completion(raw, result["return_code"])[0]:
            raise ValueError("EnergyPlus completion check failed")
        return result, run_manifest["effective_inputs"]
    except (OSError, ValueError, KeyError, TypeError, ThermalModelingError) as exc:
        errors.append(f"{row['simulation_id']}: raw artifact traceability failed: {exc}")


def _verify_compact(row, manifest, weather_hashes):
    from thermal_home_modeling.experiments.residential import residential_index_row

    path = Path(row["result_path"])
    result = read_compact_result(path, row["input_signature"])
    effective = result["effective_inputs"]
    engine = manifest["energyplus"]
    city_id = row["city_id"]
    if (any(effective[key] != value for key, value in manifest["native_provenance"].items())
            or effective["energyplus_version"] != engine["version"]
            or effective["executable_sha256"] != engine["executable_sha256"]
            or effective["weather_sha256"] != weather_hashes[city_id]
            or result["catalog_revision"] != manifest["catalog_revision"]):
        raise ValueError("Compact provenance differs from the batch")
    expected = residential_index_row(manifest["batch_id"], dict(result, cached=row["cached"]))
    actual = row.copy()
    stages = json.loads(actual.pop("stage_timings_json"))
    persistence = stages.pop("simulation_record_persistence_seconds", None)
    if persistence is not None and (type(persistence) not in (float, int)
                                    or not math.isfinite(persistence) or persistence < 0):
        raise ValueError("Invalid compact persistence timing")
    if stages != json.loads(expected.pop("stage_timings_json")) or actual != expected:
        raise ValueError("Compact result differs from indexed record")
    return result, effective


def _compact_weather_hashes(directory, manifest):
    if "case_plan_sha256" not in manifest:
        return {}
    config = json.loads((directory / "assumptions_snapshot.json").read_text())["v37"]
    if fingerprint(config) != manifest["native_provenance"]["catalog"]:
        raise StorageError("Compact native catalog differs from the batch snapshot")
    return {city.lower().replace(" ", "_"): digest for city, digest in config["weather_sha256"].items()}


def _matches_export(row, actual, *, csv_text=False, exact=False):
    for column, actual_value in actual.items():
        value = row.get(column)
        if csv_text:
            if value is None:
                if actual_value != "":
                    return False
                continue
            if isinstance(value, (float, int)) and not isinstance(value, bool):
                try:
                    actual_value = float(actual_value)
                except (TypeError, ValueError):
                    return False
            elif isinstance(value, bool):
                actual_value = {"True": True, "False": False}.get(actual_value)
                if actual_value is None:
                    return False
        matches = value == actual_value if exact else _equal(value, actual_value)
        if not matches:
            return False
    return not (row.keys() - actual.keys())


def _verify_current(directory, manifest, *, on_verified=None):
    check_artifacts(directory, manifest)
    errors = []
    failed = []
    count = 0
    compact = retention_policy(manifest) == "compact"
    expected = manifest.get("plan_count", manifest["requested_cases"])
    weather_hashes = _compact_weather_hashes(directory, manifest) if compact else {}
    if "case_plan_sha256" not in manifest:
        errors.append("Effective case preparation did not finish")
    with ExitStack() as stack:
        exports = {}
        for name in ("CSV", "Parquet"):
            path = directory / ("batch_results." + name.lower())
            if not path.is_file():
                errors.append(f"{name} export is missing")
                continue
            try:
                if name == "CSV":
                    exports[name] = csv.DictReader(stack.enter_context(path.open(newline="", encoding="utf-8")))
                else:
                    parquet = stack.enter_context(pq.ParquetFile(path))
                    exports[name] = chain.from_iterable(
                        batch.to_pylist() for batch in parquet.iter_batches(batch_size=CHUNK_ROWS)
                    )
            except (OSError, ValueError, TypeError) as exc:
                errors.append(f"{name} export cannot be read: {exc}")
        observed_columns = set()
        export_columns = {}
        export_errors = set()
        for row in iter_records(directory, manifest, validate_submission=True):
            count += 1
            observed_columns.update(row)
            for name, reader in exports.items():
                if name in export_errors:
                    continue
                try:
                    actual = next(reader, None)
                    if actual is not None:
                        export_columns[name] = set(actual)
                    if actual is None or not _matches_export(row, actual, csv_text=name == "CSV", exact=compact):
                        errors.append(f"{name}: differs from ordered record {count} ({row['simulation_id']})")
                        export_errors.add(name)
                except (OSError, ValueError, TypeError, csv.Error) as exc:
                    errors.append(f"{name} export cannot be read: {exc}")
                    export_errors.add(name)
            if not row["success"]:
                failed.append(row["simulation_id"])
                continue
            if compact:
                try:
                    verified = _verify_compact(row, manifest, weather_hashes)
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    errors.append(f"{row['simulation_id']}: compact record verification failed: {exc}")
                    continue
            else:
                verified = _verify_raw(row, errors)
            if verified and on_verified:
                on_verified(row, *verified)
        for name, reader in exports.items():
            if name in export_errors:
                continue
            try:
                if next(reader, None) is not None:
                    errors.append(f"{name}: contains extra rows")
                if count and export_columns.get(name) != observed_columns:
                    errors.append(f"{name}: columns differ from indexed records")
            except (OSError, ValueError, TypeError, csv.Error) as exc:
                errors.append(f"{name} export cannot be read: {exc}")
    if count != expected:
        errors.append(f"{count} indexed records for {expected} cases")
    if failed:
        errors.append(f"{len(failed)} simulations failed")
    return {"batch": str(directory), "verification_mode": "compact_records" if compact else "full_raw_artifacts",
            "expected_cases": expected, "indexed_records": count,
            "failed_simulations": failed, "complete": not errors, "errors": errors}


def recover_exports(batch: Path) -> dict:
    """Explicitly rebuild both derived exports after the original writer has stopped."""
    directory = Path(batch).expanduser().resolve()
    manifest = read_manifest(directory)
    if manifest.get("schema_version") == MANIFEST_VERSION:
        check_artifacts(directory, manifest)
        if retention_policy(manifest) == "compact":
            weather_hashes = _compact_weather_hashes(directory, manifest)
            for row in iter_records(directory, manifest, validate_submission=True):
                if row["success"]:
                    try:
                        _verify_compact(row, manifest, weather_hashes)
                    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                        raise StorageError(f"Could not verify compact result {row['simulation_id']}: {exc}") from exc
        if export_records(directory, manifest) is None:
            raise StorageError("No indexed records to recover")
        return _verify_current(directory, manifest)
    manifest, rows = _records(directory)
    if not rows:
        raise StorageError("No indexed records to recover")
    export_dataframe(frame_for_rows(rows), directory, stem="batch_results")
    manifest["results"] = rows
    write_json(directory / "batch_manifest.json", manifest)
    return verify_batch(directory)
