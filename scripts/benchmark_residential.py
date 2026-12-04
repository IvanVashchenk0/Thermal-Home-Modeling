"""Measure residential orchestration and real record I/O using synthetic workers."""
import argparse
from collections import defaultdict
import ctypes
from functools import wraps
from itertools import islice
import json
from pathlib import Path
import os
import resource
import signal
import sqlite3
import sys
from threading import Event, Lock, Thread
import time

from thermal_home_modeling.config.mvp_config import MVPPaths
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.energyplus.installation import EnergyPlusInstallation
from thermal_home_modeling.energyplus.residential_native import _CONFIG, VARIABLES
from thermal_home_modeling.experiments import residential
from thermal_home_modeling.experiments.residential_native_design import enumerate_native_rows
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.utilities.files import file_digest, write_json


def rss_bytes():
    if sys.platform != "darwin":
        with Path("/proc/self/status").open() as handle:
            return next(int(line.split()[1]) * 1024 for line in handle if line.startswith("VmRSS:"))
    mach = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    task = ctypes.c_uint.in_dll(mach, "mach_task_self_")
    # MACH_TASK_BASIC_INFO consists of twelve 32-bit words. Resident size is the
    # second 64-bit field of the reply.
    buffer = (ctypes.c_uint64 * 6)()
    count = ctypes.c_uint32(12)
    if mach.task_info(task, 20, ctypes.byref(buffer), ctypes.byref(count)) != 0:
        raise OSError("task_info did not return resident memory")
    return buffer[1]


