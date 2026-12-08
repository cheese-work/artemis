#!/usr/bin/env python3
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

"""App-neutral PerfettoSQL v2 renderer and fail-closed two-result-set CSV parser (CHE-11805).

Enforces positive cold-start proof, Flutter first-frame attribution (`BLOCKED` if release trace
lacks Flutter boundary), disjoint exclusive self-time attribution (F4/F5), and zero log leakage (F7).
"""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path
from typing import Any

try:
    from artemis.runtime.startup_trace_validation.startup_trace_config import (
        TraceConfigError,
        validate_component,
        validate_package,
    )
except ModuleNotFoundError:
    from startup_trace_config import TraceConfigError, validate_component, validate_package

UI_FRAMEWORKS: tuple[str, ...] = ("flutter", "native-android")

EXPECTED_HEADER_1 = [
    "boundary_status",
    "loss_or_error_rows",
    "loss_or_error_total",
    "loss_or_error_summary",
    "pid",
    "main_thread_name",
    "launch_start_source",
    "launch_start_ts",
    "first_frame_source",
    "frame_attribution_evidence",
    "main_first_frame_end_ts",
    "render_first_frame_end_ts",
    "flutter_raster_first_frame_end_ts",
    "startup_module_end_ts",
    "pre_first_frame_window_ms",
    "render_minus_main_end_ms",
    "startup_end_minus_frame_end_ms",
]

EXPECTED_HEADER_2 = [
    "slice_scope",
    "slice_id",
    "parent_slice_id",
    "name",
    "depth",
    "ts",
    "raw_dur_ns",
    "clamped_dur_ns",
    "clamped_dur_ms",
    "exclusive_dur_ns",
    "exclusive_dur_ms",
]

ALLOWED_SLICE_SCOPES = frozenset(
    {
        "exclusive_all_depths",
        "root_depth_0",
        "nested_exclusive_depth_ge_1",
    }
)


def validate_ui_framework(ui_framework: str) -> str:
    if not isinstance(ui_framework, str) or ui_framework.strip() not in UI_FRAMEWORKS:
        raise TraceConfigError(
            f"Invalid ui_framework {ui_framework!r}: must be one of {UI_FRAMEWORKS}."
        )
    return ui_framework.strip()


def render_perfetto_sql(
    template_path: Path,
    *,
    package: str,
    component: str,
    ui_framework: str = "flutter",
) -> tuple[str, dict[str, Any]]:
    clean_pkg = validate_package(package)
    clean_comp, _, act_fqcn = validate_component(component, expected_package=clean_pkg)
    clean_fw = validate_ui_framework(ui_framework)
    act_simple = act_fqcn.rsplit(".", 1)[-1]
    raw_tmpl = template_path.read_text(encoding="utf-8")
    rendered = (
        raw_tmpl.replace("__TARGET_PACKAGE__", clean_pkg)
        .replace("__TARGET_COMPONENT__", clean_comp)
        .replace("__TARGET_ACTIVITY_SIMPLE__", act_simple)
        .replace("__UI_FRAMEWORK__", clean_fw)
    )
    meta = {
        "package": clean_pkg,
        "component": clean_comp,
        "ui_framework": clean_fw,
        "activity_fqcn": act_fqcn,
        "activity_simple": act_simple,
        "template_sha256": hashlib.sha256(raw_tmpl.encode("utf-8")).hexdigest(),
        "rendered_sql_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
    }
    return rendered, meta


def _parse_int_or_none(raw: str | None) -> int | None:
    if raw is None or raw == "" or raw == "[NULL]":
        return None
    return int(raw)


def _parse_float_or_none(raw: str | None) -> float | None:
    if raw is None or raw == "" or raw == "[NULL]":
        return None
    return float(raw)


