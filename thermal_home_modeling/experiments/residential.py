"""Residential planning/checkpoints on the shared coordinator, runner and SQL parser."""
from array import array
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
from itertools import product
import json
import logging
import os
import subprocess
from pathlib import Path
import time
import statistics
from uuid import uuid4


from thermal_home_modeling.catalogs.workbook import load_catalog
from thermal_home_modeling.config.mvp_config import MVPPaths
from thermal_home_modeling.config.output_config import OutputConfig
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.energyplus.installation import detect_energyplus
from thermal_home_modeling.energyplus.residential_model import LOAD_VARIABLES, PARSER_CONFIG, generate_residential_model, load_v0_configuration, symmetric_180
from thermal_home_modeling.energyplus.result_parser import SQLiteResultParser
from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.errors import ConfigurationError, StorageError, ThermalModelingError
from thermal_home_modeling.experiments.coordinator import coordinate_cases
from thermal_home_modeling.experiments.residential_progress import CampaignStop, ResidentialProgress
from thermal_home_modeling.experiments.cpu_resources import cpu_limits
from thermal_home_modeling.experiments.mvp_batch import BatchOutcome, BatchProgress, worker_limit
from thermal_home_modeling.experiments.mvp_real import read_warnings
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.storage.residential_campaign import (
    MANIFEST_VERSION, check_artifacts, export_records, iter_plan, read_manifest, write_plan, write_record,
)
from thermal_home_modeling.storage.residential_compact import (
    RESULT_NAMES, durable_directory, prune_compact_artifacts, retention_policy, validate_compact_result,
    write_compact_result,
)
from thermal_home_modeling.storage.residential_quota import QuotaMonitor, QuotaPause
from thermal_home_modeling.storage.residential_submission import freeze_submission, iter_submission, resume_inputs
from thermal_home_modeling.utilities.files import file_digest, fingerprint, read_json, sync_directory, write_json
from thermal_home_modeling.weather.discovery import discover_weather

logger = logging.getLogger(__name__)


def resolve_residential_weather(installation, mappings, city_id="washington_dc"):
    bindings = mappings.get("weather_bindings", {mappings["active_city"]: mappings["weather_binding"]})
    if city_id not in bindings:
        raise ConfigurationError(f"{city_id}: matching weather mapping not implemented")
    binding = bindings[city_id]
    from thermal_home_modeling.catalogs.workbook import CATALOG_ROOT
    local = CATALOG_ROOT.parent / "data/weather/research"
    options = discover_weather(installation.weather_data) + (discover_weather(local) if local.exists() else [])
    matches = [w.path for w in options if w.station_id == binding["station_id"]
               and w.station_name == binding["station_name"] and w.region == binding["region"]]
    if len(matches) != 1:
        raise ConfigurationError(f"A unique matching {city_id} EPW is required; no substitute weather is allowed")
    return matches[0]


def generate_residential_cases(weather_file, *, cities=("washington_dc",), houses=("1S",), walls=("W3", "W9"),
                               attic_levels=(49, 80), orientations=(0, 90), **unsupported):
    if unsupported:
        raise ConfigurationError(f"Catalog-only/unsupported residential parameters: {', '.join(unsupported)}")
    cases = {}
    for city, house, wall, attic, angle in product(cities, houses, walls, attic_levels, orientations):
        case = ResidentialInput(city, Path(weather_file).resolve(), house, wall, float(attic), float(angle))
        cases.setdefault(fingerprint(case.to_dict()), case)
    if not cases:
        raise ConfigurationError("Select at least one supported value for every active dimension")
    return list(cases.values())


def case_outputs(raw, generated):
    if Path(generated).suffix.lower() == '.idf':
        from thermal_home_modeling.energyplus.residential_native import parse, conditioned_keys
        metrics = parse(raw, conditioned_keys(Path(generated).read_text()))
        return {field: {'value': value, 'units': 'J', 'frequency': 'Run Period'}
                for field,value in metrics.items() if field.endswith('_j')}
    return SQLiteResultParser(OutputConfig()).parse_raw_annual_variables(raw, LOAD_VARIABLES, key=PARSER_CONFIG['key'])


