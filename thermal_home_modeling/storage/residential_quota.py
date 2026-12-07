"""Sample the user's filesystem quota without blocking the case coordinator."""

from datetime import datetime, timezone
import os
import subprocess
from threading import Event, Thread

from thermal_home_modeling.errors import ConfigurationError


class QuotaPause(KeyboardInterrupt):
    """Drain active cases and defer exports while quota protection is active."""


def quota_used_bytes(filesystem):
    command = subprocess.run(("quota", "-w", "-v"), capture_output=True, text=True, timeout=5,
                             env=dict(os.environ, LC_ALL="C"))
    # quota may return a nonzero status while printing valid over-quota rows.
    blocks = []
    for line in command.stdout.splitlines():
        fields = line.split()
        if fields and fields[0] == filesystem and len(fields) >= 4:
            used = fields[1].removesuffix("*")
            if used.isascii() and used.isdecimal():
                blocks.append(int(used))
    if len(blocks) != 1:
        raise ValueError(f"Expected one numeric quota row for {filesystem!r}")
    return blocks[0] * 1024


class QuotaMonitor:
    def __init__(self, filesystem, stop_bytes, *, interval=30):
        if not filesystem or type(stop_bytes) is not int or stop_bytes <= 0:
            raise ConfigurationError("Quota protection requires --quota-filesystem and positive --quota-stop-bytes")
        self.filesystem = filesystem
        self.stop_bytes = stop_bytes
        self.interval = interval
        self.state = {}
        self._failures = 0
        self._closed = Event()
        self._thread = Thread(target=self._watch, name="residential-quota", daemon=True)

    def __enter__(self):
        self._sample()
        if self._failures:
            raise ConfigurationError(f"Could not read initial quota: {self.state['error']}")
        self.check()
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._closed.set()
        self._thread.join()

    def _watch(self):
        while not self._closed.wait(self.interval):
            self._sample()
            if self.state["stop_reason"]:
                break

    def _sample(self):
        state = dict(self.state, filesystem=self.filesystem, stop_bytes=self.stop_bytes,
                     checked_at=datetime.now(timezone.utc).isoformat(), error=None, stop_reason=None)
        try:
            used = quota_used_bytes(self.filesystem)
            self._failures = 0
            state.update(used_bytes=used, sampled_at=state["checked_at"])
            if used >= self.stop_bytes:
                state["stop_reason"] = f"Quota stop threshold reached: {used} >= {self.stop_bytes} bytes"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self._failures += 1
            state["error"] = str(exc)
            if self._failures >= 2:
                state["stop_reason"] = f"Quota readings unavailable: {exc}"
        self.state = state

    def check(self):
        if self.state.get("stop_reason"):
            raise QuotaPause(self.state["stop_reason"])
