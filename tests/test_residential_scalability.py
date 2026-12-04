"""Tests for campaign submission durability and lightweight orchestration."""
import json

import pytest

from test_residential import residential, demo
from thermal_home_modeling.config.settings import Settings
from thermal_home_modeling.errors import ConfigurationError
from thermal_home_modeling.experiments import residential as pipeline
from thermal_home_modeling.experiments.residential_progress import CampaignStop


@pytest.mark.parametrize("value", ["", "0", "-1", "nan", "inf", "invalid"])
def test_invalid_checkpoint_interval(tmp_path, monkeypatch, value):
    monkeypatch.setenv("THM_CHECKPOINT_INTERVAL", value)
    with pytest.raises(ConfigurationError, match="THM_CHECKPOINT_INTERVAL"):
        Settings.from_env(tmp_path)


def test_intervals_resolve_in_one_place(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("THM_CHECKPOINT_INTERVAL=12\nTHM_PROGRESS_INTERVAL=2\n")
    monkeypatch.setenv("THM_CHECKPOINT_INTERVAL", "9")
    settings = Settings.from_env(tmp_path, checkpoint_interval=1)
    assert settings.checkpoint_interval == 1
    assert settings.progress_interval == 2


def test_initialization_interruption_can_resume_submission(residential):
    args, runner, cases = residential
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_residential_batch(cases, stop=CampaignStop(lambda: True), **args)
    batch = next((args["paths"].output / "batches").iterdir())
    progress = json.loads((batch / "progress.json").read_text())
    assert progress["phase"] == "interrupted"
    assert progress["requested_configurations"] == len(cases)
    assert runner.run.call_count == 0
    outcome = pipeline.resume_residential_batch(
        batch, **{key: value for key, value in args.items() if key not in ("catalog", "mappings", "assumptions")}
    )
    assert outcome.summary["succeeded"] == len(cases)


def test_cache_validation_progress_and_interrupt(residential):
    args, runner, cases = residential
    pipeline.run_residential_batch(cases[:2], **args)
    batch = args["paths"].output / "batches" / "residential_interrupted"
    seen = []
    def stop_after_validation_starts():
        path = batch / "progress.json"
        if path.exists():
            progress = json.loads(path.read_text())
            if progress["phase"] == "cache_validation":
                seen.append(progress)
                return True
        return False
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_residential_batch(cases[:2], batch_directory=batch,
                                       stop=CampaignStop(stop_after_validation_starts), **args)
    assert seen[0]["cache_validation_total_cases"] == 2
    assert seen[0]["estimated_remaining_execution_seconds"] is None
    restored = pipeline.resume_residential_batch(
        batch, **{k: value for k, value in args.items() if k not in ("catalog", "mappings", "assumptions")}
    )
    assert restored.summary["cached_cases"] == 2
    assert runner.run.call_count == 2


@pytest.mark.parametrize("workers", [1, 4])
def test_cache_workers_choose_same_valid_candidate(residential, workers):
    from dataclasses import replace
    from pathlib import Path
    from thermal_home_modeling.storage.residential_integrity import verify_batch

    args, runner, cases = residential
    first = pipeline.run_residential_batch(cases[:2], reuse=False, **args)
    later = pipeline.run_residential_batch(cases[:2], reuse=False, **args)
    (Path(later.frame.iloc[0].output_directory) / "eplusout.end").write_text("damaged")
    args["settings"] = replace(args["settings"], cache_validation_workers=workers)
    restored = pipeline.run_residential_batch(cases[:2], **args)
    assert restored.frame.simulation_id.tolist() == [first.frame.iloc[0].simulation_id, later.frame.iloc[1].simulation_id]
    assert runner.run.call_count == 4
    assert verify_batch(restored.directory)["complete"]
    progress = json.loads((restored.directory / "progress.json").read_text())
    assert progress["cache_candidates_checked"] == 3
    assert progress["rejected_cache_candidates"] == 1
    assert progress["accepted_cache_hits"] == progress["cached_configurations"] == 2
    assert progress["newly_executed_simulations"] == 0


def test_versioned_records_and_plan_detect_corruption(residential):
    from thermal_home_modeling.errors import StorageError
    from thermal_home_modeling.storage.residential_campaign import write_record
    from thermal_home_modeling.storage.residential_integrity import verify_batch

    args, _, cases = residential
    batch = pipeline.run_residential_batch(cases[:2], **args)
    record = batch.directory / "records" / "00000000.json"
    row = json.loads(record.read_text())
    row["heating_load_j"] += 1
    record.write_text(json.dumps(row))
    with pytest.raises(StorageError, match="record checksum"):
        verify_batch(batch.directory)
    row.pop("record_sha256")
    row["input_signature"] = "incorrect"
    write_record(batch.directory, 0, row)
    with pytest.raises(StorageError, match="record identity"):
        verify_batch(batch.directory)
    plan = batch.directory / "case_plan.jsonl"
    plan.write_bytes(plan.read_bytes() + b"\n")
    with pytest.raises(StorageError, match="case plan checksum"):
        verify_batch(batch.directory)


@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGUSR1", "SIGTERM"])
def test_batch_signals_stop_scheduling_and_drain(signal_name):
    import os
    import signal
    import subprocess
    import sys

    source = """
import time
from thermal_home_modeling.experiments.coordinator import coordinate_cases
from thermal_home_modeling.experiments.residential_progress import CampaignStop
completed = []
def execute(index):
    time.sleep(0.25)
    return index
def remember(event, index, result):
    if event == "started":
        print("started", flush=True)
    else:
        completed.append(result)
with CampaignStop() as stop:
    try:
        coordinate_cases(range(10), execute, 1, remember, lambda: None,
                         check_stop=stop.check, on_drain=remember)
    except KeyboardInterrupt:
        print(completed, flush=True)
        raise SystemExit(130)
"""
    with subprocess.Popen([sys.executable, "-c", source], stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout.readline().strip() == "started"
        os.kill(process.pid, getattr(signal, signal_name))
        output, _ = process.communicate(timeout=10)
        assert process.returncode == 130
        assert output.strip() == "[0]"


def test_refills_before_running_periodic_callback():
    import threading
    from thermal_home_modeling.experiments.coordinator import coordinate_cases

    replacement = threading.Event()
    completed = []

    def execute(index):
        if index == 1:
            replacement.set()
        return index

    def remember(kind, index, result):
        if kind == "finished":
            completed.append(result)

    def after_event(kind):
        if kind == "finished" and completed == [0]:
            assert replacement.wait(timeout=3)

    coordinate_cases(range(2), execute, 1, remember, lambda: None, after_event=after_event)
    assert completed == [0, 1]


def test_chunked_exports_match_whole_frame_with_late_failure(residential, monkeypatch):
    import pandas as pd
    from thermal_home_modeling.storage import residential_campaign as storage
    from thermal_home_modeling.storage.residential_integrity import verify_batch

    args, runner, cases = residential
    original = runner.run.side_effect

    def execute(model, *other, **kwargs):
        if json.loads(model.read_text())["Building"]["Residential V0"]["north_axis"] == 90:
            raise OSError("Synthetic late failure")
        return original(model, *other, **kwargs)

    runner.run.side_effect = execute
    monkeypatch.setattr(storage, "CHUNK_ROWS", 1)
    batch = pipeline.run_residential_batch(cases[:2], mode="sequential", **args)
    manifest = storage.read_manifest(batch.directory)
    expected = storage.frame_for_rows(list(storage.iter_records(batch.directory, manifest)))
    pd.testing.assert_frame_equal(batch.frame, expected)
    assert batch.frame.success.tolist() == [True, False]
    report = verify_batch(batch.directory)
    assert report["failed_simulations"] == [batch.frame.iloc[1].simulation_id]
    assert report["errors"] == ["1 simulations failed"]


def test_stop_after_first_cache_hit_retains_committed_record(residential, monkeypatch):
    from dataclasses import replace
    from threading import Event
    from thermal_home_modeling.storage.residential_integrity import recover_exports

    args, runner, cases = residential
    pipeline.run_residential_batch(cases[:2], reuse=False, **args)
    args["settings"] = replace(args["settings"], cache_validation_workers=1)
    batch = args["paths"].output / "batches" / "residential_partial_cache"
    stopped = Event()
    original = pipeline._validate_candidates

    def validate(*call, **options):
        result = original(*call, **options)
        if result[0]:
            stopped.set()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_validate_candidates", validate)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run_residential_batch(cases[:2], batch_directory=batch, stop=CampaignStop(stopped.is_set), **args)
    assert runner.run.call_count == 2
    report = recover_exports(batch)
    assert report["indexed_records"] == 1 and not report["complete"]
    resumed = pipeline.resume_residential_batch(
        batch, **{key: value for key, value in args.items() if key not in ("catalog", "mappings", "assumptions")}
    )
    assert resumed.summary["cached_cases"] == 2 and runner.run.call_count == 2


def test_frozen_native_submission_survives_original_path_change(residential, tmp_path):
    import csv
    from thermal_home_modeling.experiments.residential_native_design import enumerate_native_rows
    from thermal_home_modeling.storage.residential_campaign import check_artifacts, read_manifest
    from thermal_home_modeling.storage.residential_submission import iter_submission
    from thermal_home_modeling.utilities.files import file_digest, write_json

    args, runner, _ = residential
    case = dict(next(enumerate_native_rows()), parameters="{}")
    selection = tmp_path / "selected_cases.csv"
    with selection.open("w", newline="") as handle:
        csv.DictWriter(handle, fieldnames=list(case)).writeheader()
        csv.DictWriter(handle, fieldnames=list(case)).writerow(case)
    digest = file_digest(selection)
    write_json(tmp_path / "pilot_spec.json", {"count": 1, "selected_cases_sha256": digest})
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_residential_batch(None, selection=selection, weather_root=tmp_path,
                                       stop=CampaignStop(lambda: True), **args)
    batch = next((args["paths"].output / "batches").iterdir())
    selection.rename(tmp_path / "moved.csv")
    manifest = read_manifest(batch)
    check_artifacts(batch, manifest)
    assert "case_plan_sha256" not in manifest
    assert file_digest(batch / "selected_cases.csv") == digest
    assert [row.case_id for row in iter_submission(batch)] == [case["case_id"]]
    assert runner.run.call_count == 0


def test_fresh_campaign_skips_cache_index(residential, monkeypatch):
    args, runner, cases = residential

    def forbidden(*_args, **_kwargs):
        pytest.fail("Fresh campaigns must not touch the cache index")

    monkeypatch.setattr(pipeline, "_cache_index", forbidden)
    outcome = pipeline.run_residential_batch(cases[:1], reuse=False, **args)
    assert outcome.summary["cached_cases"] == 0
    assert outcome.summary["cache_indexing_seconds"] == 0
    assert runner.run.call_count == 1


def test_coordinator_propagates_worker_error_and_drains_other_result():
    import threading
    from thermal_home_modeling.experiments.coordinator import coordinate_cases

    other_started = threading.Event()
    release = threading.Event()
    executed = []
    drained = []

    def execute(index):
        executed.append(index)
        if index == 0:
            assert other_started.wait(timeout=3)
            raise RuntimeError("primary worker error")
        other_started.set()
        assert release.wait(timeout=3)
        return index

    def drain(kind, _index, result):
        if kind == "finished":
            drained.append(result)

    with pytest.raises(RuntimeError, match="primary worker error"):
        coordinate_cases(range(3), execute, 2, lambda *_: None, lambda: None,
                         on_drain=drain, on_stopping=release.set)
    assert sorted(executed) == [0, 1]
    assert drained == [1]