def _cached(paths, signature, candidates=None, *, timings=None, retention="full"):
    # Only matching candidate SQL is opened.
    def digest(path):
        started = time.perf_counter()
        try:
            return file_digest(path)
        finally:
            if timings is not None:
                timings["cache_checksum_seconds"] = timings.get("cache_checksum_seconds", 0) + time.perf_counter() - started

    if candidates is None:
        names = RESULT_NAMES if retention == "compact" else ("result.json",)
        candidates = sorted((path for name in names for path in paths.output.glob(f"res_*/{name}")),
                            key=lambda path: path.stat().st_mtime_ns, reverse=True)
    for path in candidates:
        try:
            result = read_json(path)
            if not result["success"] or result["input_signature"] != signature:
                continue
            if retention == "compact":
                return {**validate_compact_result(path, result, signature), "cached": True}
            if "compact_record_version" in result:
                continue
            raw, generated = Path(result["output_directory"]), Path(result["generated_input"])
            manifest = json.loads((generated.parent / "run_manifest.json").read_text())
            if json.loads((generated.parent / "simulation_input.json").read_text()) != result["inputs"]:
                continue
            if raw.resolve() != (path.parent / "energyplus").resolve() or fingerprint(manifest["effective_inputs"]) != signature:
                continue
            if digest(generated) != result["model_sha256"] or digest(raw / "eplusout.sql") != result["sql_sha256"]:
                continue
            if generated.suffix.lower() != ".idf" and fingerprint(json.loads(generated.read_text())) != fingerprint(manifest["effective_inputs"]["model"]):
                continue
            if EnergyPlusRunner._check_completion(raw, result["return_code"])[0]:
                continue
            started = time.perf_counter()
            try:
                outputs = case_outputs(raw, generated)
            finally:
                if timings is not None:
                    timings["cache_sqlite_parsing_seconds"] = timings.get("cache_sqlite_parsing_seconds", 0) + time.perf_counter() - started
            if outputs != result["outputs"]:
                continue
            return {**result, "cached": True}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ThermalModelingError):
            continue
    return None


def _input_identity(installation):
    from thermal_home_modeling.energyplus.residential_native import _CONFIG
    return _CONFIG, file_digest(installation.executable), fingerprint(_CONFIG), file_digest(
        Path(__file__).resolve().parents[1] / "energyplus/residential_native.py"
    )


def _native_effective(case, installation, identity, weather_hashes):
    _, executable_hash, native_catalog_hash, native_generator_hash = identity
    return {"configuration": case.to_dict(), "catalog": native_catalog_hash,
            "generator_revision": "residential-native-26.2-1", "generator_sha256": native_generator_hash,
            "weather_sha256": weather_hashes[case.weather_file], "energyplus_version": installation.version,
            "executable_sha256": executable_hash, "parser_configuration": "supply-air-and-zone-total-j-v1"}


def _plan_cases(cases, catalog, mappings, assumptions, installation, identity, weather_hashes, *, tick=None):
    from thermal_home_modeling.experiments.residential_design import physical_identity
    native_config, executable_hash, _, _ = identity
    identities = set()
    for submitted_index, case in enumerate(cases):
        if tick:
            tick()
        if case.model_kind == "v37":
            if not installation.version.startswith("26.2.0"):
                raise ConfigurationError("Native research models require EnergyPlus 26.2.0")
            if case.weather_file not in weather_hashes:
                weather_hashes[case.weather_file] = file_digest(case.weather_file)
            city = next(c for c in native_config["CITIES"] if c.lower().replace(" ", "_") == case.city_id)
            if weather_hashes[case.weather_file] != native_config["weather_sha256"][city]:
                raise ConfigurationError("Native weather differs from the approved TMYx file")
            effective = _native_effective(case, installation, identity, weather_hashes)
            yield dict(case=case, model=None, effective=effective, signature=fingerprint(effective),
                       cached_result=None, symmetry_180_verified=False, submitted_index=submitted_index)
            continue
        model = generate_residential_model(case, catalog, mappings, assumptions, installation.version)
        if symmetric_180(model) and case.orientation_deg >= 180:
            case = replace(case, orientation_deg=case.orientation_deg % 180)
            model = generate_residential_model(case, catalog, mappings, assumptions, installation.version)
        if case.weather_file not in weather_hashes:
            weather_hashes[case.weather_file] = file_digest(case.weather_file)
        physical = physical_identity(model, weather_hashes[case.weather_file])
        if physical in identities:
            continue
        identities.add(physical)
        relevant_catalog = {"wall_mapping": catalog["wall_assemblies"][case.wall_id]["value"]["mapping"],
                            "house": {key: catalog["houses"][case.house_id]["value"][key] for key in ("stories", "floor_area_ft2")},
                            "attic_r_ip": case.attic_r_ip}
        effective = {"model": model, "effective_catalog_revision": fingerprint(relevant_catalog),
                     "weather_sha256": weather_hashes[case.weather_file], "weather_path": str(case.weather_file),
                     "energyplus_version": installation.version, "executable_sha256": executable_hash,
                     "parser_configuration": PARSER_CONFIG, "generator_revision": "residential-v0-1"}
        yield dict(case=case, model=model, effective=effective, signature=fingerprint(effective), cached_result=None,
                   symmetry_180_verified=symmetric_180(model), submitted_index=submitted_index)


