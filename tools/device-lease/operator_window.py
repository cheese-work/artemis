"""Read-only operator-window exporter (CHE-11395 producer gap 1).

Reads live operator window authority from a dedicated operator window store and emits the
readback record that `_validate_operator_window_readback_file` (CHE-11805) checks. It:

* never synthesizes a window from acquisition-time broker ``grants[]``;
* exports only an allowlist of fields, so operator credentials never reach receipts;
* fails closed as BLOCKED while the backing store is absent. X99's live
  ``host-sources.json`` holds only the standing ``rig`` pool, not per-issue windows; the
  accountable owners are ``x99-codex-sol`` / ``x99-codex-sol-200k`` under CHE-5042.

No network, ADB, Multica or lease operation happens here.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

BLOCKED_PREFIX = "MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter"
STORE_SOURCE = "operator_window_store"
EXPORTED_FIELDS = (
    "window_id",
    "issue_id",
    "canonical_device_id",
    "executor_agent_id",
    "executor_run_id",
    "lease_id",
    "operator_id",
    "claim_reference",
    "not_before",
    "expires_at",
)


class OperatorWindowError(ValueError):
    """The operator window is absent, revoked, expired or the store is untrustworthy."""


class OperatorWindowBlocked(OperatorWindowError):
    """The backing operator authority store does not exist (fail-closed BLOCKED)."""


def _blocked(reason: str) -> OperatorWindowBlocked:
    return OperatorWindowBlocked(
        f"{BLOCKED_PREFIX}:{reason}: no per-issue operator window store exists beside "
        "host-sources.json (standing 'rig' pool only); operator owner x99-codex-sol / "
        "x99-codex-sol-200k under CHE-5042 must provide it"
    )


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise OperatorWindowError(f"DUPLICATE_JSON_KEY:{key}")
        out[key] = val
    return out


def _epoch(value: Any) -> float:
    try:
        raw = str(value).strip()
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError as exc:
        raise OperatorWindowError(f"INVALID_TIMESTAMP:{value!r}") from exc
    if dt.tzinfo is None:
        raise OperatorWindowError(f"INVALID_TIMESTAMP:{value!r}")
    return dt.timestamp()


def export_operator_window(
    store_path: Path | None, *, issue_id: str, now_utc: str | None = None
) -> dict[str, Any]:
    """Return the live readback record for ``issue_id`` or raise."""
    if store_path is None:
        raise _blocked("store_path_not_configured")
    path = Path(store_path)
    if path.is_symlink() or not path.is_file():
        raise _blocked("store_missing_or_symlink")
    try:
        data = json.loads(path.read_text("utf-8"), object_pairs_hook=_no_duplicates)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OperatorWindowError(f"STORE_UNREADABLE:{exc}") from exc
    if not isinstance(data, dict) or "grants" in data or data.get("source") != STORE_SOURCE:
        raise OperatorWindowError("GRANTS_SYNTHESIS_REFUSED:store_is_not_an_operator_window_store")
    windows = data.get("windows")
    if not isinstance(windows, list):
        raise OperatorWindowError("STORE_INVALID:windows_not_a_list")
    matches = [w for w in windows if isinstance(w, dict) and w.get("issue_id") == issue_id]
    if len(matches) != 1:
        raise OperatorWindowError(f"OPERATOR_WINDOW_NOT_FOUND_OR_AMBIGUOUS:{len(matches)}")
    window = matches[0]
    if "grants" in window:
        raise OperatorWindowError("GRANTS_SYNTHESIS_REFUSED:window_carries_grants")
    if window.get("revoked") is not False:
        raise OperatorWindowError("OPERATOR_WINDOW_REVOKED")
    now = now_utc or datetime.now(UTC).isoformat()
    now_ep = _epoch(now)
    nb, ex = _epoch(window.get("not_before")), _epoch(window.get("expires_at"))
    if not nb < ex or not nb <= now_ep <= ex:
        raise OperatorWindowError("OPERATOR_WINDOW_OUTSIDE_ACTIVE_BOUNDS")
    out = {k: window.get(k) for k in EXPORTED_FIELDS}
    out.update(state="active", revoked=False, observed_at_utc=now)
    return out
