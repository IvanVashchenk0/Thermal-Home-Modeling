"""Residential planning/checkpoints on the shared coordinator, runner and SQL parser."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from itertools import product
import json
import logging
from pathlib import Path
import time
import statistics
from uuid import uuid4

import pandas as pd

from thermal_home_modeling.catalogs.workbook import load_catalog
from thermal_home_modeling.config.mvp_config import MVPPaths
from thermal_home_modeling.config.output_config import OutputConfig
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.energyplus.installation import detect_energyplus
from thermal_home_modeling.energyplus.residential_model import LOAD_VARIABLES, PARSER_CONFIG, generate_residential_model, load_v0_configuration, symmetric_180
from thermal_home_modeling.energyplus.result_parser import SQLiteResultParser
from thermal_home_modeling.energyplus.runner import EnergyPlusRunner
from thermal_home_modeling.errors import ConfigurationError, ThermalModelingError
from thermal_home_modeling.experiments.coordinator import coordinate_cases
from thermal_home_modeling.experiments.residential_progress import CampaignStop, ResidentialProgress
from thermal_home_modeling.experiments.cpu_resources import cpu_limits
from thermal_home_modeling.experiments.mvp_batch import BatchOutcome, BatchProgress, worker_limit
from thermal_home_modeling.experiments.mvp_real import read_warnings
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.storage.result_store import export_dataframe
from thermal_home_modeling.storage.residential_submission import freeze_submission, read_submission, resume_inputs
from thermal_home_modeling.utilities.files import file_digest, fingerprint, write_json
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


def _cached(paths, signature, candidates=None):
    # Only compact records are scanned; at most a matching candidate SQL is opened.
    for path in (candidates if candidates is not None else sorted(paths.output.glob("res_*/result.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)):
        try:
            result = json.loads(path.read_text())
            if not result["success"] or result["input_signature"] != signature:
                continue
            raw, generated = Path(result["output_directory"]), Path(result["generated_input"])
            manifest = json.loads((generated.parent / "run_manifest.json").read_text())
            if json.loads((generated.parent / "simulation_input.json").read_text()) != result["inputs"]:
                continue
            if raw.resolve() != (path.parent / "energyplus").resolve() or fingerprint(manifest["effective_inputs"]) != signature:
                continue
            if file_digest(generated) != result["model_sha256"] or file_digest(raw / "eplusout.sql") != result["sql_sha256"]:
                continue
            if generated.suffix.lower() != ".idf" and fingerprint(json.loads(generated.read_text())) != fingerprint(manifest["effective_inputs"]["model"]):
                continue
            if EnergyPlusRunner._check_completion(raw, result["return_code"])[0]:
                continue
            outputs = case_outputs(raw, generated)
            if outputs != result["outputs"]:
                continue
            return {**result, "cached": True}
        except (OSError, ValueError, KeyError, TypeError, ThermalModelingError):
            continue
    return None


def prepare_residential_cases(cases, catalog, mappings, assumptions, installation, paths, *, reuse=True,
                              progress=None, check=None, timings=None):
    plans = []
    prepare_start = time.perf_counter()
    from thermal_home_modeling.experiments.residential_design import physical_identity
    executable_hash = file_digest(installation.executable)
    from thermal_home_modeling.energyplus.residential_native import _CONFIG
    native_catalog_hash = fingerprint(_CONFIG)
    native_generator_hash = file_digest(Path(__file__).resolve().parents[1]/'energyplus/residential_native.py')
    candidates = {}
    weather_hashes, identities = {}, set()
    for case in cases:
        if check:
            check()
        if progress:
            progress.publish()
        if case.model_kind == 'v37':
            from thermal_home_modeling.energyplus.residential_native import _CONFIG
            if not installation.version.startswith('26.2.0'):
                raise ConfigurationError('Native research models require EnergyPlus 26.2.0')
            if case.weather_file not in weather_hashes:
                weather_hashes[case.weather_file] = file_digest(case.weather_file)
            city = next(c for c in _CONFIG['CITIES'] if c.lower().replace(' ','_') == case.city_id)
            if weather_hashes[case.weather_file] != _CONFIG['weather_sha256'][city]:
                raise ConfigurationError('Native weather differs from the approved TMYx file')
            effective = {'configuration': case.to_dict(), 'catalog': native_catalog_hash,
                'generator_revision': 'residential-native-26.2-1',
                'generator_sha256': native_generator_hash,
                'weather_sha256': weather_hashes[case.weather_file], 'energyplus_version': installation.version,
                'executable_sha256': executable_hash, 'parser_configuration': 'supply-air-and-zone-total-j-v1'}
            signature = fingerprint(effective)
            plans.append({'case':case, 'model':None, 'effective':effective, 'signature':signature,
                'cached_result':None,
                'symmetry_180_verified':False})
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
        # Full workbook hashes are provenance, not physical cache identity. Only
        # relevant catalog/model values participate, so note/price edits do not rerun physics.
        relevant_catalog = {"wall_mapping": catalog["wall_assemblies"][case.wall_id]["value"]["mapping"],
                            "house": {key: catalog["houses"][case.house_id]["value"][key] for key in ("stories", "floor_area_ft2")},
                            "attic_r_ip": case.attic_r_ip}
        effective = {"model": model, "effective_catalog_revision": fingerprint(relevant_catalog),
                     "weather_sha256": weather_hashes[case.weather_file], "weather_path": str(case.weather_file),
                     "energyplus_version": installation.version, "executable_sha256": executable_hash,
                     "parser_configuration": PARSER_CONFIG, "generator_revision": "residential-v0-1"}
        signature = fingerprint(effective)
        plans.append({"case": case, "model": model, "effective": effective, "signature": signature,
                      "cached_result": None,
                      "symmetry_180_verified": symmetric_180(model)})
    if progress:
        progress.set_total(len(plans))
    if timings is not None:
        timings["configuration_preparation_seconds"] = time.perf_counter() - prepare_start
    if reuse:
        started = time.perf_counter()
        if progress:
            progress.phase("cache_indexing")
        for path in paths.output.glob("res_*/result.json"):
            if check:
                check()
            try:
                row = json.loads(path.read_text())
                if row.get("success"):
                    candidates.setdefault(row["input_signature"], []).append((path.stat().st_mtime_ns, path))
            except (OSError, ValueError, KeyError, AttributeError):
                pass
            if progress:
                progress.data["cache_records_scanned"] += 1
                progress.publish()
        if timings is not None:
            timings["cache_indexing_seconds"] = time.perf_counter() - started
        started = time.perf_counter()
        if progress:
            progress.data["cache_validation_total_cases"] = len(plans)
            progress.phase("cache_validation")
        for plan in plans:
            if check:
                check()
            matches = sorted(candidates.get(plan["signature"], ()), key=lambda item: (-item[0], str(item[1])))
            for _, path in matches:
                if check:
                    check()
                hit = _cached(paths, plan["signature"], (path,))
                if progress:
                    progress.data["cache_candidates_checked"] += 1
                    progress.data["accepted_cache_hits" if hit else "rejected_cache_candidates"] += 1
                    progress.publish()
                if hit:
                    plan["cached_result"] = hit
                    break
            if progress:
                progress.data["cache_validation_completed_cases"] += 1
                progress.publish()
        if timings is not None:
            timings["cache_validation_seconds"] = time.perf_counter() - started
    for plan in plans:
        plan['preparation_wall_seconds'] = time.perf_counter()-prepare_start
    return plans


def execute_residential_case(plan, catalog, assumptions, paths, installation, settings, campaign_directory):
    if plan["cached_result"] is not None:
        return plan["cached_result"]
    case = plan["case"]
    simulation_id = "res_" + uuid4().hex
    native = case.model_kind == "v37"
    generated = paths.input / "generated" / simulation_id / ("model.idf" if native else "model.epJSON")
    directory = paths.output / simulation_id
    raw = directory / "energyplus"
    result = {"simulation_id": simulation_id, "input_signature": plan["signature"], "success": False, "cached": False,
              "data_source": "real_energyplus_residential_native_v37" if native else "real_energyplus_residential_v0", "inputs": case.to_dict(),
              "city": catalog["locations"][case.city_id]["value"]["city"],
              "climate_zone": catalog["locations"][case.city_id]["value"]["climate_zone"],
              "generated_input": str(generated), "output_directory": str(raw), "result_path": str(directory / "result.json"),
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
        write_json(directory / "result.json", result)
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


def run_residential_batch(cases, *, mode="parallel", workers=4, reuse=True, allow_large=False, on_progress=None,
                          settings=None, installation=None, paths=None, catalog=None, mappings=None, assumptions=None,
                          parent_batch=None, experiment=None, batch_directory=None, selection=None,
                          weather_root=None, stop=None, expected_signatures=None):
    settings = settings or Settings.from_env()
    paths = paths or MVPPaths.default()
    catalog = catalog or load_catalog()
    default_mappings, default_assumptions = load_v0_configuration()
    mappings, assumptions = mappings or default_mappings, assumptions or default_assumptions
    if not cases and selection is None:
        raise ConfigurationError("A batch needs at least one valid case")
    stop = stop or CampaignStop()
    start = time.perf_counter()
    batch_id = Path(batch_directory).name if batch_directory else "residential_" + uuid4().hex
    directory = Path(batch_directory).resolve() if batch_directory else paths.output / "batches" / batch_id
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "catalog_snapshot.json", catalog)
    write_json(directory / "mapping_snapshot.json", mappings)
    if selection is not None or any(c.model_kind == "v37" for c in cases):
        from thermal_home_modeling.energyplus.residential_native import _CONFIG
        assumptions = dict(assumptions, v37=_CONFIG)
    write_json(directory / "assumptions_snapshot.json", assumptions)
    source = freeze_submission(directory, cases, selection=selection, weather_root=weather_root)
    if experiment is not None:
        write_json(directory / "experiment.json", experiment)
    limits = cpu_limits()
    requested_workers = workers if workers is not None else "auto"
    manifest = {"batch_id": batch_id, "workflow": "residential_v0", "status": "running", "mode": mode,
                "max_workers": worker_limit(mode, workers, max(1, source["count"])),
                "requested_workers": requested_workers, "cpu_limits": limits, "parent_batch": parent_batch,
                "cases": [], "case_states": [], "input_signatures": [], "results": [],
                "catalog_revision": catalog["workbook_sha256"], "started_at": datetime.now(timezone.utc).isoformat()}
    monitor = ResidentialProgress(directory, source["count"], settings.progress_interval, start)
    records = {}
    timings = dict(checkpoint_seconds=0.0, checkpoint_bytes=0, export_seconds=0.0,
                   batch_record_persistence_seconds=0.0, coordinator_event_seconds=0.0)
    last_checkpoint = float("-inf")

    def checkpoint(force=False):
        nonlocal last_checkpoint
        now = time.perf_counter()
        if not force and now - last_checkpoint < settings.checkpoint_interval:
            return
        last_checkpoint = now
        path = directory / "batch_manifest.json"
        manifest["results"] = [records[index] for index in sorted(records)]
        write_json(path, manifest)
        timings["checkpoint_seconds"] += time.perf_counter() - now
        timings["checkpoint_bytes"] += path.stat().st_size

    def export():
        started = time.perf_counter()
        frame = pd.DataFrame([records[index] for index in sorted(records)])
        for field in ("heating_load_j", "cooling_load_j", "runtime_seconds", "original_runtime_seconds"):
            if field in frame:
                frame[field] = frame[field].astype("Float64")
        if not frame.empty:
            export_dataframe(frame, directory, stem="batch_results")
        timings["export_seconds"] += time.perf_counter() - started
        return frame

    def details():
        if on_progress is None:
            return
        data = monitor.data
        on_progress(BatchProgress(batch_id, data["total_configurations"], data["completed_configurations"],
                    data["active_workers"], data["completed_configurations"] - data["failed_simulations"],
                    data["failed_simulations"], data["cached_configurations"], time.perf_counter() - start,
                    [dict(state) for state in manifest["case_states"]]))

    def remember(kind, index, result):
        started = time.perf_counter()
        state = manifest["case_states"][index]
        if kind == "started":
            state["status"] = "Running"
            monitor.entered()
        else:
            row = residential_index_row(batch_id, result)
            persistence = time.perf_counter()
            write_json(directory / "records" / f"{index:08d}.json", row)
            timings["batch_record_persistence_seconds"] += time.perf_counter() - persistence
            records[index] = row
            state.update(status=row["status"], runtime_seconds=row["runtime_seconds"])
            monitor.committed(row)
        timings["coordinator_event_seconds"] += time.perf_counter() - started

    def tick():
        stop.check()
        checkpoint()
        monitor.publish()

    def event(kind, index, result):
        remember(kind, index, result)
        tick()
        details()

    checkpoint(force=True)
    monitor.publish(force=True)
    try:
        stop.check()
        installation = installation or detect_energyplus(settings.energyplus_exe)
        if selection is not None:
            cases = read_submission(directory, source, check=stop.check)
        plans = prepare_residential_cases(cases, catalog, mappings, assumptions, installation, paths,
                                          reuse=reuse, progress=monitor, check=stop.check, timings=timings)
        if not plans:
            raise ConfigurationError("A batch needs at least one valid case")
        if expected_signatures is not None and expected_signatures != [p["signature"] for p in plans]:
            raise ConfigurationError("Effective inputs changed after submission (engine, weather or generator); create a new reviewed experiment")
        pending = sum(plan["cached_result"] is None for plan in plans)
        limit = worker_limit(mode, workers, max(1, pending))
        manifest.update(max_workers=limit, pending_cases_at_start=pending, cases=[p["case"].to_dict() for p in plans],
                        input_signatures=[p["signature"] for p in plans],
                        case_states=[{"city": catalog["locations"][p["case"].city_id]["value"]["city"],
                                      "orientation_deg": p["case"].orientation_deg, "wall": p["case"].wall_id,
                                      "attic": p["case"].attic_r_ip, "status": "Queued", "runtime_seconds": None}
                                     for p in plans])
        checkpoint(force=True)
        monitor.phase("executing")
        details()
        stop.check()

        def execute(index):
            return execute_residential_case(plans[index], catalog, assumptions, paths, installation, settings, directory)

        coordinate_cases(plans, execute, limit, event, tick, on_drain=remember)
        stop.check()
    except BaseException as exc:
        phase = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        manifest.update(status=phase, interruption=f"{type(exc).__name__}: {exc}")
        try:
            checkpoint(force=True)
            monitor.phase(phase)
            export()
        except Exception:
            logger.exception("Could not finalize %s; individual records remain available", batch_id)
        raise

    monitor.phase("finalizing")
    try:
        frame = export()
        stop.check()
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
    runtimes = frame.runtime_seconds.dropna().tolist()
    summary = {"batch_id": batch_id, "mode": mode, "max_workers": limit, "requested_workers": requested_workers,
               "cpu_limits": limits, "pending_cases_at_start": pending, "total_cases": len(plans),
               "succeeded": len(frame) - data["failed_simulations"], "failed": data["failed_simulations"],
               "cached_cases": data["cached_configurations"], "newly_executed_cases": len(runtimes),
               "wall_clock_seconds": elapsed, "catalog_revision": catalog["workbook_sha256"],
               "research_validated": False, "sum_energyplus_runtime_seconds": sum(runtimes),
               "mean_energyplus_runtime_seconds": statistics.mean(runtimes) if runtimes else None,
               "median_energyplus_runtime_seconds": statistics.median(runtimes) if runtimes else None,
               "new_successful_simulations_per_minute": 60 * data["new_successful_simulations"] / elapsed,
               "completed_configurations_per_minute": 60 * len(frame) / elapsed,
               "case_set_signature": fingerprint(sorted(frame.input_signature.tolist())),
               "benchmark_eligible": not data["failed_simulations"] and not data["cached_configurations"]
                                     and len(runtimes) == len(frame),
               "csv_path": str(directory / "batch_results.csv"), "parquet_path": str(directory / "batch_results.parquet"),
               "preparation_wall_seconds": plans[0].get("preparation_wall_seconds", 0),
               "progress_seconds": monitor.seconds, "progress_bytes": monitor.bytes,
               "checkpoint_interval": settings.checkpoint_interval, "progress_interval": settings.progress_interval,
               **timings}
    stage_totals = {}
    for row in records.values():
        for key, value in json.loads(row.get("stage_timings_json", "{}")).items():
            if value is not None and not row["cached"]:
                stage_totals[key] = stage_totals.get(key, 0) + value
    summary["stage_timings_worker_seconds"] = stage_totals
    write_json(directory / "batch_summary.json", summary)
    return BatchOutcome(batch_id, directory, frame, summary)


def resume_residential_batch(directory, **kwargs):
    """New campaign attempt from immutable prior snapshots; valid finished cases are reused."""
    directory = Path(directory)
    manifest = json.loads((directory / "batch_manifest.json").read_text())
    if manifest.get("workflow") != "residential_v0":
        raise ConfigurationError("Resume requires a residential batch")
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