def _cache_index(paths, signatures, *, tick=None, monitor=None, retention="full"):
    candidates = {}
    if not paths.output.is_dir():
        return candidates
    with os.scandir(paths.output) as entries:
        for entry in entries:
            if tick:
                tick()
            if not entry.name.startswith("res_"):
                continue
            directory = Path(entry.path)
            path = directory / ("result.json.gz" if retention == "compact" else "result.json")
            try:
                try:
                    row = read_json(path)
                except FileNotFoundError:
                    if retention != "compact":
                        raise
                    path = directory / "result.json"
                    row = read_json(path)
                signature = row.get("input_signature")
                if row.get("success") and signature in signatures:
                    candidates.setdefault(signature, []).append((path.stat().st_mtime_ns, path))
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            if monitor:
                monitor.data["cache_records_scanned"] += 1
    return candidates


def _validate_candidates(paths, signature, candidates, check=None, *, retention="full"):
    timings = {}
    checked = 0
    for _, path in sorted(candidates, key=lambda item: (-item[0], str(item[1]))):
        if check:
            check()
        checked += 1
        hit = _cached(paths, signature, (path,), timings=timings, retention=retention)
        if hit:
            return hit, checked, timings
    return None, checked, timings


def prepare_residential_cases(cases, catalog, mappings, assumptions, installation, paths, *, reuse=True, check=None):
    """Materialized preparation for preflight and existing callers."""
    started = time.perf_counter()
    plans = list(_plan_cases(cases, catalog, mappings, assumptions, installation, _input_identity(installation), {}, tick=check))
    if reuse:
        candidates = _cache_index(paths, {p["signature"] for p in plans}, tick=check)
        for plan in plans:
            if check:
                check()
            plan["cached_result"], _, _ = _validate_candidates(paths, plan["signature"],
                                                               candidates.get(plan["signature"], ()), check)
    elapsed = time.perf_counter() - started
    for plan in plans:
        plan["preparation_wall_seconds"] = elapsed
    return plans


def _validate_plan_cache(paths, plans, candidates, workers, check, tick, report, monitor, *,
                         retention="full", on_hit=None):
    def validate(plan):
        validation = _validate_candidates(paths, plan["input_signature"], candidates.get(plan["input_signature"], ()),
                                          check, retention=retention)
        if on_hit and validation[0]:
            on_hit(plan["ordinal"], validation[0])
        return validation

    if workers == 1 and on_hit is None:
        for plan in plans:
            tick()
            if plan["input_signature"] in candidates:
                monitor.data["active_cache_validators"] = 1
                try:
                    report(plan["ordinal"], validate(plan))
                finally:
                    monitor.data["active_cache_validators"] = 0
            else:
                report(plan["ordinal"], (None, 0, {}))
        return

    planned = iter(plans)
    pending = {}
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="residential-cache")
    try:
        exhausted = False
        while pending or not exhausted:
            tick()
            while not exhausted and len(pending) < workers:
                tick()
                plan = next(planned, None)
                if plan is None:
                    exhausted = True
                elif plan["input_signature"] not in candidates:
                    report(plan["ordinal"], (None, 0, {}))
                else:
                    pending[executor.submit(validate, plan)] = plan["ordinal"]
                    monitor.data["active_cache_validators"] = len(pending)
            done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
            for future in done:
                ordinal = pending.pop(future)
                monitor.data["active_cache_validators"] = len(pending)
                report(ordinal, future.result())
    except BaseException as original:
        try:
            monitor.phase("draining")
        except Exception as secondary:
            original.add_note(f"Could not report cache drain: {secondary}")
        executor.shutdown(wait=True, cancel_futures=True)
        for future, ordinal in pending.items():
            if not future.cancelled() and future.exception() is None:
                try:
                    report(ordinal, future.result())
                except Exception as secondary:
                    original.add_note(f"Could not commit cache hit {ordinal}: {secondary}")
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        monitor.data["active_cache_validators"] = 0


def execute_residential_case(plan, catalog, assumptions, paths, installation, settings, campaign_directory, *,
                             retention="full"):
    if plan["cached_result"] is not None:
        return plan["cached_result"]
    case = plan["case"]
    simulation_id = "res_" + uuid4().hex
    native = case.model_kind == "v37"
    generated = paths.input / "generated" / simulation_id / ("model.idf" if native else "model.epJSON")
    directory = paths.output / simulation_id
    raw = directory / "energyplus"
    result_path = directory / ("result.json.gz" if retention == "compact" else "result.json")
    result = {"simulation_id": simulation_id, "input_signature": plan["signature"], "success": False, "cached": False,
              "data_source": "real_energyplus_residential_native_v37" if native else "real_energyplus_residential_v0", "inputs": case.to_dict(),
              "city": catalog["locations"][case.city_id]["value"]["city"],
              "climate_zone": catalog["locations"][case.city_id]["value"]["climate_zone"],
              "generated_input": str(generated), "output_directory": str(raw), "result_path": str(result_path),
              "catalog_revision": catalog["workbook_sha256"], "campaign_snapshot": str(campaign_directory / "catalog_snapshot.json"),
              "energyplus_version": installation.version, "outputs": {}, "warnings": [], "error_type": None, "error_message": None,
              "return_code": None, "energyplus_runtime_seconds": None, "started_at": datetime.now(timezone.utc).isoformat()}
    stages = {}
    try:
        stage_start = time.perf_counter()
        model = generate_residential_model(case,catalog,{},assumptions,installation.version) if native else plan['model']
        stages['model_generation_seconds'] = time.perf_counter()-stage_start
        stage_start = time.perf_counter()
        generated.parent.mkdir(parents=True, exist_ok=False)
        directory.mkdir(parents=True, exist_ok=False)
        if native:
            generated.write_text(model)
        else:
            write_json(generated, model)
        write_json(generated.parent / "simulation_input.json", case.to_dict())
        result["model_sha256"] = file_digest(generated)
        write_json(generated.parent / "run_manifest.json", {"effective_inputs": plan["effective"],
            "input_signature": plan["signature"], "catalog_revision": catalog["workbook_sha256"],
            "catalog_snapshot": str(campaign_directory / "catalog_snapshot.json"), "provisional_assumptions": assumptions,
            "symmetry_180_verified": plan["symmetry_180_verified"], "generated_sha256": result["model_sha256"],
            "weather_location": case.city_id if native else plan["model"]["Site:Location"], "data_status": "Provisional", "research_validated": False})
        stages['input_file_operations_seconds'] = time.perf_counter()-stage_start
        execution = EnergyPlusRunner((str(installation.executable),), settings.timeout_seconds).run(
            generated, case.weather_file, raw, simulation_id=simulation_id)
        if retention == "compact":
            result["execution"] = asdict(execution)
        else:
            write_json(directory / "execution.json", asdict(execution))
        result.update(return_code=execution.return_code, energyplus_runtime_seconds=execution.runtime_seconds,
                      error_type=execution.error_type, error_message=execution.error_message)
        if execution.success:
            stage_start = time.perf_counter()
            result['outputs'] = case_outputs(raw,generated)
            stages['sqlite_parsing_seconds'] = time.perf_counter()-stage_start
            stage_start = time.perf_counter()
            result["sql_sha256"] = file_digest(raw / "eplusout.sql")
            stages['sql_hash_seconds'] = time.perf_counter()-stage_start
            result['success'] = True
    except Exception as exc:
        result.update(error_type=getattr(exc, "category", "residential"), error_message=f"{type(exc).__name__}: {exc}")
    finally:
        result['stage_timings'] = dict(stages, energyplus_seconds=result['energyplus_runtime_seconds'], transition_seconds=0)
        result['warnings'] = read_warnings(raw)
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        persistence = time.perf_counter()
        if retention == "compact":
            result.update(compact_record_version=1, effective_inputs=plan["effective"])
            directory.mkdir(parents=True, exist_ok=True)
            sync_directory(directory.parent)
            write_compact_result(result_path, result)
        else:
            write_json(result_path, result)
        result["stage_timings"]["simulation_record_persistence_seconds"] = time.perf_counter() - persistence
    return result


