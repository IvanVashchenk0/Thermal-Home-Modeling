"""Immutable residential plans, verified record iteration, and bounded exports."""
from itertools import islice
import hashlib
import json
import os

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from thermal_home_modeling.errors import StorageError
from thermal_home_modeling.storage.residential_submission import iter_submission
from thermal_home_modeling.utilities.files import atomic_destination, file_digest, fingerprint, read_json, write_json

NUMERIC_COLUMNS = ("heating_load_j", "cooling_load_j", "runtime_seconds", "original_runtime_seconds")
CHUNK_ROWS = 4096
MANIFEST_VERSION = 2


def write_plan(directory, plans, *, expected_signatures=None):
    path = directory / "case_plan.jsonl"
    digest = hashlib.sha256()
    signatures = []
    with atomic_destination(path) as temporary, temporary.open("wb") as handle:
        for ordinal, plan in enumerate(plans):
            signature = plan["signature"]
            if expected_signatures is not None and (
                ordinal >= len(expected_signatures) or signature != expected_signatures[ordinal]
            ):
                raise StorageError("Effective inputs changed after submission (engine, weather or generator); create a new reviewed experiment")
            line = json.dumps(dict(ordinal=ordinal, submitted_index=plan["submitted_index"],
                                   case=plan["case"].to_dict(), input_signature=signature),
                              separators=(",", ":"), allow_nan=False).encode() + b"\n"
            handle.write(line)
            digest.update(line)
            signatures.append(signature)
        if expected_signatures is not None and len(signatures) != len(expected_signatures):
            raise StorageError("Effective inputs changed after submission (case count)")
        if not signatures:
            raise StorageError("A batch needs at least one valid case")
        signatures.sort()
        if any(left == right for left, right in zip(signatures, islice(signatures, 1, None))):
            raise StorageError("Duplicate effective input signature in campaign plan")
    case_set = hashlib.sha256()
    case_set.update(b"[")
    for index, signature in enumerate(signatures):
        if index:
            case_set.update(b",")
        case_set.update(json.dumps(signature).encode())
    case_set.update(b"]")
    return dict(plan_count=len(signatures), case_plan_sha256=digest.hexdigest(),
                case_set_signature=case_set.hexdigest())


def read_manifest(directory):
    try:
        manifest = json.loads((directory / "batch_manifest.json").read_text())
        if manifest.get("workflow") != "residential_v0":
            raise ValueError("not a residential batch")
        version = manifest.get("schema_version", 1)
        if type(version) is not int or version not in (1, MANIFEST_VERSION):
            raise ValueError("unsupported residential manifest version")
        return manifest
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise StorageError(f"Invalid residential batch manifest: {exc}") from exc


def check_artifacts(directory, manifest):
    try:
        for name, digest in manifest["artifact_sha256"].items():
            if file_digest(directory / name) != digest:
                raise ValueError(f"artifact checksum differs: {name}")
        if manifest.get("case_plan_sha256") and (
            file_digest(directory / "case_plan.jsonl") != manifest["case_plan_sha256"]
        ):
            raise ValueError("case plan checksum differs")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise StorageError(f"Invalid residential campaign artifacts: {exc}") from exc


def iter_plan(directory, manifest, *, validate_submission=False):
    if "case_plan_sha256" not in manifest:
        return
    sources = iter_submission(directory) if validate_submission else None
    source_index = -1
    signatures = set() if validate_submission else None
    count = 0
    try:
        with (directory / "case_plan.jsonl").open(encoding="utf-8") as handle:
            for ordinal, line in enumerate(handle):
                plan = json.loads(line)
                if plan["ordinal"] != ordinal:
                    raise ValueError(f"unexpected or duplicate plan ordinal {plan['ordinal']}")
                if sources is not None:
                    submitted_index = plan["submitted_index"]
                    if submitted_index <= source_index:
                        raise ValueError(f"submission ordering differs at plan ordinal {ordinal}")
                    while source_index < submitted_index:
                        original = next(sources).to_dict()
                        source_index += 1
                    case = plan["case"]
                    if original != case and "model_kind" not in original:
                        original["orientation_deg"] %= 180
                    if original != case:
                        raise ValueError(f"ordered submitted configuration differs at plan ordinal {ordinal}")
                    signature = plan["input_signature"]
                    if signature in signatures:
                        raise ValueError(f"duplicate input signature at ordinal {ordinal}")
                    signatures.add(signature)
                count += 1
                yield plan
        if count != manifest["plan_count"]:
            raise ValueError(f"plan count differs: {count} rows")
        if sources is not None:
            for _ in sources:
                pass
    except (OSError, ValueError, TypeError, KeyError, StopIteration) as exc:
        raise StorageError(f"Invalid residential case plan: {exc}") from exc


def write_record(directory, ordinal, row, *, durable=False, compress=False):
    suffix = ".json.gz" if compress else ".json"
    path = directory / "records" / f"{ordinal:08d}{suffix}"
    write_json(path, dict(row, record_sha256=fingerprint(row)), compact=True, sort_keys=False, durable=durable)


