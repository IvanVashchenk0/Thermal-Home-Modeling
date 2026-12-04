"""Measure residential orchestration and real record I/O using synthetic workers."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from itertools import islice
import json
from pathlib import Path
import os
import resource
import signal
import subprocess
import sys
from threading import Event, Thread
import time

from thermal_home_modeling.config.mvp_config import MVPPaths
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.energyplus.installation import EnergyPlusInstallation
from thermal_home_modeling.energyplus.residential_native import _CONFIG, VARIABLES
from thermal_home_modeling.experiments import residential
from thermal_home_modeling.experiments.residential_native_design import enumerate_native_rows
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.utilities.files import fingerprint, file_digest, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New scratch directory")
    parser.add_argument("--count", type=int, default=4320)
    parser.add_argument("--workers", type=int, default=36)
    parser.add_argument("--worker-seconds", type=float, default=0.02)
    parser.add_argument("--timebox", type=float, default=0, help="Seconds before interrupting this synthetic run")
    parser.add_argument("--window", type=float, default=5)
    parser.add_argument("--label", default="working tree")
    args = parser.parse_args()
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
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

    windows = defaultdict(lambda: dict(completions=0, busy_worker_seconds=0.0, coordinator_seconds=0.0))
    peaks = defaultdict(int)
    writes = defaultdict(lambda: dict(seconds=0.0, bytes=0, calls=0))
    summary = None
    phase = "preparation"
    execution_started = None
    run_started = time.perf_counter()
    phase_starts = {phase: run_started}
    phase_seconds = defaultdict(float)
    root_pid = os.getpid()
    finished = Event()
    stop_requested = False

    def set_phase(next_phase):
        nonlocal phase, execution_started
        if phase == next_phase:
            return
        now = time.perf_counter()
        phase_seconds[phase] += now - phase_starts[phase]
        phase = next_phase
        phase_starts[phase] = now
        if phase == "execution":
            execution_started = now

    def sample():
        while not finished.is_set():
            observed_phase = phase
            try:
                rss = subprocess.check_output(("ps", "-o", "rss=", "-p", str(root_pid)), text=True)
                peaks[observed_phase] = max(peaks[observed_phase], int(rss.strip()) * 1024)
            except (ValueError, OSError, subprocess.SubprocessError):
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

    originals = {name: getattr(residential, name) for name in (
        "coordinate_cases", "execute_residential_case", "export_dataframe", "write_json"
    )} if hasattr(residential, "export_dataframe") else {}
    original_coordinate = residential.coordinate_cases
    original_write = residential.write_json
    original_export = getattr(residential, "export_dataframe", None)
    if original_export:
        @wraps(original_export)
        def timed_export(*a, **kw):
            set_phase("export")
            now = time.perf_counter()
            result = original_export(*a, **kw)
            writes["export"]["seconds"] += time.perf_counter() - now
            writes["export"]["bytes"] += sum(path.stat().st_size for path in result)
            writes["export"]["calls"] += 1
            return result
        residential.export_dataframe = timed_export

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
    sampler = Thread(target=sample, daemon=True)
    sampler.start()
    signal.signal(signal.SIGALRM, request_stop)
    if args.timebox:
        signal.setitimer(signal.ITIMER_REAL, args.timebox)
    try:
        # Baseline checks truthiness/len and materializes its own plan.
        outcome = residential.run_residential_batch(Cases(), workers=args.workers, reuse=False, paths=paths,
                                                     installation=installation, settings=Settings.from_env())
        summary = outcome.summary
    except KeyboardInterrupt:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        measured = time.perf_counter()
        finished.set()
        sampler.join()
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