def parse_perfetto_csv_output(
    csv_text: str,
    *,
    package: str,
    component: str,
    ui_framework: str = "flutter",
    tp_exit_code: int = 0,
) -> tuple[int, dict[str, Any]]:
    """Fail-closed parse of trace_processor_shell -q CSV output (v2).

    Returns (0, payload) iff tp_exit_code == 0, boundary_status == 'VALID',
    non-empty ranked main-thread slices were emitted, and disjoint exclusive
    self-time invariants hold. Maps BLOCKED_* boundary statuses to verdict='BLOCKED'.
    """
    clean_pkg = validate_package(package)
    clean_comp, _, _ = validate_component(component, expected_package=clean_pkg)
    clean_fw = validate_ui_framework(ui_framework)

    if tp_exit_code != 0:
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "TP_EXECUTION_OR_PARSE_ERROR",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "tp_exit_code": tp_exit_code,
            "reason": f"trace_processor_shell exited {tp_exit_code}",
        }

    blocks: list[list[str]] = []
    current: list[str] = []
    for line in csv_text.splitlines():
        if line.strip() == "":
            if current:
                blocks.append(current)
                current = []
        else:
            current.append(line)
    if current:
        blocks.append(current)

    if len(blocks) != 2:
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "TP_EXECUTION_OR_PARSE_ERROR",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "reason": f"expected exactly 2 CSV result-set blocks, got {len(blocks)}",
        }

    rs1 = list(csv.reader(blocks[0]))
    rs2 = list(csv.reader(blocks[1]))
    if len(rs1) != 2 or rs1[0] != EXPECTED_HEADER_1:
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "INVALID_CSV_HEADER_1",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "reason": f"unexpected Result Set 1 shape/header: rows={len(rs1)}",
        }
    if len(rs2) < 1 or rs2[0] != EXPECTED_HEADER_2:
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "INVALID_CSV_HEADER_2",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "reason": "unexpected Result Set 2 header",
        }

    diag = dict(zip(EXPECTED_HEADER_1, rs1[1], strict=True))
    raw_slices = [dict(zip(EXPECTED_HEADER_2, row, strict=True)) for row in rs2[1:]]

    status = diag["boundary_status"]
    if status != "VALID":
        if raw_slices:
            return 2, {
                "verdict": "INVALID",
                "boundary_status": "INVALID_SQL_CONTRACT_LEAKED_SLICES",
                "package": clean_pkg,
                "component": clean_comp,
                "ui_framework": clean_fw,
                "diagnostic": diag,
            }
        verdict = "BLOCKED" if status.startswith("BLOCKED_") else "INVALID"
        return 2, {
            "verdict": verdict,
            "boundary_status": status,
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "diagnostic": diag,
        }

    normalized_slices: list[dict[str, Any]] = []
    for row in raw_slices:
        scope = row["slice_scope"]
        if scope not in ALLOWED_SLICE_SCOPES:
            return 2, {
                "verdict": "INVALID",
                "boundary_status": "INVALID_SLICE_SCOPE",
                "package": clean_pkg,
                "component": clean_comp,
                "ui_framework": clean_fw,
                "reason": f"unexpected slice_scope {scope!r}",
            }
        clamped_ns = int(row["clamped_dur_ns"])
        exclusive_ns = int(row["exclusive_dur_ns"])
        if clamped_ns <= 0 or exclusive_ns < 0 or exclusive_ns > clamped_ns:
            return 2, {
                "verdict": "INVALID",
                "boundary_status": "INVALID_SLICE_DURATION_BOUNDS",
                "package": clean_pkg,
                "component": clean_comp,
                "ui_framework": clean_fw,
                "reason": f"invalid slice durations clamped={clamped_ns}, exclusive={exclusive_ns}",
            }
        normalized_slices.append(
            {
                "slice_scope": scope,
                "slice_id": int(row["slice_id"]),
                "parent_slice_id": _parse_int_or_none(row["parent_slice_id"]),
                "name": row["name"],
                "depth": int(row["depth"]),
                "ts_ns": int(row["ts"]),
                "raw_dur_ns": int(row["raw_dur_ns"]),
                "clamped_dur_ns": clamped_ns,
                "clamped_dur_ms": float(row["clamped_dur_ms"]),
                "exclusive_dur_ns": exclusive_ns,
                "exclusive_dur_ms": float(row["exclusive_dur_ms"]),
            }
        )

    top_exclusive = [
        {"rank": idx, **s}
        for idx, s in enumerate(
            (x for x in normalized_slices if x["slice_scope"] == "exclusive_all_depths"),
            start=1,
        )
    ]
    top_root = [
        {"rank": idx, **s}
        for idx, s in enumerate(
            (x for x in normalized_slices if x["slice_scope"] == "root_depth_0"),
            start=1,
        )
    ]
    top_nested = [
        {"rank": idx, **s}
        for idx, s in enumerate(
            (x for x in normalized_slices if x["slice_scope"] == "nested_exclusive_depth_ge_1"),
            start=1,
        )
    ]

    if not top_root or not top_exclusive:
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "INVALID_EMPTY_ROOT_MAIN_THREAD_SLICES",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "diagnostic": diag,
        }

    launch_start_ns = _parse_int_or_none(diag["launch_start_ts"])
    first_frame_end_ns = _parse_int_or_none(diag["main_first_frame_end_ts"])
    window_ms = _parse_float_or_none(diag["pre_first_frame_window_ms"])
    pid_val = _parse_int_or_none(diag["pid"])
    if (
        launch_start_ns is None
        or first_frame_end_ns is None
        or window_ms is None
        or pid_val is None
        or first_frame_end_ns <= launch_start_ns
        or window_ms <= 0
    ):
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "INVALID_DIAGNOSTIC_TIMESTAMPS",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "diagnostic": diag,
        }

    window_dur_ns = first_frame_end_ns - launch_start_ns
    top_exclusive_total_ns = sum(int(s["exclusive_dur_ns"]) for s in top_exclusive)
    nested_exclusive_total_ns = sum(int(s["exclusive_dur_ns"]) for s in top_nested)
    root_envelope_total_ns = sum(int(s["clamped_dur_ns"]) for s in top_root)

    # Disjointness invariant check (F5): neither exclusive self-time nor depth=0 root envelopes
    # can ever exceed the single-thread window duration.
    if (
        top_exclusive_total_ns > window_dur_ns
        or nested_exclusive_total_ns > window_dur_ns
        or root_envelope_total_ns > window_dur_ns
    ):
        return 2, {
            "verdict": "INVALID",
            "boundary_status": "INVALID_OVERLAPPING_SLICE_ATTRIBUTION",
            "package": clean_pkg,
            "component": clean_comp,
            "ui_framework": clean_fw,
            "reason": (
                f"disjoint bound exceeded: window_ns={window_dur_ns}, "
                f"top_exclusive_ns={top_exclusive_total_ns}, "
                f"nested_exclusive_ns={nested_exclusive_total_ns}, "
                f"root_envelope_ns={root_envelope_total_ns}"
            ),
        }

    return 0, {
        "verdict": "VALID",
        "boundary_status": "VALID",
        "package": clean_pkg,
        "component": clean_comp,
        "ui_framework": clean_fw,
        "pid": pid_val,
        "main_thread_name": diag["main_thread_name"],
        "window_definition": {
            "clock": "CLOCK_BOOTTIME_NS",
            "start_source": diag["launch_start_source"],
            "start_ts_ns": launch_start_ns,
            "end_source": f"{diag['first_frame_source']}.end_ts",
            "end_ts_ns": first_frame_end_ns,
            "duration_ns": window_dur_ns,
            "duration_ms": window_ms,
            "ranking_rule": (
                "top_exclusive_slices & top_nested_slices ranked by exclusive_dur_ns DESC, ts_ns ASC, slice_id ASC; "
                "top_root_slices (depth=0 envelopes) ranked by clamped_dur_ns DESC, ts_ns ASC, slice_id ASC; "
                "never add root wall envelopes to nested slices"
            ),
        },
        "pre_first_frame_window_ms": window_ms,
        "first_frame_source": diag["first_frame_source"],
        "frame_attribution_evidence": diag["frame_attribution_evidence"],
        "confirmation_anchors": {
            "render_first_frame_end_ts_ns": _parse_int_or_none(diag["render_first_frame_end_ts"]),
            "flutter_raster_first_frame_end_ts_ns": _parse_int_or_none(
                diag["flutter_raster_first_frame_end_ts"]
            ),
            "startup_module_end_ts_ns": _parse_int_or_none(diag["startup_module_end_ts"]),
            "render_minus_main_end_ms": _parse_float_or_none(diag["render_minus_main_end_ms"]),
            "startup_end_minus_frame_end_ms": _parse_float_or_none(
                diag["startup_end_minus_frame_end_ms"]
            ),
        },
        "attribution_accounting": {
            "window_dur_ns": window_dur_ns,
            "top_exclusive_total_ns": top_exclusive_total_ns,
            "top_exclusive_total_ms": round(top_exclusive_total_ns / 1e6, 3),
            "nested_exclusive_total_ns": nested_exclusive_total_ns,
            "nested_exclusive_total_ms": round(nested_exclusive_total_ns / 1e6, 3),
            "root_envelope_total_ns": root_envelope_total_ns,
            "root_envelope_total_ms": round(root_envelope_total_ns / 1e6, 3),
            "disjoint_self_time_verified": True,
            "accounting_rule": (
                "exclusive_dur_ns subtracts clamped direct-child durations so all slices across all depths "
                "partition busy time disjointly; root_envelope_total_ns and nested_exclusive_total_ns are "
                "never summed as independent costs"
            ),
        },
        "trace_health": {
            "loss_or_error_rows": int(diag["loss_or_error_rows"]),
            "loss_or_error_total": int(diag["loss_or_error_total"]),
        },
        "top_exclusive_slices": top_exclusive,
        "top_root_slices": top_root,
        "top_nested_slices": top_nested,
    }
