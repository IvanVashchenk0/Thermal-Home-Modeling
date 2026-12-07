"""Constant-time residential campaign accounting and cooperative stop requests."""
from datetime import datetime, timezone
import logging
import os
import signal
import time

from thermal_home_modeling.utilities.files import write_json

logger = logging.getLogger(__name__)


class CampaignStop:
    def __init__(self, requested=None):
        self.signal = None
        self.requested = requested
        self.previous = {}

    def __enter__(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
            self.previous[signum] = signal.signal(signum, self.receive)
        return self

    def __exit__(self, *_):
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)

    def receive(self, signum, _frame):
        self.signal = signum

    def check(self):
        if self.signal is not None:
            raise KeyboardInterrupt(f"Received {signal.Signals(self.signal).name}")
        if self.requested is not None and self.requested():
            raise KeyboardInterrupt("Stop requested")


class ResidentialProgress:
    def __init__(self, directory, total, interval, started, *, quota=None):
        self.directory = directory
        self.interval = interval
        self.started = started
        self.quota = quota
        self.execution_started = None
        self.execution_finished = None
        self.last_update = float("-inf")
        self.last_execution_sample = None
        self.last_execution_count = 0
        self.recent_rate = None
        self.seconds = 0.0
        self.bytes = 0
        self.data = dict(batch_id=directory.name, slurm_job_id=os.getenv("SLURM_JOB_ID"),
                         phase="preparing", total_configurations=total, requested_configurations=total,
                         cache_records_scanned=0, cache_validation_total_cases=0,
                         cache_validation_completed_cases=0, cache_candidates_checked=0,
                         accepted_cache_hits=0, rejected_cache_candidates=0,
                         queued_configurations=total, active_workers=0, active_cache_validators=0,
                         completed_configurations=0, cached_configurations=0,
                         newly_executed_simulations=0, new_successful_simulations=0, failed_simulations=0)

    def set_total(self, total):
        self.data["total_configurations"] = total
        self.data["queued_configurations"] = total - self.data["completed_configurations"]

    def entered(self):
        self.data["queued_configurations"] -= 1
        self.data["active_workers"] += 1

    def committed(self, row, *, from_worker=True):
        self.data["active_workers" if from_worker else "queued_configurations"] -= 1
        self.data["completed_configurations"] += 1
        self.data["failed_simulations"] += not row["success"]
        if row["cached"]:
            self.data["cached_configurations"] += 1
        elif row["runtime_seconds"] is not None:
            self.data["newly_executed_simulations"] += 1
            self.data["new_successful_simulations"] += row["success"]

    def phase(self, phase):
        now = time.perf_counter()
        if phase == "executing":
            self.execution_started = self.last_execution_sample = now
        if phase in ("draining", "finalizing", "interrupted", "failed", "complete", "complete_with_failures"):
            if self.execution_started is not None and self.execution_finished is None and phase != "draining":
                self.execution_finished = now
        self.data["phase"] = phase
        self.publish(force=True)

    def publish(self, force=False):
        now = time.perf_counter()
        if not force and now - self.last_update < self.interval:
            return
        self.last_update = now
        elapsed = now - self.started
        initialization = (self.execution_started or now) - self.started
        execution = (self.execution_finished or now) - self.execution_started if self.execution_started else 0
        new = self.data["newly_executed_simulations"]
        if self.last_execution_sample is not None and (
            now - self.last_execution_sample >= self.interval or self.execution_finished is not None
        ):
            duration = (self.execution_finished or now) - self.last_execution_sample
            if duration > 0:
                self.recent_rate = 60 * (new - self.last_execution_count) / duration
                self.last_execution_sample = self.execution_finished or now
                self.last_execution_count = new
        phase = self.data["phase"]
        remaining = self.data["total_configurations"] - self.data["completed_configurations"]
        fresh_remaining = max(0, remaining - (
            self.data["accepted_cache_hits"] - self.data["cached_configurations"]
        ))
        payload = dict(self.data, elapsed_seconds=elapsed, initialization_duration_seconds=initialization,
                       execution_duration_seconds=execution, remaining_configurations=remaining,
                       running_configurations=self.data["active_workers"],
                       recent_executions_per_minute=self.recent_rate,
                       overall_executions_per_minute=60 * new / elapsed if elapsed else 0,
                       execution_phase_executions_per_minute=60 * new / execution if execution else 0,
                       cached_results_per_minute=60 * self.data["cached_configurations"] / elapsed if elapsed else 0,
                       overall_configurations_per_minute=60 * self.data["completed_configurations"] / elapsed if elapsed else 0,
                       estimated_remaining_execution_seconds=(
                           60 * fresh_remaining / self.recent_rate
                           if phase == "executing" and self.recent_rate else None
                       ),
                       last_updated_at=datetime.now(timezone.utc).isoformat())
        path = self.directory / "progress.json"
        if self.quota:
            payload["quota"] = self.quota.state
        write_json(path, payload, compact=True)
        self.bytes += path.stat().st_size
        self.seconds += time.perf_counter() - now
        logger.info(
            "Residential %s %s phase=%s completed=%d/%d cache_checked=%d/%d cache_hits=%d "
            "cache_rejected=%d executed=%d failed=%d active=%d execution_recent_per_min=%s",
            self.directory.name, self.directory, phase, payload["completed_configurations"],
            payload["total_configurations"], payload["cache_validation_completed_cases"],
            payload["cache_validation_total_cases"], payload["accepted_cache_hits"],
            payload["rejected_cache_candidates"], new, payload["failed_simulations"],
            payload["active_workers"], self.recent_rate,
        )
