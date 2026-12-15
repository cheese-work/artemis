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

"""App-neutral Perfetto TraceConfig builder and wire verifier for Android cold-start capture (v2).

Produces deterministic binary protobuf (.pb) and textproto (.pbtxt) TraceConfig files
for an exact validated Android package name, with DISCARD buffers so early startup
events are never overwritten by ring-buffer wrap.
Excludes broad device-wide android.log and unnecessary scan_all_processes_on_start by default (F7).
Zero direct ADB calls, zero wildcards, zero issue-specific hardcoding.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

SCHEMA_VERSION = "che11395.perfetto_trace_config.v2"

PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
ACTIVITY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_$]*)+$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")

DEFAULT_DURATION_MS = 20000
MIN_DURATION_MS = 5000
MAX_DURATION_MS = 60000

DEFAULT_BUFFER0_KB = 65536  # 64 MiB ftrace/atrace buffer (DISCARD)
DEFAULT_BUFFER1_KB = 8192  # 8 MiB on-demand process_stats buffer (DISCARD)
MIN_BUFFER_KB = 1024
MAX_BUFFER_KB = 262144

# Perfetto protos: TraceConfig.BufferConfig.FillPolicy
FILL_POLICY_DISCARD = 2

FTRACE_EVENTS: tuple[str, ...] = (
    "sched/sched_switch",
    "sched/sched_waking",
    "task/task_newtask",
    "task/task_rename",
)

ATRACE_CATEGORIES: tuple[str, ...] = (
    "am",
    "wm",
    "view",
    "gfx",
    "dalvik",
    "res",
    "hal",
    "binder_driver",
)

ALLOWED_DEFAULT_DATA_SOURCES = frozenset({"linux.ftrace", "linux.process_stats"})


class TraceConfigError(ValueError):
    """Raised on invalid, tampered, or privacy-violating Perfetto trace configuration."""


def validate_package(package: str) -> str:
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package.strip()):
        raise TraceConfigError(
            f"Invalid Android package {package!r}: explicit multi-segment package required "
            "(no wildcards or shell tokens)."
        )
    return package.strip()


def validate_component(component: str, expected_package: str | None = None) -> tuple[str, str, str]:
    if not isinstance(component, str) or component.strip().count("/") != 1:
        raise TraceConfigError(
            f"Invalid component {component!r}: explicit '<package>/<fully.qualified.Activity>' required."
        )
    pkg_part, act_part = component.strip().split("/", 1)
    clean_pkg = validate_package(pkg_part)
    if expected_package is not None and clean_pkg != expected_package:
        raise TraceConfigError(
            f"Component package {clean_pkg!r} does not match target package {expected_package!r}."
        )
    if not ACTIVITY_RE.fullmatch(act_part):
        raise TraceConfigError(
            f"Invalid component activity {act_part!r}: fully qualified class name required "
            "(no leading dot or wildcards)."
        )
    return f"{clean_pkg}/{act_part}", clean_pkg, act_part


def validate_serial(serial: str) -> str:
    if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial.strip()):
        raise TraceConfigError(f"Invalid device serial {serial!r}.")
    return serial.strip()


def _validate_int_range(val: int, name: str, lo: int, hi: int) -> int:
    if type(val) is not int or not (lo <= val <= hi):
        raise TraceConfigError(f"{name} must be an integer in [{lo}, {hi}], got {val!r}.")
    return val


def _varint(val: int) -> bytes:
    if val < 0:
        raise ValueError("Negative varint not supported for unsigned TraceConfig fields.")
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _tag(field_no: int, wire_type: int) -> bytes:
    return _varint((field_no << 3) | wire_type)


def _f_varint(field_no: int, val: int) -> bytes:
    return _tag(field_no, 0) + _varint(val)


def _f_bytes(field_no: int, data: bytes | str) -> bytes:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return _tag(field_no, 2) + _varint(len(raw)) + raw


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    pos = offset
    while pos < len(buf):
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 64:
            raise TraceConfigError("Malformed protobuf varint (>64 bits) in TraceConfig.")
    raise TraceConfigError("Truncated protobuf varint in TraceConfig.")


def _iter_pb_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    while pos < len(buf):
        tag_val, pos = _read_varint(buf, pos)
        field_no = tag_val >> 3
        wire_type = tag_val & 0x07
        if field_no <= 0:
            raise TraceConfigError("Invalid protobuf field number 0 in TraceConfig.")
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((field_no, wire_type, val))
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if length < 0 or pos + length > len(buf):
                raise TraceConfigError("Truncated length-delimited field in TraceConfig.")
            fields.append((field_no, wire_type, buf[pos : pos + length]))
            pos += length
        else:
            raise TraceConfigError(
                f"Unsupported protobuf wire_type={wire_type} (field {field_no}) in TraceConfig."
            )
    return fields


def verify_trace_config_pb_bytes(
    pb_bytes: bytes,
    *,
    expected_package: str,
) -> dict[str, Any]:
    """Fail-closed wire verification of a binary Perfetto TraceConfig (.pb) for F1 and F7."""
    clean_pkg = validate_package(expected_package)
    if not isinstance(pb_bytes, (bytes, bytearray)) or len(pb_bytes) == 0:
        raise TraceConfigError("TraceConfig .pb bytes are empty.")

    buffers: list[dict[str, int]] = []
    data_sources: list[str] = []
    atrace_apps: list[str] = []
    atrace_categories: list[str] = []
    ftrace_events: list[str] = []
    scan_all_processes = False
    record_thread_names = False
    duration_ms: int | None = None

    for field_no, wire_type, val in _iter_pb_fields(bytes(pb_bytes)):
        if field_no == 1 and wire_type == 2 and isinstance(val, bytes):
            size_kb = 0
            fill_policy = 0
            for bf_no, bf_wt, bf_val in _iter_pb_fields(val):
                if bf_no == 1 and bf_wt == 0 and isinstance(bf_val, int):
                    size_kb = bf_val
                elif bf_no == 4 and bf_wt == 0 and isinstance(bf_val, int):
                    fill_policy = bf_val
                else:
                    raise TraceConfigError(
                        f"Unknown or forbidden BufferConfig field {bf_no} (wire_type={bf_wt})."
                    )
            if fill_policy != FILL_POLICY_DISCARD:
                raise TraceConfigError(
                    f"Buffer fill_policy must be DISCARD ({FILL_POLICY_DISCARD}), got {fill_policy}."
                )
            if not (MIN_BUFFER_KB <= size_kb <= MAX_BUFFER_KB):
                raise TraceConfigError(f"Buffer size_kb out of allowed range: {size_kb}.")
            buffers.append({"size_kb": size_kb, "fill_policy": fill_policy})
        elif field_no == 2 and wire_type == 2 and isinstance(val, bytes):
            ds_cfg_seen = False
            for dsf_no, dsf_wt, dsf_val in _iter_pb_fields(val):
                if dsf_no != 1 or dsf_wt != 2 or not isinstance(dsf_val, bytes) or ds_cfg_seen:
                    raise TraceConfigError(
                        f"Unknown or duplicate DataSource field {dsf_no} (wire_type={dsf_wt})."
                    )
                ds_cfg_seen = True
                ds_name = ""
                target_buffer: int | None = None
                saw_ftrace_sub = False
                saw_proc_sub = False
                for cfg_no, cfg_wt, cfg_val in _iter_pb_fields(dsf_val):
                    if cfg_no == 1 and cfg_wt == 2 and isinstance(cfg_val, bytes):
                        try:
                            ds_name = cfg_val.decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise TraceConfigError("Non-UTF8 data_source name in .pb.") from exc
                    elif cfg_no == 2 and cfg_wt == 0 and isinstance(cfg_val, int):
                        target_buffer = cfg_val
                    elif cfg_no == 100 and cfg_wt == 2 and isinstance(cfg_val, bytes):
                        saw_ftrace_sub = True
                        for ft_no, ft_wt, ft_val in _iter_pb_fields(cfg_val):
                            if ft_wt == 2 and isinstance(ft_val, bytes) and ft_no in (1, 2, 3):
                                txt = ft_val.decode("utf-8", errors="strict")
                                if ft_no == 1:
                                    ftrace_events.append(txt)
                                elif ft_no == 2:
                                    atrace_categories.append(txt)
                                elif ft_no == 3:
                                    atrace_apps.append(txt)
                            else:
                                raise TraceConfigError(
                                    f"Unknown or forbidden FtraceConfig field {ft_no} (wire_type={ft_wt})."
                                )
                    elif cfg_no == 103 and cfg_wt == 2 and isinstance(cfg_val, bytes):
                        saw_proc_sub = True
                        for ps_no, ps_wt, ps_val in _iter_pb_fields(cfg_val):
                            if ps_no == 2 and ps_wt == 0 and isinstance(ps_val, int):
                                if ps_val != 0:
                                    scan_all_processes = True
                            elif ps_no == 3 and ps_wt == 0 and isinstance(ps_val, int):
                                if ps_val != 0:
                                    record_thread_names = True
                            else:
                                raise TraceConfigError(
                                    f"Unknown or forbidden ProcessStatsConfig field {ps_no} (wire_type={ps_wt})."
                                )
                    elif cfg_no == 107:
                        raise TraceConfigError(
                            "Privacy violation: unadmitted android.log (android_log_config) present in TraceConfig."
                        )
                    else:
                        raise TraceConfigError(
                            f"Unknown or forbidden DataSourceConfig field {cfg_no} (wire_type={cfg_wt})."
                        )
                if ds_name == "android.log":
                    raise TraceConfigError(
                        "Privacy violation: unadmitted android.log data source present in TraceConfig."
                    )
                if ds_name not in ALLOWED_DEFAULT_DATA_SOURCES:
                    raise TraceConfigError(
                        f"Unadmitted data source {ds_name!r} present in TraceConfig."
                    )
                if ds_name == "linux.ftrace" and (
                    target_buffer != 0 or not saw_ftrace_sub or saw_proc_sub
                ):
                    raise TraceConfigError(
                        "linux.ftrace must target buffer 0 with ftrace_config only."
                    )
                if ds_name == "linux.process_stats" and (
                    target_buffer != 1 or not saw_proc_sub or saw_ftrace_sub
                ):
                    raise TraceConfigError(
                        "linux.process_stats must target buffer 1 with process_stats_config only."
                    )
                data_sources.append(ds_name)
            if not ds_cfg_seen:
                raise TraceConfigError("Empty DataSource entry in TraceConfig.")
        elif field_no == 3 and wire_type == 0 and isinstance(val, int):
            duration_ms = val
        else:
            raise TraceConfigError(
                f"Unknown or forbidden TraceConfig top-level field {field_no} (wire_type={wire_type})."
            )

    if scan_all_processes:
        raise TraceConfigError(
            "Privacy violation: scan_all_processes_on_start is forbidden in default TraceConfig."
        )
    if len(buffers) != 2:
        raise TraceConfigError("TraceConfig must define exactly 2 DISCARD buffers.")
    if data_sources != ["linux.ftrace", "linux.process_stats"]:
        raise TraceConfigError(
            f"TraceConfig data_sources must be ['linux.ftrace', 'linux.process_stats'], got {data_sources!r}."
        )
    if tuple(ftrace_events) != FTRACE_EVENTS:
        raise TraceConfigError(
            f"TraceConfig ftrace_events must equal {list(FTRACE_EVENTS)!r}, got {ftrace_events!r}."
        )
    if tuple(atrace_categories) != ATRACE_CATEGORIES:
        raise TraceConfigError(
            f"TraceConfig atrace_categories must equal {list(ATRACE_CATEGORIES)!r}, got {atrace_categories!r}."
        )
    if atrace_apps != [clean_pkg]:
        raise TraceConfigError(
            f"TraceConfig atrace_apps must equal [{clean_pkg!r}], got {atrace_apps!r}."
        )
    if not record_thread_names:
        raise TraceConfigError("TraceConfig process_stats_config must enable record_thread_names.")
    if duration_ms is None or not (MIN_DURATION_MS <= duration_ms <= MAX_DURATION_MS):
        raise TraceConfigError(f"TraceConfig duration_ms out of bounds: {duration_ms!r}.")

    return {
        "package": clean_pkg,
        "duration_ms": duration_ms,
        "buffers": buffers,
        "data_sources": data_sources,
        "ftrace_events": ftrace_events,
        "atrace_categories": atrace_categories,
        "atrace_apps": atrace_apps,
        "scan_all_processes_on_start": scan_all_processes,
        "record_thread_names": record_thread_names,
    }


def build_trace_config_bytes_and_text(
    *,
    package: str,
    duration_ms: int = DEFAULT_DURATION_MS,
    buffer0_kb: int = DEFAULT_BUFFER0_KB,
    buffer1_kb: int = DEFAULT_BUFFER1_KB,
) -> tuple[bytes, str, dict[str, Any]]:
    """Build deterministic binary (.pb) and textproto (.pbtxt) Perfetto TraceConfig (v2).

    Privacy by default (F7):
    - Excludes device-wide `android.log` completely.
    - Excludes `scan_all_processes_on_start` so pre-existing unrelated app processes are not enumerated.
    - Scopes userspace `atrace_apps` strictly to `clean_pkg`.
    """
    clean_pkg = validate_package(package)
    clean_dur = _validate_int_range(duration_ms, "duration_ms", MIN_DURATION_MS, MAX_DURATION_MS)
    clean_b0 = _validate_int_range(buffer0_kb, "buffer0_kb", MIN_BUFFER_KB, MAX_BUFFER_KB)
    clean_b1 = _validate_int_range(buffer1_kb, "buffer1_kb", MIN_BUFFER_KB, MAX_BUFFER_KB)

    pb = bytearray()
    # buffers[0]: size_kb (1), fill_policy=DISCARD (4 -> 2)
    buf0 = _f_varint(1, clean_b0) + _f_varint(4, FILL_POLICY_DISCARD)
    pb += _f_bytes(1, buf0)
    # buffers[1]: size_kb (1), fill_policy=DISCARD (4 -> 2)
    buf1 = _f_varint(1, clean_b1) + _f_varint(4, FILL_POLICY_DISCARD)
    pb += _f_bytes(1, buf1)

    # data_sources[0]: linux.ftrace -> target_buffer=0, ftrace_config (100)
    ftrace_cfg = bytearray()
    for ev in FTRACE_EVENTS:
        ftrace_cfg += _f_bytes(1, ev)
    for cat in ATRACE_CATEGORIES:
        ftrace_cfg += _f_bytes(2, cat)
    ftrace_cfg += _f_bytes(3, clean_pkg)
    ds0_cfg = _f_bytes(1, "linux.ftrace") + _f_varint(2, 0) + _f_bytes(100, bytes(ftrace_cfg))
    pb += _f_bytes(2, _f_bytes(1, ds0_cfg))

    # data_sources[1]: linux.process_stats -> target_buffer=1, process_stats_config (103)
    # Field 3 = record_thread_names: true; Field 2 (scan_all_processes_on_start) intentionally omitted!
    proc_cfg = _f_varint(3, 1)
    ds1_cfg = _f_bytes(1, "linux.process_stats") + _f_varint(2, 1) + _f_bytes(103, proc_cfg)
    pb += _f_bytes(2, _f_bytes(1, ds1_cfg))

    # duration_ms (3)
    pb += _f_varint(3, clean_dur)
    pb_bytes = bytes(pb)

    # Self-verify wire encoding
    verify_trace_config_pb_bytes(pb_bytes, expected_package=clean_pkg)

    lines = [
        "buffers {",
        f"  size_kb: {clean_b0}",
        "  fill_policy: DISCARD",
        "}",
        "buffers {",
        f"  size_kb: {clean_b1}",
        "  fill_policy: DISCARD",
        "}",
        "data_sources {",
        "  config {",
        '    name: "linux.ftrace"',
        "    target_buffer: 0",
        "    ftrace_config {",
    ]
    for ev in FTRACE_EVENTS:
        lines.append(f'      ftrace_events: "{ev}"')
    for cat in ATRACE_CATEGORIES:
        lines.append(f'      atrace_categories: "{cat}"')
    lines.append(f'      atrace_apps: "{clean_pkg}"')
    lines.extend(
        [
            "    }",
            "  }",
            "}",
            "data_sources {",
            "  config {",
            '    name: "linux.process_stats"',
            "    target_buffer: 1",
            "    process_stats_config {",
            "      record_thread_names: true",
            "    }",
            "  }",
            "}",
            f"duration_ms: {clean_dur}",
            "",
        ]
    )
    pbtxt = "\n".join(lines)
    pbtxt_bytes = pbtxt.encode("utf-8")

    meta = {
        "schema_version": SCHEMA_VERSION,
        "package": clean_pkg,
        "duration_ms": clean_dur,
        "buffers": [
            {"index": 0, "size_kb": clean_b0, "fill_policy": "DISCARD"},
            {"index": 1, "size_kb": clean_b1, "fill_policy": "DISCARD"},
        ],
        "data_sources": ["linux.ftrace", "linux.process_stats"],
        "ftrace_events": list(FTRACE_EVENTS),
        "atrace_categories": list(ATRACE_CATEGORIES),
        "atrace_apps": [clean_pkg],
        "android_log_enabled": False,
        "scan_all_processes_on_start": False,
        "record_thread_names": True,
        "pb_size_bytes": len(pb_bytes),
        "pb_sha256": hashlib.sha256(pb_bytes).hexdigest(),
        "pbtxt_size_bytes": len(pbtxt_bytes),
        "pbtxt_sha256": hashlib.sha256(pbtxt_bytes).hexdigest(),
    }
    return pb_bytes, pbtxt, meta


def write_trace_config_files(
    *,
    package: str,
    out_pb: Path,
    out_pbtxt: Path,
    out_meta: Path | None = None,
    duration_ms: int = DEFAULT_DURATION_MS,
    buffer0_kb: int = DEFAULT_BUFFER0_KB,
    buffer1_kb: int = DEFAULT_BUFFER1_KB,
) -> dict[str, Any]:
    pb_bytes, pbtxt, meta = build_trace_config_bytes_and_text(
        package=package,
        duration_ms=duration_ms,
        buffer0_kb=buffer0_kb,
        buffer1_kb=buffer1_kb,
    )
    out_pb.parent.mkdir(parents=True, exist_ok=True)
    out_pbtxt.parent.mkdir(parents=True, exist_ok=True)
    out_pb.write_bytes(pb_bytes)
    out_pbtxt.write_text(pbtxt, encoding="utf-8")
    if out_meta is not None:
        out_meta.parent.mkdir(parents=True, exist_ok=True)
        out_meta.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta
