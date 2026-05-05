from __future__ import annotations

import sys
import threading
import time
from collections.abc import Mapping


class ProgressLogger:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._lock = threading.Lock()

    def event(self, phase: str, action: str, **fields: object) -> None:
        if not self.enabled:
            return
        parts = [
            f"ts={time.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            f"phase={phase}",
            f"action={action}",
        ]
        for key, value in fields.items():
            if value is None:
                continue
            parts.append(f"{key}={_quote(value)}")
        with self._lock:
            print(" ".join(parts), file=sys.stderr, flush=True)


def phase_timer(logger: ProgressLogger | None, phase: str, **fields: object) -> "_PhaseTimer":
    return _PhaseTimer(logger, phase, fields)


class _PhaseTimer:
    def __init__(self, logger: ProgressLogger | None, phase: str, fields: Mapping[str, object]) -> None:
        self.logger = logger
        self.phase = phase
        self.fields = dict(fields)
        self.started = 0.0

    def __enter__(self) -> "_PhaseTimer":
        self.started = time.perf_counter()
        if self.logger:
            self.logger.event(self.phase, "start", **self.fields)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.logger:
            status = "error" if exc else "complete"
            self.logger.event(
                self.phase,
                status,
                duration_s=f"{time.perf_counter() - self.started:.3f}",
                **self.fields,
            )


def _quote(value: object) -> str:
    text = str(value)
    if text == "" or any(char.isspace() for char in text) or '"' in text:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text