def iter_records(directory, manifest, *, validate_submission=False):
    records = directory / "records"
    total = manifest.get("plan_count", 0)
    try:
        formats = bytearray(total)
        compact = manifest.get("retention") == "compact"
        if records.exists():
            with os.scandir(records) as entries:
                for entry in entries:
                    compressed = compact and entry.name.endswith(".json.gz")
                    suffix = ".json.gz" if compressed else ".json"
                    if entry.name.endswith(suffix):
                        index = int(entry.name.removesuffix(suffix))
                        if not 0 <= index < total or entry.name != f"{index:08d}{suffix}" or formats[index]:
                            raise ValueError(f"unexpected or duplicate record index: {entry.name}")
                        formats[index] = 2 if compressed else 1
        ids = set()
        for plan in iter_plan(directory, manifest, validate_submission=validate_submission):
            ordinal = plan["ordinal"]
            suffix = ".json.gz" if ordinal < total and formats[ordinal] == 2 else ".json"
            path = records / f"{ordinal:08d}{suffix}"
            try:
                row = read_json(path)
            except FileNotFoundError:
                continue
            digest = row.pop("record_sha256")
            if fingerprint(row) != digest:
                raise ValueError(f"record checksum differs: {path.name}")
            if row["batch_id"] != manifest["batch_id"] or row["input_signature"] != plan["input_signature"]:
                raise ValueError(f"record identity differs from case plan: {path.name}")
            if any(row[key] != value for key, value in plan["case"].items()):
                raise ValueError(f"record input differs from saved case: {path.name}")
            if row["simulation_id"] in ids:
                raise ValueError("duplicate simulation ID")
            ids.add(row["simulation_id"])
            yield row
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise StorageError(f"Invalid residential batch records: {exc}") from exc


def frame_for_rows(rows, columns=None):
    frame = pd.DataFrame(rows, columns=columns)
    for field in NUMERIC_COLUMNS:
        if field in frame:
            frame[field] = frame[field].astype("Float64")
    return frame


def _export_layout(rows, *, check=None):
    examples = {}
    observed = {}
    count = 0
    for row in rows:
        count += 1
        if check and count % CHUNK_ROWS == 0:
            check()
        for name, value in row.items():
            observed[name] = observed.get(name, 0) + 1
            examples.setdefault(name, {})[type(value)] = value
    series = {}
    for name, values in examples.items():
        samples = list(values.values())
        if observed[name] < count and type(None) not in values:
            samples.append(None)
        # Construct the pandas types from representative scalars. This preserves
        # the existing inference for nullable integers and all-null columns.
        dtype = "Float64" if name in NUMERIC_COLUMNS else pd.Series(samples).dtype
        if all(value is None for value in samples) and name not in NUMERIC_COLUMNS:
            dtype = "object"
        series[name] = pd.Series(samples, dtype=dtype)
    dtypes = {name: column.dtype for name, column in series.items()}
    fields = []
    for name, column in series.items():
        fields.append(pa.field(name, pa.Array.from_pandas(column).type))
    schema = pa.schema(fields)
    if series:
        # Arrow's metadata records pandas nullable numeric types. Build it from a
        # single row with a valid scalar for each non-nullable numeric column.
        typed = pd.DataFrame({name: pd.Series([column.iloc[0]], dtype=column.dtype)
                              for name, column in series.items()})
        schema = pa.Table.from_pandas(typed, schema=schema, preserve_index=False).schema
    return count, list(examples), dtypes, schema


def export_records(directory, manifest, *, expected_count=None, check=None):
    """Generate both research views with bounded buffers from committed records."""
    count, columns, dtypes, schema = _export_layout(iter_records(directory, manifest), check=check)
    if expected_count is not None and count != expected_count:
        raise StorageError(f"Expected {expected_count} batch records for export; found {count}")
    if not count:
        return None
    csv_path, parquet_path = directory / "batch_results.csv", directory / "batch_results.parquet"
    try:
        rows = iter_records(directory, manifest)
        with atomic_destination(csv_path) as csv_temporary, atomic_destination(parquet_path) as parquet_temporary:
            with csv_temporary.open("w", encoding="utf-8", newline="") as csv_file, pq.ParquetWriter(parquet_temporary, schema) as parquet:
                written = 0
                while chunk := list(islice(rows, CHUNK_ROWS)):
                    if check:
                        check()
                    # Construct columns directly so an all-null chunk uses the
                    # dtype established by the entire campaign.
                    frame = pd.DataFrame({name: pd.Series([row.get(name) for row in chunk], dtype=dtypes[name])
                                          for name in columns})
                    frame.to_csv(csv_file, index=False, header=written == 0)
                    parquet.write_table(pa.Table.from_pandas(frame, schema=schema, preserve_index=False))
                    written += len(chunk)
                if written != count:
                    raise StorageError("Batch records changed during dataset export")
            if check:
                check()
    except (OSError, ValueError, TypeError) as exc:
        raise StorageError(f"Dataset export failed; JSON checkpoints remain available: {exc}") from exc
    return csv_path, parquet_path
