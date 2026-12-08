"""Unit tests for bounded host recording segment conversion (CHE-11845)."""

from __future__ import annotations

from contextlib import closing
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from apps.admin_console.database.repositories.run_catalog_repository import run_catalog_repo
from apps.admin_console.routers import media as media_router
from apps.admin_console.services import media_service as ms_module
from apps.admin_console.services import recording_conversion as rc_module
from apps.admin_console.services import run_purge, run_storage
from apps.admin_console.services.media_service import MediaService
from apps.admin_console.services.recording_assignments import RecordingAssignmentStore
from apps.admin_console.services.recording_conversion import RecordingConversionService
from artemis.data_engine.storage import StorageManager
from artemis.utils.video import get_ffmpeg_path, get_ffprobe_path

HOST_ID = "host-1"
SERIAL = "emulator-5554"


def _seed_run(
    db_path: Path,
    traces_path: Path,
    session_id: str,
    *,
    host_id: str = HOST_ID,
    serial: str | None = SERIAL,
    host_started_at: float | None = None,
    clock_offset: float | None = None,
    created_at: float = 1_700_000_000.0,
) -> str:
    StorageManager(db_path=db_path, base_trace_dir=traces_path)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        device_info = {"device_id": serial} if serial else {}
        conn.execute(
            "INSERT INTO sessions (session_id, initial_goal, start_time, end_time, status, device_info) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                "record test",
                created_at,
                created_at + 10.0,
                "completed",
                json.dumps(device_info),
            ),
        )
    store = RecordingAssignmentStore(db_path, clock=lambda: created_at)
    assignment = store.assign(host_id, session_id, 1)
    if host_started_at is not None and clock_offset is not None:
        assert store.mark_ready(host_id, assignment.recording_id, 1, host_started_at, clock_offset)
    return assignment.recording_id


def _publish_segment(
    artifact_root: Path,
    recording_id: str,
    session_id: str,
    segment: int,
    payload: bytes,
    *,
    last: bool = False,
    host_id: str = HOST_ID,
    published_at: float = 1_700_000_050.0,
) -> tuple[Path, Path]:
    rec_dir = artifact_root / recording_id
    rec_dir.mkdir(parents=True, exist_ok=True)
    mkv_path = rec_dir / f"{segment:04d}.mkv"
    json_path = rec_dir / f"{segment:04d}.json"
    mkv_path.write_bytes(payload)
    os.chmod(mkv_path, 0o400)
    json_path.write_text(
        json.dumps(
            {
                "host_id": host_id,
                "session_id": session_id,
                "recording_id": recording_id,
                "segment": segment,
                "last": last,
                "length": len(payload),
                "sha256": sha256(payload).hexdigest(),
                "published_at": published_at,
            }
        ),
        encoding="utf-8",
    )
    return mkv_path, json_path


def _video_row(db_path: Path, recording_id: str) -> dict[str, Any] | None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM video_recordings WHERE video_id = ?", (recording_id,)
        ).fetchone()
        return dict(row) if row is not None else None


def _session_video_filepath(db_path: Path, session_id: str) -> str | None:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT video_filepath FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return row[0] if row is not None else None


def _make_service(
    tmp_path: Path,
    *,
    clock: Any = lambda: 1_700_000_100.0,
    disk_usage: Any = None,
    ffmpeg_runner: Any = None,
) -> RecordingConversionService:
    return RecordingConversionService(
        artifact_root=tmp_path / "recording-artifacts",
        work_root=tmp_path / "recording-conversions",
        traces_path=tmp_path / "traces",
        db_path=tmp_path / "data_engine.db",
        clock=clock,
        disk_usage=disk_usage,
        ffmpeg_runner=ffmpeg_runner,
    )


def _output_arg(cmd: list[str]) -> Path:
    return Path(cmd[-1])


def _ffmpeg_available() -> bool:
    ffmpeg = get_ffmpeg_path()
    return os.path.isabs(ffmpeg) or shutil.which(ffmpeg) is not None


def _generate_mkv(path: Path, color: str, duration: float = 0.5) -> bytes:
    ffmpeg = get_ffmpeg_path()
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=64x64:r=10:d={duration}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path.read_bytes()


