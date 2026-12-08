"""Operator-window exporter: BLOCKED without a backing store, never from grants[]."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "operator_window", ROOT / "tools/device-lease/operator_window.py"
)
ow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ow)

NOW = "2027-01-15T08:00:00Z"
WINDOW = {
    "window_id": "win-1",
    "issue_id": "issue-1",
    "canonical_device_id": "SER1",
    "executor_agent_id": "agent-1",
    "executor_run_id": "run-1",
    "lease_id": "lease-1",
    "operator_id": "op-1",
    "claim_reference": "claim-1",
    "not_before": "2027-01-15T07:00:00Z",
    "expires_at": "2027-01-15T09:00:00Z",
    "revoked": False,
}


def store(tmp_path, windows):
    p = tmp_path / "operator-windows.json"
    p.write_text(json.dumps({"source": "operator_window_store", "windows": windows}))
    return p


def export(path, **kw):
    return ow.export_operator_window(path, issue_id="issue-1", now_utc=NOW, **kw)


def test_absent_store_is_blocked_and_names_owner(tmp_path):
    with pytest.raises(ow.OperatorWindowBlocked) as exc:
        export(tmp_path / "operator-windows.json")
    msg = str(exc.value)
    assert msg.startswith("MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter")
    for needle in ("host-sources.json", "x99-codex-sol", "x99-codex-sol-200k", "CHE-5042"):
        assert needle in msg


def test_none_path_is_blocked():
    with pytest.raises(ow.OperatorWindowBlocked):
        export(None)


def test_symlink_store_is_blocked(tmp_path):
    real = store(tmp_path, [WINDOW])
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(ow.OperatorWindowBlocked):
        export(link)


def test_active_window_exports_readback(tmp_path):
    out = export(store(tmp_path, [WINDOW]))
    assert out["state"] == "active" and out["revoked"] is False
    assert out["observed_at_utc"] == NOW
    for k in (
        "window_id",
        "issue_id",
        "lease_id",
        "canonical_device_id",
        "not_before",
        "expires_at",
    ):
        assert out[k] == WINDOW[k]


def test_revoked_or_expired_or_missing_window_fails(tmp_path):
    with pytest.raises(ow.OperatorWindowError):
        export(store(tmp_path, [{**WINDOW, "revoked": True}]))
    with pytest.raises(ow.OperatorWindowError):
        export(store(tmp_path, [{**WINDOW, "expires_at": "2027-01-15T07:59:00Z"}]))
    with pytest.raises(ow.OperatorWindowError):
        export(store(tmp_path, [{**WINDOW, "issue_id": "other"}]))


def test_refuses_grants_synthesis(tmp_path):
    p = tmp_path / "operator-windows.json"
    p.write_text(
        json.dumps({"source": "broker_claim_grants", "grants": [WINDOW], "windows": [WINDOW]})
    )
    with pytest.raises(ow.OperatorWindowError, match="GRANTS"):
        export(p)
    p.write_text(
        json.dumps({"source": "operator_window_store", "windows": [{**WINDOW, "grants": []}]})
    )
    with pytest.raises(ow.OperatorWindowError, match="GRANTS"):
        export(p)


def test_never_leaks_credentials(tmp_path):
    w = {**WINDOW, "token": "SECRET-TOKEN", "operator_credential": "SECRET2", "password": "x"}
    out = export(store(tmp_path, [w]))
    assert "SECRET" not in json.dumps(out)
    assert not {"token", "operator_credential", "password"} & set(out)


def test_duplicate_keys_rejected(tmp_path):
    p = tmp_path / "operator-windows.json"
    p.write_text('{"source": "operator_window_store", "windows": [], "windows": []}')
    with pytest.raises(ow.OperatorWindowError):
        export(p)
