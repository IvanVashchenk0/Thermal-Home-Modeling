"""Compact commit ordering, quota drain, and native campaign data integrity."""

from itertools import islice
import json
from pathlib import Path
import threading
import time
from unittest.mock import Mock

import pyarrow.parquet as pq
import pytest

from test_residential import demo, residential
from thermal_home_modeling.energyplus.residential_native import VARIABLES, _CONFIG
from thermal_home_modeling.errors import StorageError
from thermal_home_modeling.experiments import residential as pipeline
from thermal_home_modeling.experiments import residential_native_design as design
from thermal_home_modeling.storage import residential_quota as quota
from thermal_home_modeling.storage.residential_campaign import read_manifest, write_record
from thermal_home_modeling.storage.residential_consolidation import consolidate_native_batches
from thermal_home_modeling.storage.residential_integrity import recover_exports, verify_batch
from thermal_home_modeling.utilities.files import file_digest, fingerprint, read_json, write_json


@pytest.fixture
def native(residential, monkeypatch, tmp_path):
    options, runner, _ = residential
    rows = list(islice(design.enumerate_native_rows(), 8))
    city = rows[0]["city"]
    weather = tmp_path / _CONFIG["CITIES"][city]["epw"]
    weather.write_bytes(options["installation"].weather_file.read_bytes())
    monkeypatch.setitem(_CONFIG["weather_sha256"], city, file_digest(weather))
    selection = tmp_path / "source"
    design.write_native_selection(selection, rows, {}, algorithm="test")
    cases = design.native_cases(selection / "selected_cases.csv", tmp_path)

    def outputs(raw, generated):
        assert (raw / "eplusout.sql").is_file() and generated.is_file()
        return {field: dict(value=1234.0 + index, units="J", frequency="Run Period")
                for index, field in enumerate(VARIABLES)}

    monkeypatch.setattr(pipeline, "case_outputs", outputs)
    return options, runner, cases, rows


def resume_options(options):
    return {key: value for key, value in options.items() if key not in ("catalog", "mappings", "assumptions")}


def test_compact_cleanup_follows_both_commits_and_reuses_results(native, monkeypatch):
    options, runner, cases, _ = native
    prune = pipeline.prune_compact_artifacts
    batch = options["paths"].output / "batches" / "compact_test"
    checked = []

    def check_then_prune(paths, result):
        assert threading.current_thread().name.startswith("energyplus-case")
        result_path = Path(result["result_path"])
        assert result_path.is_file() and Path(result["generated_input"]).is_file()
        assert any(read_json(record)["simulation_id"] == result["simulation_id"]
                   for record in (batch / "records").glob("*.json.gz"))
        checked.append(result_path)
        prune(paths, result)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "prune_compact_artifacts", check_then_prune)
        pipeline.run_residential_batch(cases[:2], batch_directory=batch, retention="compact", **options)
    assert len(checked) == 2
    for result_path in checked:
        assert result_path.name == "result.json.gz" and result_path.read_bytes().startswith(b"\x1f\x8b")
        result = read_json(result_path)
        assert not Path(result["generated_input"]).parent.exists()
        assert not Path(result["output_directory"]).exists()
        assert result["execution"]["return_code"] == 0
    report = verify_batch(batch)
    assert report["complete"] and report["verification_mode"] == "compact_records"
    (batch / "batch_results.parquet").unlink()
    assert recover_exports(batch)["complete"]
    resumed = pipeline.resume_residential_batch(batch, **resume_options(options))
    assert resumed.summary["cached_cases"] == 2 and runner.run.call_count == 2
    assert verify_batch(resumed.directory)["complete"]
    full = pipeline.run_residential_batch(cases[:2], **options)
    assert full.summary["cached_cases"] == 0 and runner.run.call_count == 4
    assert len(list((full.directory / "records").glob("*.json"))) == 2
    assert verify_batch(full.directory)["verification_mode"] == "full_raw_artifacts"