def residential_index_row(batch_id, result):
    inputs = result["inputs"]
    row = {"batch_id": batch_id, "simulation_id": result["simulation_id"], **inputs,
           "city": result["city"], "climate_zone": result["climate_zone"],
           "success": result["success"], "cached": result["cached"],
           "status": "Cached" if result["cached"] else "Complete" if result["success"] else "Failed",
           "runtime_seconds": None if result["cached"] else result["energyplus_runtime_seconds"],
           "original_runtime_seconds": result["energyplus_runtime_seconds"],
           "warning_count": len(result["warnings"]), "warnings_json": json.dumps(result["warnings"]),
           "error_type": result["error_type"], "error_message": result["error_message"],
           **{key: result[key] for key in ("input_signature", "catalog_revision", "generated_input", "output_directory", "result_path", "energyplus_version")}}
    for field in result["outputs"] or LOAD_VARIABLES:
        output = result["outputs"].get(field, {})
        row[field] = output.get("value") if result["success"] else None
        row[field+"_units"] = output.get("units")
        row[field+"_frequency"] = output.get("frequency")
        if inputs.get('model_kind') == 'v37' and field.endswith('_j'):
            row[field[:-2]+'_kwh'] = output['value']/3_600_000 if result['success'] else None
    row['stage_timings_json'] = json.dumps(result.get('stage_timings',{}),sort_keys=True)
    return row