def test_ready_check_requires_contiguous_segments_and_last_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        _output_arg(cmd).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=fake_runner,
    )
    try:
        # 1. Only segment 2 of 2 (segment 1 missing) -> no conversion and no row.
        s_missing = str(uuid4())
        rec_missing = _seed_run(db_path, traces, s_missing)
        _publish_segment(artifacts, rec_missing, s_missing, 2, b"seg2", last=True)
        service.enqueue(rec_missing)
        assert service.wait_for_idle(5.0)
        assert calls == []
        assert _video_row(db_path, rec_missing) is None

        # 2. Segment 1 without any last=True segment -> no conversion and no row.
        s_no_last = str(uuid4())
        rec_no_last = _seed_run(db_path, traces, s_no_last)
        _publish_segment(artifacts, rec_no_last, s_no_last, 1, b"seg1", last=False)
        service.enqueue(rec_no_last)
        assert service.wait_for_idle(5.0)
        assert calls == []
        assert _video_row(db_path, rec_no_last) is None

        # 3. Segments 1 and 2 with 2 last=True -> converts.
        s_ready = str(uuid4())
        rec_ready = _seed_run(db_path, traces, s_ready)
        _publish_segment(artifacts, rec_ready, s_ready, 1, b"seg1", last=False)
        _publish_segment(artifacts, rec_ready, s_ready, 2, b"seg2", last=True)
        service.enqueue(rec_ready)
        assert service.wait_for_idle(5.0)
        assert len(calls) == 1
        row = _video_row(db_path, rec_ready)
        assert row is not None and row["status"] == "ready"
    finally:
        service.shutdown()