@pytest.mark.parametrize("during_cleanup", [False, True])
def test_interrupted_compact_commit_resumes_and_prunes(native, monkeypatch, during_cleanup):
    options, runner, cases, _ = native
    batch = options["paths"].output / "batches" / "interrupted"

    def interrupt(*_args, **_kwargs):
        raise OSError("interrupted durable write or deletion")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "prune_compact_artifacts" if during_cleanup else "write_record", interrupt)
        with pytest.raises((OSError, StorageError), match="interrupted durable write or deletion"):
            pipeline.run_residential_batch(cases[:1], batch_directory=batch, retention="compact", **options)
    result = read_json(next(options["paths"].output.glob("res_*/result.json.gz")))
    assert Path(result["generated_input"]).exists()
    assert Path(result["output_directory"]).exists()
    assert len(list((batch / "records").glob("*.json.gz"))) == int(during_cleanup)
    resumed = pipeline.resume_residential_batch(batch, **resume_options(options))
    assert resumed.summary["cached_cases"] == 1 and runner.run.call_count == 1
    assert not Path(result["generated_input"]).parent.exists() and not Path(result["output_directory"]).exists()
    assert verify_batch(resumed.directory)["complete"]


def test_failed_compact_run_keeps_diagnostics(native, monkeypatch):
    options, _, cases, _ = native

    def bad_output(*_):
        raise ValueError("Annual SQLite metric is missing")

    monkeypatch.setattr(pipeline, "case_outputs", bad_output)
    outcome = pipeline.run_residential_batch(cases[:1], retention="compact", **options)
    result = read_json(next(options["paths"].output.glob("res_*/result.json.gz")))
    assert outcome.summary["failed"] == 1
    assert Path(result["generated_input"]).is_file()
    assert (Path(result["output_directory"]) / "eplusout.err").is_file()
    assert "Annual SQLite metric is missing" in result["error_message"]
    assert not verify_batch(outcome.directory)["complete"]


def test_compact_checksum_and_index_integrity(native):
    options, runner, cases, _ = native
    outcome = pipeline.run_residential_batch(cases[:1], retention="compact", **options)
    path = next(options["paths"].output.glob("res_*/result.json.gz"))
    result = read_json(path)
    result["outputs"]["zone_heating_j"]["value"] += 1
    write_json(path, result)
    report = verify_batch(outcome.directory)
    assert not report["complete"] and any("result checksum" in error for error in report["errors"])
    with pytest.raises(StorageError, match="result checksum"):
        recover_exports(outcome.directory)
    resumed = pipeline.resume_residential_batch(outcome.directory, **resume_options(options))
    assert resumed.summary["cached_cases"] == 0 and runner.run.call_count == 2
    indexed = next((resumed.directory / "records").glob("*.json.gz"))
    row = read_json(indexed)
    row.pop("record_sha256")
    row["warning_count"] += 1
    write_record(resumed.directory, 0, row, compress=True)
    report = verify_batch(resumed.directory)
    assert any("differs from indexed record" in error for error in report["errors"])


def test_mixed_legacy_and_gzip_compact_records_recover_and_resume(native):
    options, runner, cases, _ = native
    outcome = pipeline.run_residential_batch(cases[:2], retention="compact", **options)
    indexed = outcome.directory / "records" / "00000000.json.gz"
    row = read_json(indexed)
    source = Path(row["result_path"])
    legacy = source.with_suffix("")
    result = read_json(source)
    result.pop("record_sha256")
    result["result_path"] = row["result_path"] = str(legacy)
    write_json(legacy, dict(result, record_sha256=fingerprint(result)))
    row.pop("record_sha256")
    write_record(outcome.directory, 0, row)
    with pytest.raises(StorageError, match="duplicate record index"):
        recover_exports(outcome.directory)
    source.unlink()
    indexed.unlink()

    assert recover_exports(outcome.directory)["complete"]
    resumed = pipeline.resume_residential_batch(outcome.directory, **resume_options(options))
    assert resumed.summary["cached_cases"] == 2 and runner.run.call_count == 2
    assert len(list((resumed.directory / "records").glob("*.json.gz"))) == 2
    assert verify_batch(resumed.directory)["complete"]