def _git_provenance():
    root = Path(__file__).resolve().parents[2]
    try:
        commit = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=root, stderr=subprocess.DEVNULL,
                                         text=True, timeout=5).strip()
        dirty = bool(subprocess.check_output(("git", "status", "--porcelain"), cwd=root, stderr=subprocess.DEVNULL,
                                             timeout=5).strip())
        return {"commit": commit, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def run_residential_batch(cases, *, retention="full", quota_filesystem=None, quota_stop_bytes=None, **options):
    retention_policy({"retention": retention})
    if retention == "compact" and options.get("selection") is None and (
            not cases or any(case.model_kind != "v37" for case in cases)):
        raise ConfigurationError("Compact retention requires native v3.7 cases")
    quota = None
    if quota_filesystem is not None or quota_stop_bytes is not None:
        quota = QuotaMonitor(quota_filesystem, quota_stop_bytes)
    with quota if quota else nullcontext():
        return _run_residential_batch(cases, retention=retention, quota=quota, **options)


def _run_residential_batch(cases, *, mode="parallel", workers=4, reuse=True, allow_large=False, on_progress=None,
                          settings=None, installation=None, paths=None, catalog=None, mappings=None, assumptions=None,
                          parent_batch=None, experiment=None, batch_directory=None, selection=None,
                          weather_root=None, stop=None, expected_signatures=None, retention, quota):
    start = time.perf_counter()
    settings = settings or Settings.from_env()
    paths = paths or MVPPaths.default()
    catalog = catalog or load_catalog()
    default_mappings, default_assumptions = load_v0_configuration()
    mappings, assumptions = mappings or default_mappings, assumptions or default_assumptions
    if not cases and selection is None:
        raise ConfigurationError("A batch needs at least one valid case")
    stop = stop or CampaignStop()
    compact = retention == "compact"
    batch_id = Path(batch_directory).name if batch_directory else "residential_" + uuid4().hex
    directory = Path(batch_directory).resolve() if batch_directory else paths.output / "batches" / batch_id
    if compact:
        durable_directory(directory.parent)
        durable_directory(paths.input / "generated")
        durable_directory(paths.output)
    directory.mkdir(parents=True, exist_ok=False)
    if compact:
        sync_directory(directory.parent)
        (directory / "records").mkdir()
    if selection is not None or any(case.model_kind == "v37" for case in cases):
        from thermal_home_modeling.energyplus.residential_native import _CONFIG
        assumptions = dict(assumptions, v37=_CONFIG)
    source = freeze_submission(directory, cases, selection=selection, weather_root=weather_root)
    if selection is not None:
        experiment = dict(experiment or {}, selection_sha256=source["files"]["selected_cases.csv"])
    snapshots = {"catalog_snapshot.json": catalog, "mapping_snapshot.json": mappings,
                 "assumptions_snapshot.json": assumptions}
    if experiment is not None:
        snapshots["experiment.json"] = experiment
    for name, payload in snapshots.items():
        write_json(directory / name, payload)
    artifacts = {name: file_digest(directory / name) for name in (*snapshots, "submission.json")}
    artifacts.update(source["files"])
    cases = None
    limits = cpu_limits()
    requested_workers = workers if workers is not None else "auto"
    limit = worker_limit(mode, workers, max(1, source["count"]))
    cache_workers = min(settings.cache_validation_workers, limits["available_cpus"])
    execution_settings = dict(checkpoint_interval=settings.checkpoint_interval,
                              progress_interval=settings.progress_interval, cache_reuse=reuse,
                              cache_validation_workers_requested=settings.cache_validation_workers,
                              cache_validation_workers_effective=cache_workers if reuse else 0,
                              timeout_seconds=settings.timeout_seconds)
    if quota:
        execution_settings.update(quota_filesystem=quota.filesystem, quota_stop_bytes=quota.stop_bytes)
    manifest = dict(schema_version=MANIFEST_VERSION, batch_id=batch_id, workflow="residential_v0",
                    status="running", mode=mode, max_workers=limit, requested_workers=requested_workers,
                    cpu_limits=limits, parent_batch=parent_batch, artifact_sha256=artifacts,
                    requested_cases=source["count"], catalog_revision=catalog["workbook_sha256"],
                    started_at=datetime.now(timezone.utc).isoformat(), execution_settings=execution_settings,
                    retention=retention)
    monitor = ResidentialProgress(directory, source["count"], settings.progress_interval, start, quota=quota)
    states = [] if on_progress is not None else None
    runtimes = array("d")
    stage_totals = {}
    cache_timings = {}
    timings = dict(checkpoint_seconds=0.0, checkpoint_bytes=0, export_seconds=0.0,
                   batch_record_persistence_seconds=0.0, coordinator_event_seconds=0.0,
                   worker_submit_to_start_seconds=0.0, worker_completion_to_refill_seconds=0.0, cache_indexing_seconds=0.0,
                   cache_validation_seconds=0.0)
    last_checkpoint = float("-inf")

    def checkpoint(force=False):
        nonlocal last_checkpoint
        now = time.perf_counter()
        if not force and now - last_checkpoint < settings.checkpoint_interval:
            return
        last_checkpoint = now
        path = directory / "batch_manifest.json"
        manifest["committed_records"] = monitor.data["completed_configurations"]
        write_json(path, manifest, compact=True, durable=compact)
        timings["checkpoint_seconds"] += time.perf_counter() - now
        timings["checkpoint_bytes"] += path.stat().st_size

    def export(*, expected_count=None):
        started = time.perf_counter()
        try:
            if expected_count is not None or monitor.data["completed_configurations"]:
                return export_records(directory, manifest, expected_count=expected_count,
                                      check=quota.check if quota else None)
        finally:
            timings["export_seconds"] += time.perf_counter() - started

    def details():
        if states is None:
            return
        data = monitor.data
        on_progress(BatchProgress(batch_id, data["total_configurations"], data["completed_configurations"],
                    data["active_workers"], data["completed_configurations"] - data["failed_simulations"],
                    data["failed_simulations"], data["cached_configurations"], time.perf_counter() - start,
                    [dict(state) for state in states]))

    def persist(index, result):
        row = residential_index_row(batch_id, result)
        persistence = time.perf_counter()
        write_record(directory, index, row, durable=compact, compress=compact)
        return row, time.perf_counter() - persistence

    def persist_compact(index, result):
        result["_batch_record"] = persist(index, result)
        if result["success"] and (not result["cached"] or parent_batch):
            started = time.perf_counter()
            try:
                prune_compact_artifacts(paths, result)
            except (OSError, ValueError) as exc:
                result["_cleanup_error"] = exc
            result["_cleanup_seconds"] = time.perf_counter() - started

    def commit(index, result, *, from_worker):
        row, persistence = result["_batch_record"] if compact else persist(index, result)
        timings["batch_record_persistence_seconds"] += persistence
        if "_cleanup_seconds" in result:
            stage_totals["compact_cleanup_seconds"] = stage_totals.get("compact_cleanup_seconds", 0) + result["_cleanup_seconds"]
        if states is not None:
            states[index].update(status=row["status"], runtime_seconds=row["runtime_seconds"])
        monitor.committed(row, from_worker=from_worker)
        if not row["cached"]:
            if row["runtime_seconds"] is not None:
                runtimes.append(row["runtime_seconds"])
            for key, value in result.get("stage_timings", {}).items():
                if value is not None:
                    stage_totals[key] = stage_totals.get(key, 0) + value
        if "_cleanup_error" in result:
            error = result["_cleanup_error"]
            raise StorageError(f"Compact cleanup failed for {result['simulation_id']}: {error}") from error

    def remember(kind, index, result):
        if kind == "started":
            if states is not None:
                states[index]["status"] = "Running"
            monitor.entered()
        else:
            commit(index, result, from_worker=True)

    def check():
        if quota:
            quota.check()
        stop.check()

    def tick():
        check()
        checkpoint()
        monitor.publish()

    def after_event(_kind):
        tick()
        details()

    checkpoint(force=True)
    monitor.publish(force=True)
    try:
        check()
        installation = installation or detect_energyplus(settings.energyplus_exe)
        manifest["git"] = _git_provenance()
        identity = _input_identity(installation)
        manifest["energyplus"] = dict(version=installation.version, executable=str(installation.executable),
                                      executable_sha256=identity[1])
        if compact:
            manifest["native_provenance"] = dict(catalog=identity[2], generator_sha256=identity[3])
        weather_hashes = {}
        v0_models = {}

        def plans():
            for ordinal, plan in enumerate(_plan_cases(
                iter_submission(directory, source, check=check), catalog, mappings, assumptions,
                installation, identity, weather_hashes, tick=tick,
            )):
                if plan["model"] is not None:
                    v0_models[ordinal] = plan
                if states is not None:
                    case = plan["case"]
                    states.append(dict(city=catalog["locations"][case.city_id]["value"]["city"],
                                       orientation_deg=case.orientation_deg, wall=case.wall_id, attic=case.attic_r_ip,
                                       status="Queued", runtime_seconds=None))
                yield plan

        preparation = time.perf_counter()
        manifest.update(write_plan(directory, plans(), expected_signatures=expected_signatures))
        timings["configuration_preparation_seconds"] = time.perf_counter() - preparation
        count = manifest["plan_count"]
        monitor.set_total(count)
        checkpoint(force=True)
        accepted = bytearray(count)
        if reuse:
            stage = time.perf_counter()
            monitor.phase("cache_indexing")
            signatures = set()
            for plan in iter_plan(directory, manifest):
                tick()
                signatures.add(plan["input_signature"])
            candidates = _cache_index(paths, signatures, tick=tick, monitor=monitor, retention=retention)
            del signatures
            timings["cache_indexing_seconds"] = time.perf_counter() - stage
            monitor.data["cache_validation_total_cases"] = count
            monitor.phase("cache_validation")
            stage = time.perf_counter()

            def validation_result(index, validation):
                result, checked, measurement = validation
                monitor.data["cache_candidates_checked"] += checked
                monitor.data["rejected_cache_candidates"] += checked - bool(result)
                monitor.data["cache_validation_completed_cases"] += 1
                for key, value in measurement.items():
                    cache_timings[key] = cache_timings.get(key, 0) + value
                if result:
                    commit(index, result, from_worker=False)
                    accepted[index] = 1
                    monitor.data["accepted_cache_hits"] += 1

            try:
                _validate_plan_cache(paths, iter_plan(directory, manifest), candidates, cache_workers,
                                     check, tick, validation_result, monitor, retention=retention,
                                     on_hit=persist_compact if compact else None)
            finally:
                timings["cache_validation_seconds"] = time.perf_counter() - stage
            del candidates
        pending = count - monitor.data["accepted_cache_hits"]
        limit = worker_limit(mode, workers, max(1, pending))
        manifest.update(max_workers=limit, pending_cases_at_start=pending)
        monitor.phase("executing")
        details()
        check()

        def work_items():
            for plan in iter_plan(directory, manifest):
                ordinal = plan["ordinal"]
                if not accepted[ordinal]:
                    yield ordinal, plan

        def execute(row):
            plan = v0_models.get(row["ordinal"])
            if plan is None:
                case = ResidentialInput(**row["case"])
                plan = dict(case=case, model=None, symmetry_180_verified=False, cached_result=None,
                            signature=row["input_signature"],
                            effective=_native_effective(case, installation, identity, weather_hashes))
            if not compact:
                return execute_residential_case(plan, catalog, assumptions, paths, installation, settings, directory)
            result = execute_residential_case(plan, catalog, assumptions, paths, installation, settings, directory,
                                              retention=retention)
            persist_compact(row["ordinal"], result)
            return result

        if pending:
            coordinate_cases((), execute, limit, remember, tick, on_drain=remember, check_stop=check,
                             work_items=work_items(), timings=timings, after_event=after_event,
                             on_stopping=lambda: monitor.phase("draining"))
        v0_models.clear()
        check()
    except BaseException as exc:
        phase = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        manifest.update(status=phase, interruption=f"{type(exc).__name__}: {exc}")
        monitor.data["active_workers"] = 0
        try:
            checkpoint(force=True)
            monitor.phase(phase)
            if not isinstance(exc, QuotaPause):
                export()
        except Exception:
            logger.exception("Could not finalize %s; individual records remain available", batch_id)
        raise

    monitor.phase("finalizing")
    try:
        exported = export(expected_count=count)
        check()
    except BaseException as exc:
        phase = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        manifest.update(status=phase, interruption=f"{type(exc).__name__}: {exc}")
        checkpoint(force=True)
        monitor.phase(phase)
        raise
    data = monitor.data
    manifest["status"] = "complete_with_failures" if data["failed_simulations"] else "complete"
    checkpoint(force=True)
    monitor.phase(manifest["status"])
    elapsed = time.perf_counter() - start
    summary = dict(batch_id=batch_id, mode=mode, max_workers=limit, requested_workers=requested_workers,
                   cpu_limits=limits, pending_cases_at_start=pending, total_cases=count,
                   succeeded=count - data["failed_simulations"], failed=data["failed_simulations"],
                   cached_cases=data["cached_configurations"], newly_executed_cases=len(runtimes),
                   wall_clock_seconds=elapsed, catalog_revision=catalog["workbook_sha256"],
                   research_validated=False, sum_energyplus_runtime_seconds=sum(runtimes),
                   mean_energyplus_runtime_seconds=statistics.mean(runtimes) if runtimes else None,
                   median_energyplus_runtime_seconds=statistics.median(runtimes) if runtimes else None,
                   new_successful_simulations_per_minute=60 * data["new_successful_simulations"] / elapsed,
                   completed_configurations_per_minute=60 * count / elapsed,
                   case_set_signature=manifest["case_set_signature"],
                   benchmark_eligible=not data["failed_simulations"] and not data["cached_configurations"]
                   and len(runtimes) == count,
                   csv_path=str(exported[0]), parquet_path=str(exported[1]), retention=retention,
                   stage_timings_worker_seconds=stage_totals, cache_timings_worker_seconds=cache_timings,
                   git=manifest["git"], energyplus=manifest["energyplus"], **execution_settings)
    execution_duration = monitor.execution_finished - monitor.execution_started
    summary.update(timings, preparation_wall_seconds=monitor.execution_started - start,
                   execution_wall_seconds=execution_duration, progress_seconds=monitor.seconds,
                   progress_bytes=monitor.bytes, effective_energyplus_concurrency=(
                       sum(runtimes) / (limit * execution_duration) if execution_duration and pending else None
                   ))
    write_json(directory / "batch_summary.json", summary)
    return BatchOutcome(batch_id, directory, None, summary)


def resume_residential_batch(directory, **kwargs):
    """New campaign attempt from immutable prior snapshots; valid finished cases are reused."""
    directory = Path(directory)
    manifest = read_manifest(directory)
    retention = retention_policy(manifest)
    if kwargs.get("retention", retention) != retention:
        raise ConfigurationError("Resume uses the retention policy saved in the batch")
    kwargs["retention"] = retention
    for setting in ("quota_filesystem", "quota_stop_bytes"):
        value = manifest.get("execution_settings", {}).get(setting)
        if value is not None:
            kwargs.setdefault(setting, value)
    if manifest.get("schema_version") == MANIFEST_VERSION:
        check_artifacts(directory, manifest)
        if retention == "compact" and "case_plan_sha256" in manifest:
            kwargs["expected_signatures"] = [row["input_signature"] for row in iter_plan(directory, manifest)]
        source = json.loads((directory / "submission.json").read_text())
        if source["kind"] == "native_selection":
            kwargs.update(selection=directory / "selected_cases.csv", weather_root=source["weather_root"])
            cases = None
        else:
            cases = resume_inputs(directory, manifest)
    else:
        cases = resume_inputs(directory, manifest)
    return run_residential_batch(cases, catalog=json.loads((directory / "catalog_snapshot.json").read_text()),
        mappings=json.loads((directory / "mapping_snapshot.json").read_text()),
        assumptions=json.loads((directory / "assumptions_snapshot.json").read_text()), parent_batch=manifest["batch_id"],
        experiment=json.loads((directory / "experiment.json").read_text()) if (directory / "experiment.json").exists() else None, **kwargs)


def compare_residential_timing(first, second):
    """Timing comparison only, requiring identical, successful, entirely fresh work."""
    if not (first.get("benchmark_eligible") and second.get("benchmark_eligible") and
            first.get("case_set_signature") == second.get("case_set_signature")):
        raise ConfigurationError("Timing comparison requires identical successful configuration sets with cache disabled")
    return {"first_batch": first["batch_id"], "second_batch": second["batch_id"],
            "first_workers": first["max_workers"], "second_workers": second["max_workers"],
            "first_wall_seconds": first["wall_clock_seconds"], "second_wall_seconds": second["wall_clock_seconds"],
            "first_over_second_wall_time": first["wall_clock_seconds"] / second["wall_clock_seconds"]}
