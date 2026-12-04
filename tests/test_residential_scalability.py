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