def test_truncated_gzip_result_fails_verification_and_cache_reuse(native):
    options, runner, cases, _ = native
    outcome = pipeline.run_residential_batch(cases[:1], retention="compact", **options)
    result_path = next(options["paths"].output.glob("res_*/result.json.gz"))
    result_path.write_bytes(result_path.read_bytes()[:-8])
    report = verify_batch(outcome.directory)
    assert not report["complete"] and any("Invalid gzip record" in error for error in report["errors"])
    resumed = pipeline.resume_residential_batch(outcome.directory, **resume_options(options))
    assert resumed.summary["cached_cases"] == 0 and runner.run.call_count == 2


def test_quota_monitor_drains_active_worker_and_defers_exports(native, monkeypatch):
    options, runner, cases, _ = native
    active = threading.Event()
    monitor = quota.QuotaMonitor("userfs", 1024, interval=0.01)
    initial_run = runner.run

    def complete_after_quota_signal(*args, **kwargs):
        active.set()
        deadline = time.monotonic() + 5
        while not monitor.state.get("stop_reason"):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return initial_run(*args, **kwargs)

    monkeypatch.setattr(quota, "quota_used_bytes", lambda _: 2048 if active.is_set() else 512)
    monkeypatch.setattr(pipeline, "QuotaMonitor", lambda *_: monitor)
    runner.run = Mock(side_effect=complete_after_quota_signal)
    batch = options["paths"].output / "batches" / "quota"
    with pytest.raises(quota.QuotaPause, match="Quota stop threshold reached"):
        pipeline.run_residential_batch(cases, retention="compact", batch_directory=batch, workers=1,
                                       quota_filesystem="userfs", quota_stop_bytes=1024, **options)
    progress = json.loads((batch / "progress.json").read_text())
    assert progress["quota"]["used_bytes"] == 2048
    assert progress["phase"] == "interrupted" and progress["completed_configurations"] == 1
    assert runner.run.call_count == 1
    assert not (batch / "batch_results.csv").exists()
    assert read_manifest(batch)["execution_settings"]["quota_stop_bytes"] == 1024
    report = recover_exports(batch)
    assert report["indexed_records"] == 1 and not report["complete"]


@pytest.mark.parametrize("gpfs_installed", [False, True])
def test_linux_quota_parsing_and_invalid_readings(monkeypatch, gpfs_installed):
    from subprocess import CompletedProcess

    output = "Filesystem blocks quota limit grace files quota limit\nuserfs 26* 20 30 none 4 0 0\n"
    monkeypatch.setattr(quota.os, "access", lambda *_: gpfs_installed)

    def run(command, **_options):
        if command[0] == quota.GPFS_QUOTA:
            return CompletedProcess(command, 1, "", "Not a GPFS filesystem")
        return CompletedProcess(command, 1, output, "")

    monkeypatch.setattr(quota.subprocess, "run", run)
    assert quota.quota_used_bytes("userfs") == 26 * 1024
    with pytest.raises(ValueError, match="numeric quota row"):
        quota.quota_used_bytes("unmatched")
    monitor = quota.QuotaMonitor("unmatched", 4096)
    monitor._sample()
    monitor.check()
    monitor._sample()
    with pytest.raises(quota.QuotaPause, match="Quota readings unavailable"):
        monitor.check()


@pytest.mark.parametrize("rows, expected", [
    ("fs7700 root USR 107518976 209715200 262144000 1321600 none", 107518976 * 1024),
    ("fs7700 root GRP 10 20 30 0 none\nfs7701 root USR 5 20 30 0 none", None),
    ("fs7700 root USR unknown 209715200 262144000 1321600 none", None),
    ("fs7700 root USR 107518976 209715200 262144000 1321600 none\n"
     "fs7700 other USR 42 209715200 262144000 0 none", None),
])
def test_talon_gpfs_user_quota(monkeypatch, rows, expected):
    from subprocess import CompletedProcess

    header = "Filesystem Fileset type       KB       quota       limit   in_doubt grace"
    command = (quota.GPFS_QUOTA, "-u", "talon-user", "fs7700")
    monkeypatch.setenv("USER", "talon-user")
    monkeypatch.setattr(quota.os, "access", lambda path, _: path == quota.GPFS_QUOTA)
    run = Mock(return_value=CompletedProcess(command, 0, f"{header}\n{rows}\n", ""))
    monkeypatch.setattr(quota.subprocess, "run", run)

    if expected is None:
        with pytest.raises(ValueError, match="numeric quota row"):
            quota.quota_used_bytes("fs7700")
    else:
        assert quota.quota_used_bytes("fs7700") == expected
    assert run.call_count == 1 and run.call_args.args == (command,)


