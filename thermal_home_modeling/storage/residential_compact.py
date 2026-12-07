"""Durable native v3.7 result records and cleanup of their transient files."""

import math
from pathlib import Path
import re
import shutil

from thermal_home_modeling.energyplus.residential_native import VARIABLES
from thermal_home_modeling.utilities.files import fingerprint, read_json, sync_directory, write_json

RESULT_NAMES = ("result.json.gz", "result.json")


def retention_policy(manifest):
    policy = manifest.get("retention", "full")
    if policy not in ("full", "compact"):
        raise ValueError("Unknown residential retention policy")
    return policy


def write_compact_result(path, result):
    write_json(path, dict(result, record_sha256=fingerprint(result)), compact=True, durable=True)


def validate_compact_result(path, record, signature):
    """Validate the commitment, scientific schema and effective input identity."""
    result = record.copy()
    if result.pop("record_sha256", None) != fingerprint(result):
        raise ValueError("Compact result checksum differs")
    if (result.get("compact_record_version") != 1 or result["success"] is not True
            or result["cached"] is not False or result["input_signature"] != signature
            or result["inputs"]["model_kind"] != "v37" or result["return_code"] != 0):
        raise ValueError("Compact result identity or status differs")
    simulation_id = result["simulation_id"]
    if not re.fullmatch(r"res_[0-9a-f]{32}", simulation_id) or path.parent.name != simulation_id:
        raise ValueError("Invalid compact simulation ID")
    if path.name not in RESULT_NAMES or Path(result["result_path"]) != path:
        raise ValueError("Compact result path differs")
    effective = result["effective_inputs"]
    if (effective["configuration"] != result["inputs"] or fingerprint(effective) != signature
            or effective["energyplus_version"] != result["energyplus_version"]):
        raise ValueError("Compact effective input signature differs")
    for digest in (result["model_sha256"], result["sql_sha256"], effective["weather_sha256"],
                   effective["catalog"], effective["generator_sha256"], effective["executable_sha256"]):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid compact provenance hash")
    execution = result["execution"]
    if (execution["success"] is not True or execution["return_code"] != 0
            or execution["runtime_seconds"] != result["energyplus_runtime_seconds"]):
        raise ValueError("Compact execution did not pass completion checks")
    if not isinstance(result["warnings"], list) or not all(isinstance(w, str) for w in result["warnings"]):
        raise ValueError("Invalid compact warning list")
    outputs = result["outputs"]
    if outputs.keys() != VARIABLES.keys():
        raise ValueError("Compact annual metric fields differ")
    for output in outputs.values():
        value = output["value"]
        if (output["units"] != "J" or output["frequency"] != "Run Period"
                or type(value) not in (float, int) or not math.isfinite(value)):
            raise ValueError("Invalid compact annual metric")
    return result


def read_compact_result(path, signature):
    return validate_compact_result(path, read_json(path), signature)


def prune_compact_artifacts(paths, result):
    """Remove only the artifacts belonging to this attempt, after both commits."""
    simulation_id = result["simulation_id"]
    if not re.fullmatch(r"res_[0-9a-f]{32}", simulation_id):
        raise ValueError("Invalid compact simulation ID")
    directory = paths.output / simulation_id
    generated = paths.input / "generated" / simulation_id
    raw = directory / "energyplus"
    result_path = Path(result["result_path"])
    if (result_path.parent != directory or result_path.name not in RESULT_NAMES
            or Path(result["generated_input"]) != generated / "model.idf"
            or Path(result["output_directory"]) != raw):
        raise ValueError("Compact artifact paths do not match the attempt roots")
    for path in (directory, generated.parent, generated, raw):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink in compact attempt: {path}")
    execution = directory / "execution.json"
    targets = [path for path in (raw, generated) if path.exists()]
    if not targets and not execution.exists():
        return
    if result["cached"]:
        # An interrupted attempt may have just replaced its result file.
        sync_directory(directory)
        sync_directory(paths.output)

    def missing_ok(_function, _path, exc_info):
        if not isinstance(exc_info[1], FileNotFoundError):
            raise exc_info[1]

    for path in targets:
        shutil.rmtree(path, onerror=missing_ok)
    execution.unlink(missing_ok=True)


def durable_directory(path):
    """Create and publish any new ancestors before durable child writes."""
    if not path.is_dir():
        durable_directory(path.parent)
        path.mkdir(exist_ok=True)
        sync_directory(path.parent)