def _probe_duration_seconds(path: Path) -> float:
    if shutil.which("ffprobe") is not None:
        probe = subprocess.run(
            [
                get_ffprobe_path(),
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        return float(json.loads(probe.stdout)["format"]["duration"])

    # CI containers bundle ffmpeg via imageio_ffmpeg without a separate ffprobe binary.
    probe = subprocess.run(
        [get_ffmpeg_path(), "-i", str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr)
    assert match is not None, probe.stderr
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def test_real_ffmpeg_concatenates_two_mkv_segments_to_playable_mp4(tmp_path: Path) -> None:
    if not _ffmpeg_available():
        pytest.skip("ffmpeg is not available")

    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    session_id = str(uuid4())
    recording_id = _seed_run(
        db_path,
        traces,
        session_id,
        host_started_at=1_700_000_010.5,
        clock_offset=2.5,
    )

    seg1_bytes = _generate_mkv(tmp_path / "gen1.mkv", "blue", duration=0.5)
    seg2_bytes = _generate_mkv(tmp_path / "gen2.mkv", "red", duration=0.5)
    _publish_segment(artifacts, recording_id, session_id, 1, seg1_bytes, last=False)
    _publish_segment(artifacts, recording_id, session_id, 2, seg2_bytes, last=True)

    service = _make_service(tmp_path)
    try:
        service.enqueue(recording_id)
        assert service.wait_for_idle(30.0)
    finally:
        service.shutdown()

    target_path = traces / "host-recordings" / session_id / f"{recording_id}.mp4"
    assert target_path.is_file() and target_path.stat().st_size > 0
    assert (tmp_path / "recording-conversions").stat().st_mode & 0o777 == 0o700
    assert not list((tmp_path / "recording-conversions").iterdir())

    duration = _probe_duration_seconds(target_path)
    assert 0.7 <= duration <= 1.5

    row = _video_row(db_path, recording_id)
    assert row is not None
    assert row["video_id"] == recording_id
    assert row["session_id"] == session_id
    assert row["device_id"] == SERIAL
    assert row["status"] == "ready"
    assert row["local_video_path"] == str(target_path)
    assert row["start_time"] == pytest.approx(1_700_000_013.0)
    assert row["end_time"] == pytest.approx(1_700_000_100.0)
    assert _session_video_filepath(db_path, session_id) == str(target_path)


def test_nonzero_remux_and_reencode_marks_conversion_failed_without_touching_sources(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    session_id = str(uuid4())
    recording_id = _seed_run(db_path, traces, session_id, serial=None)
    mkv1, json1 = _publish_segment(artifacts, recording_id, session_id, 1, b"bad-mkv", last=True)
    calls: list[tuple[list[str], float]] = []
    long_err = b"x" * 2500 + b"TAIL-ERROR"

    def failing_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, timeout))
        _output_arg(cmd).write_bytes(b"partial-output")
        return subprocess.CompletedProcess(cmd, 1, b"", long_err)

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=failing_runner,
    )
    try:
        service.enqueue(recording_id)
        assert service.wait_for_idle(5.0)
        assert service.recover_on_launch() == 0  # conversion_failed is not retried automatically
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    assert len(calls) == 2
    assert calls[0][1] == rc_module.REMUX_TIMEOUT_SECONDS
    assert calls[1][1] == rc_module.REENCODE_TIMEOUT_SECONDS
    assert "-c" in calls[0][0] and "copy" in calls[0][0]
    assert "libx264" in calls[1][0] and "ultrafast" in calls[1][0]

    target_dir = traces / "host-recordings" / session_id
    assert not (target_dir / f"{recording_id}.mp4").exists()
    assert not (target_dir / f".{recording_id}.mp4.tmp").exists()
    assert mkv1.read_bytes() == b"bad-mkv"
    assert json1.is_file()

    row = _video_row(db_path, recording_id)
    assert row is not None
    assert row["status"] == "failed"
    assert row["reason"] == "conversion_failed"
    assert row["device_id"] == HOST_ID  # fallback when run_meta.device_ref has no serial
    assert row["local_video_path"] is None
    assert row["error"].endswith("TAIL-ERROR")
    assert len(row["error"]) == 2000


def test_nonzero_remux_succeeds_on_reencode_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    session_id = str(uuid4())
    recording_id = _seed_run(db_path, traces, session_id)
    _publish_segment(artifacts, recording_id, session_id, 1, b"seg1", last=True)
    attempt = {"count": 0}

    def fallback_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        attempt["count"] += 1
        if attempt["count"] == 1:
            return subprocess.CompletedProcess(cmd, 1, b"", b"remux error")
        _output_arg(cmd).write_bytes(b"reencoded-mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=fallback_runner,
    )
    try:
        service.enqueue(recording_id)
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    assert attempt["count"] == 2
    row = _video_row(db_path, recording_id)
    assert row is not None and row["status"] == "ready"
    assert (
        traces / "host-recordings" / session_id / f"{recording_id}.mp4"
    ).read_bytes() == b"reencoded-mp4"


@pytest.mark.parametrize(
    "failure_mode",
    ["free_check", "write_enospc", "replace_enospc", "remux_enospc_exit", "reencode_enospc_exit"],
)
def test_full_disk_sets_disk_full_and_recovers_on_launch_when_space_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    session_id = str(uuid4())
    recording_id = _seed_run(db_path, traces, session_id)
    _publish_segment(artifacts, recording_id, session_id, 1, b"x" * 100, last=True)

    disk = SimpleNamespace(free=119 if failure_mode == "free_check" else 10_000_000)
    fail_once = {"active": True}
    calls: list[list[str]] = []

    def runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        if fail_once["active"]:
            if failure_mode == "write_enospc":
                _output_arg(cmd).write_bytes(b"partial")
                raise OSError(errno.ENOSPC, "No space left on device")
            if failure_mode == "remux_enospc_exit":
                _output_arg(cmd).write_bytes(b"partial")
                return subprocess.CompletedProcess(
                    cmd, 228, b"", b"av_interleaved_write_frame(): No space left on device\n"
                )
            if failure_mode == "reencode_enospc_exit":
                if "-c" in cmd and "copy" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, b"", b"remux error\n")
                _output_arg(cmd).write_bytes(b"partial")
                return subprocess.CompletedProcess(
                    cmd, 228, b"", b"Error closing file: No space left on device\n"
                )
        _output_arg(cmd).write_bytes(b"full-mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    real_replace = os.replace

    def flaky_replace(src: Any, dst: Any) -> None:
        if (
            failure_mode == "replace_enospc"
            and fail_once["active"]
            and Path(dst).name == f"{recording_id}.mp4"
        ):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    service = _make_service(tmp_path, disk_usage=lambda _p: disk, ffmpeg_runner=runner)
    try:
        service.enqueue(recording_id)
        assert service.wait_for_idle(5.0)

        if failure_mode == "remux_enospc_exit":
            assert len(calls) == 1  # disk_full on remux does not fall through to re-encode
        elif failure_mode == "reencode_enospc_exit":
            assert len(calls) == 2

        row = _video_row(db_path, recording_id)
        assert row is not None
        assert row["status"] == "failed"
        assert row["reason"] == "disk_full"
        assert row["local_video_path"] is None
        target_dir = traces / "host-recordings" / session_id
        assert not (target_dir / f"{recording_id}.mp4").exists()
        assert not (target_dir / f".{recording_id}.mp4.tmp").exists()

        disk.free = 10_000_000
        fail_once["active"] = False
        assert service.recover_on_launch() == 1
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    row = _video_row(db_path, recording_id)
    assert row is not None and row["status"] == "ready"
    assert (
        traces / "host-recordings" / session_id / f"{recording_id}.mp4"
    ).read_bytes() == b"full-mp4"


def test_restart_recovery_handles_crash_after_replace_and_crash_before_replace(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"

    # Case A: Crash after os.replace, before DB row update (row still processing, MP4 already on disk).
    sess_a = str(uuid4())
    rec_a = _seed_run(db_path, traces, sess_a)
    _publish_segment(artifacts, rec_a, sess_a, 1, b"seg-a", last=True)
    dir_a = traces / "host-recordings" / sess_a
    dir_a.mkdir(parents=True, exist_ok=True)
    (dir_a / f"{rec_a}.mp4").write_bytes(b"already-replaced-mp4")
    (dir_a / f".{rec_a}.mp4.tmp").write_bytes(b"leftover-tmp")
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO video_recordings (video_id, session_id, device_id, start_time, status) "
            "VALUES (?, ?, ?, ?, 'processing')",
            (rec_a, sess_a, SERIAL, 1_700_000_000.0),
        )

    # Case B: Crash before os.replace (stale .tmp left behind, no target MP4, row missing).
    sess_b = str(uuid4())
    rec_b = _seed_run(db_path, traces, sess_b)
    _publish_segment(artifacts, rec_b, sess_b, 1, b"seg-b", last=True)
    dir_b = traces / "host-recordings" / sess_b
    dir_b.mkdir(parents=True, exist_ok=True)
    stale_tmp = dir_b / f".{rec_b}.mp4.tmp"
    stale_tmp.write_bytes(b"crashed-tmp")

    converted: list[str] = []

    def runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        out = _output_arg(cmd)
        converted.append(out.name)
        out.write_bytes(b"recovered-mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=runner,
    )
    try:
        assert service.recover_on_launch() == 2
        assert not stale_tmp.exists()
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    assert converted == [f".{rec_b}.mp4.tmp"]
    assert not (dir_a / f".{rec_a}.mp4.tmp").exists()
    assert (dir_a / f"{rec_a}.mp4").read_bytes() == b"already-replaced-mp4"
    assert (dir_b / f"{rec_b}.mp4").read_bytes() == b"recovered-mp4"
    row_a = _video_row(db_path, rec_a)
    row_b = _video_row(db_path, rec_b)
    assert row_a is not None and row_a["status"] == "ready"
    assert row_b is not None and row_b["status"] == "ready"


def test_tombstoned_run_before_start_and_between_ffmpeg_and_commit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=rc_module.__name__)
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"

    # 1. Deleted before job starts: no row and no file.
    sess_before = str(uuid4())
    rec_before = _seed_run(db_path, traces, sess_before)
    _publish_segment(artifacts, rec_before, sess_before, 1, b"seg", last=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE run_meta SET deleted_at = 1.0 WHERE session_id = ?", (sess_before,))

    # 2. Deleted between ffmpeg and commit: published MP4 removed, no ready row.
    sess_mid = str(uuid4())
    rec_mid = _seed_run(db_path, traces, sess_mid)
    _publish_segment(artifacts, rec_mid, sess_mid, 1, b"seg", last=True)

    def runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        _output_arg(cmd).write_bytes(b"mp4-to-discard")
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE run_meta SET deleted_at = 2.0 WHERE session_id = ?", (sess_mid,))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=runner,
    )
    try:
        service.enqueue(rec_before)
        assert service.wait_for_idle(5.0)
        assert _video_row(db_path, rec_before) is None
        assert not (traces / "host-recordings" / sess_before).exists()
        assert any(
            "event=recording_conversion_skipped reason=run_deleted" in m for m in caplog.messages
        )

        service.enqueue(rec_mid)
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    assert not (traces / "host-recordings" / sess_mid / f"{rec_mid}.mp4").exists()
    row_mid = _video_row(db_path, rec_mid)
    assert row_mid is None or row_mid["status"] != "ready"