def test_native_complement_and_consolidation(native, monkeypatch, tmp_path):
    options, _, _, rows = native
    original = tmp_path / "original"
    source = design.write_native_selection(original, rows[:2], {}, algorithm="test")
    monkeypatch.setattr(design, "ORIGINAL_SELECTION_SHA256", source["selected_cases_sha256"])
    monkeypatch.setattr(design, "MATRIX_COUNT", len(rows))
    monkeypatch.setattr(design, "ORIGINAL_COUNT", 2)
    monkeypatch.setattr(design, "native_count", lambda: len(rows))
    monkeypatch.setattr(design, "enumerate_native_rows", lambda: iter(rows))
    destination, repeat = tmp_path / "complement", tmp_path / "repeat"
    report = design.write_native_complement(original / "selected_cases.csv", destination, 3)
    assert design.write_native_complement(original / "selected_cases.csv", repeat, 3) == report
    assert report["complete_coverage"] and report["overlap_count"] == 0
    assert report["remaining_count"] == 6 and [shard["count"] for shard in report["shards"]] == [2, 2, 2]
    shard_dirs = [destination / shard["directory"] for shard in report["shards"]]
    sequences = []
    for directory in (original, *shard_dirs):
        cases = design.native_cases(directory / "selected_cases.csv", tmp_path)
        sequences.append({case.case_id for case in cases})
    assert len(set.union(*sequences)) == sum(map(len, sequences)) == 8

    batches = [
        pipeline.run_residential_batch(None, selection=directory / "selected_cases.csv",
                                       weather_root=tmp_path, retention="full" if index == 0 else "compact", **options)
        for index, directory in enumerate((original, *shard_dirs))
    ]
    consolidated = tmp_path / "final"
    sources = [batch.directory for batch in batches[1:]]
    audit = consolidate_native_batches(batches[0].directory, sources, consolidated)
    assert audit["count"] == 8 and audit["complete"]
    parquet = pq.read_table(consolidated / "batch_results.parquet").to_pylist()
    assert {row["case_id"] for row in parquet} == set.union(*sequences)
    assert {row["artifact_retention"] for row in parquet} == {"full", "compact"}
    with pytest.raises(StorageError, match="coverage is incomplete"):
        consolidate_native_batches(batches[0].directory, sources[:2], tmp_path / "incomplete")
    assert not (tmp_path / "incomplete").exists()
    duplicate = pipeline.run_residential_batch(None, selection=shard_dirs[0] / "selected_cases.csv",
                                               weather_root=tmp_path, retention="compact", **options)
    with pytest.raises(StorageError, match="Duplicate configuration"):
        consolidate_native_batches(batches[0].directory, [*sources, duplicate.directory], tmp_path / "duplicate")
    identity = pipeline._input_identity
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_input_identity", lambda engine: (*identity(engine)[:3], "a" * 64))
        changed = pipeline.run_residential_batch(None, selection=shard_dirs[-1] / "selected_cases.csv",
                                                 weather_root=tmp_path, retention="compact", **options)
    with pytest.raises(StorageError, match="Inconsistent model provenance"):
        consolidate_native_batches(batches[0].directory, [*sources[:2], changed.directory], tmp_path / "provenance")
    with (original / "selected_cases.csv").open("a") as file:
        file.write("\n")
    with pytest.raises(ValueError, match="checksum"):
        design.write_native_complement(original / "selected_cases.csv", tmp_path / "changed", 2)
