# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Fail-closed per-operation authority guard for `che11395.device_admission.v1`.

``EndpointTransport`` calls :func:`enforce` before every adb subprocess. With a guard installed,
each operation re-reads the live admission observation and refuses to proceed unless it is
granted (``revision == 1``, zero replies, fresh within 5 s, exact issue/serial/executor/window
binding). The first failure latches: no later operation can pass, so zero adb commands follow a
revocation. Receipts follow the ``structured_authority_checks`` shape that
``verify_runner_per_operation_authority_checks`` (CHE-11805) consumes; the collector itself
lives there and is not duplicated here.

With no guard installed :func:`enforce` is a no-op, so existing runs are unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import contextvars
from dataclasses import dataclass
from datetime import UTC, datetime
import math
import subprocess
import threading
import time
from typing import Any

SCHEMA = "che11395.device_admission.v1"
MAX_FRESHNESS_SECONDS = 5.0

ObservationSource = Callable[[], Mapping[str, Any] | None]
ClockPair = Callable[[], tuple[float, int]]


class OperationAuthorityError(RuntimeError):
    """Authority is missing, stale, revoked or mismatched: the operation must not run."""


@dataclass(frozen=True)
class AdmissionBinding:
    issue_id: str
    serial: str
    executor_agent_id: str
    executor_run_id: str
    window_id: str
    lease_id: str
    admission_root_id: str


def parse_utc(value: Any) -> float:
    if not isinstance(value, str) or not value.strip():
        raise OperationAuthorityError("INVALID_TIMESTAMP:missing")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise OperationAuthorityError("INVALID_TIMESTAMP:malformed") from exc
    if dt.tzinfo is None:
        raise OperationAuthorityError("INVALID_TIMESTAMP:missing_tz")
    epoch = dt.timestamp()
    if not math.isfinite(epoch):
        raise OperationAuthorityError("INVALID_TIMESTAMP:non_finite")
    return epoch


def _default_clock() -> tuple[float, int]:
    return time.time(), time.monotonic_ns()


class OperationAuthorityGuard:
    def __init__(
        self,
        binding: AdmissionBinding,
        source: ObservationSource,
        *,
        clock: ClockPair = _default_clock,
        handoff_validator: Callable[[], bool] | None = None,
    ) -> None:
        self._binding = binding
        self._source = source
        self._clock = clock
        self._handoff = handoff_validator
        self._lock = threading.Lock()
        self._latched: str | None = None
        self._last_mono: int | None = None
        self.receipts: list[dict[str, Any]] = []

    def structured_authority_checks(self) -> list[dict[str, Any]]:
        return list(self.receipts)

    def check(self, operation: str) -> dict[str, Any]:
        with self._lock:
            if self._latched is not None:
                self._record(operation, False, None, 0.0, self._clock()[0])
                raise OperationAuthorityError(f"AUTHORITY_LATCHED:{self._latched}")
            wall, mono = self._clock()
            try:
                obs = self._observe()
                self._verify(obs, wall, mono)
                if self._handoff is not None and self._handoff() is not True:
                    raise OperationAuthorityError("HANDOFF_INVALID:validate_handoff_failed")
            except OperationAuthorityError as exc:
                self._latched = str(exc)
                self._record(operation, False, locals().get("obs"), 0.0, wall)
                raise
            self._last_mono = mono
            _, mono_after = self._clock()
            duration_ms = max(0.0, (mono_after - mono) / 1e6)
            return self._record(operation, True, obs, duration_ms, wall)

    def _observe(self) -> Mapping[str, Any]:
        try:
            obs = self._source()
        except (OSError, ValueError, RuntimeError, LookupError, subprocess.SubprocessError) as exc:
            raise OperationAuthorityError(f"BLOCKED:authority_source_unavailable:{exc}") from exc
        if not isinstance(obs, Mapping):
            raise OperationAuthorityError("BLOCKED:authority_record_missing_or_deleted")
        return obs

    def _verify(self, obs: Mapping[str, Any], wall: float, mono: int) -> None:
        b = self._binding
        if self._last_mono is not None and mono < self._last_mono:
            raise OperationAuthorityError("CLOCK_BACKWARD:MONOTONIC")
        if obs.get("schema_version") != SCHEMA:
            raise OperationAuthorityError("ADMISSION_UNKNOWN_SCHEMA_VERSION")
        if obs.get("state") != "granted":
            raise OperationAuthorityError(f"ADMISSION_STATE_NOT_GRANTED:{obs.get('state')!r}")
        if obs.get("revision") != 1:
            raise OperationAuthorityError("ADMISSION_REVISION_NOT_1")
        if obs.get("reply_count") != 0:
            raise OperationAuthorityError("ADMISSION_THREAD_REPLY_PRESENT")
        pairs = {
            "issue_id": b.issue_id,
            "canonical_device_id": b.serial,
            "executor_agent_id": b.executor_agent_id,
            "executor_run_id": b.executor_run_id,
            "window_id": b.window_id,
        }
        for key, expected in pairs.items():
            if obs.get(key) != expected:
                raise OperationAuthorityError(f"ADMISSION_BINDING_MISMATCH:{key}")
        observed = parse_utc(obs.get("observed_at_utc"))
        if observed > wall:
            raise OperationAuthorityError("SOURCE_OBSERVATION_IN_FUTURE")
        if wall - observed > MAX_FRESHNESS_SECONDS:
            raise OperationAuthorityError("SOURCE_OBSERVATION_STALE_GT_5S")
        not_before = parse_utc(obs.get("not_before"))
        expires = parse_utc(obs.get("expires_at"))
        if not (not_before < expires and not_before <= wall <= expires):
            raise OperationAuthorityError("OPERATOR_WINDOW_OUTSIDE_ACTIVE_BOUNDS")

    def _record(
        self,
        operation: str,
        verified: bool,
        obs: Mapping[str, Any] | None,
        dur_ms: float,
        wall: Any,
    ) -> dict[str, Any]:
        obs = obs or {}
        stamp = wall if isinstance(wall, str) else datetime.fromtimestamp(wall, UTC).isoformat()
        entry = {
            "operation": operation,
            "verified": verified,
            "admission_root_id": self._binding.admission_root_id,
            "admission_body_sha256": obs.get("body_sha256"),
            "admission_revision": obs.get("revision"),
            "admission_state": obs.get("state"),
            "reply_count": obs.get("reply_count"),
            "lease_id": self._binding.lease_id,
            "lease_state": "active" if verified else "unverified",
            "lease_access_phase": "work" if verified else "unverified",
            "executor_run_id": self._binding.executor_run_id,
            "collection_duration_ms": dur_ms,
            "checked_at_utc": stamp,
        }
        self.receipts.append(entry)
        return entry


_GUARD: OperationAuthorityGuard | None = None
_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "operation_stage", default="adb_command"
)


@contextlib.contextmanager
def installed_guard(guard: OperationAuthorityGuard) -> Iterator[OperationAuthorityGuard]:
    global _GUARD
    previous, _GUARD = _GUARD, guard
    try:
        yield guard
    finally:
        _GUARD = previous


@contextlib.contextmanager
def operation_stage(name: str) -> Iterator[None]:
    token = _STAGE.set(name)
    try:
        yield
    finally:
        _STAGE.reset(token)


def enforce(arguments: Sequence[str]) -> None:
    """Raise unless the installed guard (if any) proves live authority for this operation."""
    guard = _GUARD
    if guard is not None:
        guard.check(_STAGE.get())