def benchmark_cache(directory, cases, paths, installation, worker_counts):
    from dataclasses import replace
    from thermal_home_modeling.catalogs.workbook import load_catalog
    from thermal_home_modeling.energyplus.residential_model import load_v0_configuration

    catalog = load_catalog()
    mappings, assumptions = load_v0_configuration()
    database = directory / "fixture.sql"
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            CREATE TABLE EnvironmentPeriods (EnvironmentPeriodIndex, EnvironmentType);
            INSERT INTO EnvironmentPeriods VALUES (1, 3);
            CREATE TABLE Time (TimeIndex, SimulationDays, EnvironmentPeriodIndex, WarmupFlag);
            INSERT INTO Time VALUES (1, 365, 1, 0);
            CREATE TABLE ReportDataDictionary (ReportDataDictionaryIndex, IsMeter, Type, KeyValue, Name, ReportingFrequency, Units);
            CREATE TABLE ReportData (ReportDataDictionaryIndex, TimeIndex, Value);
        """)
        for index, name in enumerate(VARIABLES.values(), 1):
            connection.execute("INSERT INTO ReportDataDictionary VALUES (?, 0, 'Sum', 'FIXTURE', ?, 'Run Period', 'J')",
                               (index, name))
            connection.execute("INSERT INTO ReportData VALUES (?, 1, 4567000000)", (index,))
    model_text = "ZoneHVAC:IdealLoadsAirSystem,FIXTURE;\n"
    sql_sha256 = file_digest(database)
    plans = residential.prepare_residential_cases(cases, catalog, mappings, assumptions, installation, paths, reuse=False)
    for plan in plans:
        case = plan["case"]
        simulation_id = "res_" + case.case_id[:32]
        output = paths.output / simulation_id
        raw = output / "energyplus"
        raw.mkdir(parents=True)
        os.link(database, raw / "eplusout.sql")
        (raw / "eplusout.err").write_text("")
        (raw / "eplusout.end").write_text("EnergyPlus Completed Successfully\n")
        model = paths.input / "generated" / simulation_id / "model.idf"
        model.parent.mkdir(parents=True)
        model.write_text(model_text)
        write_json(model.parent / "run_manifest.json", {"effective_inputs": plan["effective"]})
        write_json(model.parent / "simulation_input.json", case.to_dict())
        result = dict(simulation_id=simulation_id, input_signature=plan["signature"], success=True, cached=False,
                      inputs=case.to_dict(), city=case.city_id, climate_zone=5, generated_input=str(model),
                      output_directory=str(raw), result_path=str(output / "result.json"),
                      catalog_revision=catalog["workbook_sha256"], energyplus_version=installation.version,
                      outputs={name: dict(value=4.567e9, units="J", frequency="Run Period") for name in VARIABLES},
                      warnings=[], error_type=None, error_message=None, energyplus_runtime_seconds=0.02,
                      stage_timings={}, model_sha256=file_digest(model), sql_sha256=sql_sha256, return_code=0)
        write_json(output / "result.json", result)
    del plans

    def unexpected_run(*_args):
        raise AssertionError("The cache benchmark must reuse every synthetic fixture")

    residential.execute_residential_case = unexpected_run
    reports = []
    for workers in worker_counts:
        settings = replace(Settings.from_env(), cache_validation_workers=workers)
        outcome = residential.run_residential_batch(cases, workers=1, reuse=True, paths=paths,
            installation=installation, settings=settings, catalog=catalog, mappings=mappings, assumptions=assumptions)
        if outcome.summary["cached_cases"] != len(cases):
            raise AssertionError("Unexpected cache hit count")
        reports.append(outcome.summary)
        print(json.dumps({key: outcome.summary[key] for key in (
            "cache_validation_workers_requested", "cache_validation_workers_effective", "cached_cases",
            "cache_indexing_seconds", "cache_validation_seconds", "cache_timings_worker_seconds"
        )}), flush=True)
    write_json(directory / "cache_benchmark.json", reports)


def probe_progress(directory):
    """Reproduce the legacy scan and measure the new event accounting in isolation."""
    from thermal_home_modeling.experiments.residential_progress import ResidentialProgress

    reports = []
    result = {"success": True, "cached": False, "runtime_seconds": 0.02}
    for size in (4320, 41472, 414720):
        states = [{"status": "Queued"} for _ in range(size)]
        scans = 100
        started = time.perf_counter()
        for _ in range(scans):
            # The legacy code allocated this list even without a callback.
            statuses = [state["status"] for state in states]
        legacy = (time.perf_counter() - started) * 1000 / scans
        del states, statuses
        repeats = 10000
        monitor = ResidentialProgress(directory, size, 60, time.perf_counter())
        started = time.perf_counter()
        for _ in range(repeats):
            monitor.entered()
            monitor.committed(result)
        current = (time.perf_counter() - started) * 1000 / repeats
        reports.append(dict(configurations=size, legacy_scan_ms_per_event=legacy,
                            current_accounting_ms_per_start_and_completion=current))
    write_json(directory / "progress_probe.json", reports)
    print(json.dumps(reports))


def probe_scheduler(directory):
    """Measure refill order with identical artificial periodic callback delays."""
    reports = []
    for refill_before_callback in (False, True):
        maximum = 8
        count = 512
        busy = []
        completed = 0

        def execute(index):
            started = time.perf_counter()
            time.sleep(0.015)
            busy.append(time.perf_counter() - started)
            return index

        def pause(kind):
            if kind == "finished" and completed % 16 == 0:
                time.sleep(0.04)

        def event(kind, _index, _result):
            nonlocal completed
            if kind == "finished":
                completed += 1
            if not refill_before_callback:
                pause(kind)

        started = time.perf_counter()
        residential.coordinate_cases(range(count), execute, maximum, event, lambda: None,
                                      after_event=pause if refill_before_callback else None)
        elapsed = time.perf_counter() - started
        reports.append(dict(refill_before_callback=refill_before_callback, completed=completed,
                            elapsed_seconds=elapsed, worker_occupancy=sum(busy) / (maximum * elapsed)))
    write_json(directory / "scheduler_probe.json", reports)
    print(json.dumps(reports))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New scratch directory")
    parser.add_argument("--count", type=int, default=4320)
    parser.add_argument("--workers", type=int, default=36)
    parser.add_argument("--worker-seconds", type=float, default=0.02)
    parser.add_argument("--timebox", type=float, default=0, help="Seconds before interrupting this synthetic run")
    parser.add_argument("--window", type=float, default=5)
    parser.add_argument("--label", default="working tree")
    parser.add_argument("--cache-workers", type=int, nargs="+", help="Benchmark cache revalidation on shared synthetic fixtures")
    parser.add_argument("--progress-probe", action="store_true", help="Isolate legacy scanning and incremental accounting")
    parser.add_argument("--scheduler-probe", action="store_true", help="Isolate callback and worker refill order")
    args = parser.parse_args()
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    if args.progress_probe:
        probe_progress(directory)
        return
    if args.scheduler_probe:
        probe_scheduler(directory)
        return
    paths = MVPPaths(directory / "input", directory / "output")
    weather = directory / "fixture.epw"
    weather.write_text("Synthetic orchestration input. No EnergyPlus execution.\n")
    executable = directory / "fixture-executable"
    executable.write_text("Synthetic executable identity.\n")
    installation = EnergyPlusInstallation(executable, "26.2.0-synthetic", directory, directory, directory, weather, weather)
    digest = file_digest(weather)
    for city in _CONFIG["weather_sha256"]:
        _CONFIG["weather_sha256"][city] = digest

    class Cases:
        def __len__(self):
            return args.count

        def __iter__(self):
            for row in islice(enumerate_native_rows(), args.count):
                yield ResidentialInput(row["city"].lower().replace(" ", "_"), weather, row["house"], row["wall"],
                                       row["attic"], row["orient"], model_kind="v37", window_id=row["window"],
                                       wwr_percent=row["wwr"], case_id=row["case_id"],
                                       resolved_parameters=json.dumps(dict(ach50=3, hrv_eff=0.65, fndR=15, edge=0,
                                                                           attic_ach=1.5, gains_mult=1, heat_F=72,
                                                                           cool_F=75, vent_mult=1, mech_vent=True)))

    if args.cache_workers:
        benchmark_cache(directory, Cases(), paths, installation, args.cache_workers)
        return

    windows = defaultdict(lambda: dict(completions=0, busy_worker_seconds=0.0, coordinator_seconds=0.0))
    peaks = defaultdict(int)
    writes = defaultdict(lambda: dict(seconds=0.0, bytes=0, calls=0))
    summary = None
    phase = "preparation"
    execution_started = None
    run_started = time.perf_counter()
    phase_starts = {phase: run_started}
    phase_seconds = defaultdict(float)
    stats_lock = Lock()
    finished = Event()
    stop_requested = False

    def set_phase(next_phase):
        nonlocal phase, execution_started
        if phase == next_phase:
            return
        now = time.perf_counter()
        peaks[phase] = max(peaks[phase], rss_bytes())
        phase_seconds[phase] += now - phase_starts[phase]
        phase = next_phase
        phase_starts[phase] = now
        if phase == "execution":
            execution_started = now

    def sample():
        while not finished.is_set():
            observed_phase = phase
            try:
                peaks[observed_phase] = max(peaks[observed_phase], rss_bytes())
            except (ValueError, OSError, StopIteration):
                pass
            finished.wait(0.25)

    def request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    def check_stop():
        if stop_requested:
            raise KeyboardInterrupt("Synthetic benchmark timebox")

    def bucket(now):
        return max(0, int((now - execution_started) / args.window))

    def spend(start, end):
        first, last = bucket(start), bucket(end)
        with stats_lock:
            for index in range(first, last + 1):
                left = execution_started + index * args.window
                windows[index]["busy_worker_seconds"] += max(0, min(end, left + args.window) - max(start, left))

    def synthetic_case(plan, catalog, assumptions, selected_paths, installed, settings, batch):
        started = time.perf_counter()
        time.sleep(args.worker_seconds)
        case = plan["case"]
        case_id = case.case_id
        path = selected_paths.output / ("res_" + case_id[:32])
        model = selected_paths.input / "generated" / path.name / "model.idf"
        raw = path / "energyplus"
        result = dict(simulation_id=path.name, input_signature=plan["signature"], success=True, cached=False,
                      inputs=case.to_dict(), city=case.city_id, climate_zone=5, generated_input=str(model),
                      output_directory=str(raw), result_path=str(path / "result.json"),
                      catalog_revision=catalog["workbook_sha256"], energyplus_version=installed.version,
                      outputs={name: dict(value=4.567e9, units="J", frequency="Run Period") for name in VARIABLES},
                      warnings=["Synthetic warning used to approximate the result payload"],
                      error_type=None, error_message=None, energyplus_runtime_seconds=args.worker_seconds,
                      stage_timings=dict(energyplus_seconds=args.worker_seconds, model_generation_seconds=0.001,
                                         sqlite_parsing_seconds=0.004), model_sha256=digest, sql_sha256=digest,
                      campaign_snapshot=str(batch / "catalog_snapshot.json"), return_code=0)
        write_json(path / "result.json", result)
        spend(started, time.perf_counter())
        return result

    original_coordinate = residential.coordinate_cases
    original_write = residential.write_json
    export_name = "export_records" if hasattr(residential, "export_records") else "export_dataframe"
    original_export = getattr(residential, export_name)

    @wraps(original_export)
    def timed_export(*a, **kw):
        set_phase("export")
        now = time.perf_counter()
        result = original_export(*a, **kw)
        writes["export"]["seconds"] += time.perf_counter() - now
        if result:
            writes["export"]["bytes"] += sum(path.stat().st_size for path in result)
            writes["export"]["calls"] += 1
        return result

    setattr(residential, export_name, timed_export)

    @wraps(original_coordinate)
    def timed_coordinate(cases, execute, workers, on_event, on_tick, **kw):
        set_phase("execution")
        @wraps(on_event)
        def event(kind, index, result):
            now = time.perf_counter()
            try:
                on_event(kind, index, result)
            finally:
                interval = windows[bucket(now)]
                interval["coordinator_seconds"] += time.perf_counter() - now
                if kind == "finished":
                    interval["completions"] += 1
            check_stop()
        @wraps(on_tick)
        def tick():
            now = time.perf_counter()
            try:
                on_tick()
            finally:
                windows[bucket(now)]["coordinator_seconds"] += time.perf_counter() - now
            check_stop()
        if callback := kw.get("after_event"):
            def after_event(kind):
                now = time.perf_counter()
                try:
                    callback(kind)
                finally:
                    windows[bucket(now)]["coordinator_seconds"] += time.perf_counter() - now
            kw["after_event"] = after_event
        return original_coordinate(cases, execute, workers, event, tick, **kw)

    def timed_write(path, value, **kw):
        if path.name in ("batch_manifest.json", "progress.json", "case_plan.jsonl"):
            started = time.perf_counter()
            original_write(path, value, **kw)
            sample = writes[path.name]
            sample["seconds"] += time.perf_counter() - started
            sample["bytes"] += path.stat().st_size
            sample["calls"] += 1
        else:
            original_write(path, value, **kw)

    residential.coordinate_cases = timed_coordinate
    residential.execute_residential_case = synthetic_case
    residential.write_json = timed_write
    if hasattr(residential, "ResidentialProgress"):
        original_phase = residential.ResidentialProgress.phase
        def tracked_phase(self, name):
            if name == "finalizing":
                set_phase("export")
            return original_phase(self, name)
        residential.ResidentialProgress.phase = tracked_phase
        from thermal_home_modeling.experiments import residential_progress
        residential_progress.write_json = timed_write
    if hasattr(residential, "write_plan"):
        original_plan = residential.write_plan
        def timed_plan(batch, *a, **kw):
            now = time.perf_counter()
            result = original_plan(batch, *a, **kw)
            writes["case_plan.jsonl"] = dict(seconds=time.perf_counter() - now,
                                            bytes=(batch / "case_plan.jsonl").stat().st_size, calls=1)
            return result
        residential.write_plan = timed_plan
    sampler = Thread(target=sample, daemon=True)
    sampler.start()
    signal.signal(signal.SIGALRM, request_stop)
    if args.timebox:
        signal.setitimer(signal.ITIMER_REAL, args.timebox)
    try:
        options = {}
        if hasattr(residential, "CampaignStop"):
            options["stop"] = residential.CampaignStop(lambda: stop_requested)
        outcome = residential.run_residential_batch(Cases(), workers=args.workers, reuse=False, paths=paths,
                                                     installation=installation, settings=Settings.from_env(), **options)
        summary = outcome.summary
    except KeyboardInterrupt:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        measured = time.perf_counter()
        finished.set()
        sampler.join()
        peaks[phase] = max(peaks[phase], rss_bytes())
        phase_seconds[phase] += measured - phase_starts[phase]
        rusage = resource.getrusage(resource.RUSAGE_SELF)
        lifetime_peak = rusage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        limit = (summary or {}).get("max_workers", min(args.workers, residential.worker_limit("parallel", args.workers, args.count)))
        completed = 0
        measured_windows = []
        for index, values in sorted(windows.items()):
            window_elapsed = min(args.window, max(0, phase_seconds["execution"] - index * args.window))
            completed_before = completed
            completed += values["completions"]
            measured_windows.append(dict(values, index=index, start_second=index * args.window,
                completed_through=completed, coordinator_ms_per_result=(
                    1000 * values["coordinator_seconds"] / values["completions"] if values["completions"] else None
                ), worker_occupancy=(values["busy_worker_seconds"] / (window_elapsed * limit) if window_elapsed else None),
                backlog_window=(window_elapsed == args.window and completed_before < args.count - limit
                                and completed <= args.count - limit)))
        report = dict(label=args.label, count=args.count, completed=completed, timeboxed=stop_requested,
                      worker_limit=limit, phase_seconds=dict(phase_seconds), phase_peak_rss_bytes=dict(peaks),
                      lifetime_peak_rss_bytes=lifetime_peak, writes=dict(writes), windows=measured_windows, summary=summary)
        write_json(directory / "benchmark.json", report)
        print(json.dumps({key: report[key] for key in (
            "label", "count", "completed", "timeboxed", "phase_seconds", "phase_peak_rss_bytes", "writes"
        )}))


if __name__ == "__main__":
    main()