def test_duplicate_enqueue_converts_once_and_ffmpeg_concurrency_is_one(tmp_path: Path) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"

    recs: list[str] = []
    for _ in range(3):
        sid = str(uuid4())
        rid = _seed_run(db_path, traces, sid)
        _publish_segment(artifacts, rid, sid, 1, b"seg", last=True)
        recs.append(rid)

    lock = Lock()
    active = 0
    max_active = 0
    started_first = Event()
    release_first = Event()
    call_counts: dict[str, int] = {}

    def runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        nonlocal active, max_active
        out = _output_arg(cmd)
        rid = out.name.removeprefix(".").removesuffix(".mp4.tmp")
        with lock:
            active += 1
            max_active = max(max_active, active)
            call_counts[rid] = call_counts.get(rid, 0) + 1
            first_call = sum(call_counts.values()) == 1
        if first_call:
            started_first.set()
            assert release_first.wait(timeout=5.0)
        out.write_bytes(b"mp4")
        with lock:
            active -= 1
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=runner,
    )
    try:
        assert service.enqueue(recs[0]) is True
        assert started_first.wait(timeout=5.0)
        # Duplicate while running is ignored; enqueueing two more queues them serially.
        assert service.enqueue(recs[0]) is False
        assert service.enqueue(recs[1]) is True
        assert service.enqueue(recs[1]) is False
        assert service.enqueue(recs[2]) is True
        release_first.set()
        assert service.wait_for_idle(5.0)

        # Enqueue again after ready is a no-op.
        assert service.enqueue(recs[0]) is True
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    assert max_active == 1
    assert call_counts == {recs[0]: 1, recs[1]: 1, recs[2]: 1}


def test_run_purge_removes_converted_mp4_and_build_video_index_ignores_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "data_engine.db"
    traces = tmp_path / "traces"
    artifacts = tmp_path / "recording-artifacts"
    monkeypatch.setattr(run_catalog_repo, "db_path", db_path)
    monkeypatch.setattr(run_catalog_repo, "traces_dir", traces)
    monkeypatch.setattr(ms_module, "TRACES_PATH", traces)
    monkeypatch.setattr(ms_module, "WORKSPACE_ROOT", tmp_path)

    session_id = str(uuid4())
    recording_id = _seed_run(db_path, traces, session_id)
    _publish_segment(artifacts, recording_id, session_id, 1, b"seg", last=True)

    service = _make_service(
        tmp_path,
        disk_usage=lambda _p: SimpleNamespace(free=10_000_000),
        ffmpeg_runner=lambda cmd, _t: (
            _output_arg(cmd).write_bytes(b"mp4-bytes"),
            subprocess.CompletedProcess(cmd, 0, b"", b""),
        )[1],
    )
    try:
        service.enqueue(recording_id)
        assert service.wait_for_idle(5.0)
    finally:
        service.shutdown()

    target_dir = traces / "host-recordings" / session_id
    mp4_path = target_dir / f"{recording_id}.mp4"
    assert mp4_path.is_file()

    # Leftover temp file under TRACES_PATH or host-recordings must never appear in build_video_index().
    stray_tmp = traces / f".{recording_id}.mp4.tmp"
    stray_tmp.write_bytes(b"tmp")
    nested_tmp = target_dir / f".{recording_id}.mp4.tmp"
    nested_tmp.write_bytes(b"tmp")
    index = MediaService.build_video_index()
    assert not any(".mp4.tmp" in url for url in index.values())
    assert f".{recording_id}.mp4" not in index
    stray_tmp.unlink()
    nested_tmp.unlink()

    run_purge.purge_run(db_path, traces, session_id, vacuum=False)
    assert not mp4_path.exists()
    assert not target_dir.exists()


def test_session_video_endpoint_reports_processing_while_converting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = SimpleNamespace(
        get_video_recordings_map=lambda: {},
        get_session_by_id=lambda sid: {"session_id": sid, "status": "completed"},
        get_video_recording_for_session=lambda sid: {"session_id": sid, "status": "processing"},
    )
    monkeypatch.setattr(media_router, "session_repo", repo)
    monkeypatch.setattr(media_router.media_service, "build_video_index", lambda: {})
    result = media_router._get_session_video_sync("sess-processing")
    assert result["status"] == "processing"
    assert result["has_video"] is False
