"""Bounded background conversion of published host recording segments into MP4."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import errno
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Condition, Lock, Thread
import time
from typing import Any

from apps.admin_console.database.connection import db_session
from apps.admin_console.services import run_storage
from apps.admin_console.services.config_store import _fsync_directory
from artemis.config import TRACES_PATH
from artemis.config.paths import get_app_dir
from artemis.utils.video import get_ffmpeg_path

logger = logging.getLogger(__name__)

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SEGMENT_RECORD = re.compile(r"([0-9]{4})\.json")
_MIN_SEGMENT = 1
_MAX_SEGMENT = 999
REMUX_TIMEOUT_SECONDS = 600.0
REENCODE_TIMEOUT_SECONDS = 1800.0
_ERROR_TAIL_CHARS = 2000


@dataclass(frozen=True)
class ReadyRecording:
    recording_id: str
    session_id: str
    host_id: str
    segments: tuple[Path, ...]
    total_bytes: int
    published_at: float | None


_ReadyRecording = ReadyRecording


def _default_ffmpeg_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)


_ENOSPC_MESSAGES = tuple(
    dict.fromkeys(
        msg for msg in ("no space left on device", os.strerror(errno.ENOSPC).lower()) if msg
    )
)


def _decode_stderr(stderr: bytes | str | None) -> str:
    if stderr is None:
        return ""
    if isinstance(stderr, bytes):
        return stderr.decode(errors="replace")
    return str(stderr)


def _is_disk_full_stderr(stderr_text: str) -> bool:
    lowered = stderr_text.lower()
    return any(marker in lowered for marker in _ENOSPC_MESSAGES)


def _concat_line(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", "'\\''")
    return f"file '{escaped}'\n"


def _safe_id_part(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        return None
    return value


def _required_free_bytes(total_bytes: int) -> int:
    return (total_bytes * 6 + 4) // 5


def _existing_space_path(target_dir: Path, traces_path: Path) -> Path:
    for candidate in (target_dir, target_dir.parent, traces_path):
        if candidate.exists():
            return candidate
    for parent in traces_path.parents:
        if parent.exists():
            return parent
    return Path("/")


class RecordingConversionService:
    """Single-worker background converter from published segment MKVs to one MP4."""

    def __init__(
        self,
        *,
        artifact_root: Path | Callable[[], Path] | None = None,
        work_root: Path | Callable[[], Path] | None = None,
        traces_path: Path | Callable[[], Path] | None = None,
        db_path: Path | Callable[[], Path | None] | None = None,
        clock: Callable[[], float] = time.time,
        disk_usage: Callable[[Path], Any] | None = None,
        ffmpeg_runner: Callable[[list[str], float], Any] | None = None,
    ) -> None:
        self._artifact_root = artifact_root
        self._work_root = work_root
        self._traces_path = traces_path
        self._db_path = db_path
        self._clock = clock
        self._disk_usage = disk_usage
        self._ffmpeg_runner = ffmpeg_runner
        self._cond = Condition()
        self._queue: deque[str] = deque()
        self._queued: set[str] = set()
        self._running: str | None = None
        self._stopping = False
        self._worker: Thread | None = None

    def configure(
        self,
        *,
        artifact_root: Path | Callable[[], Path] | None = None,
        work_root: Path | Callable[[], Path] | None = None,
        traces_path: Path | Callable[[], Path] | None = None,
        db_path: Path | Callable[[], Path | None] | None = None,
    ) -> None:
        with self._cond:
            if artifact_root is not None:
                self._artifact_root = artifact_root
            if work_root is not None:
                self._work_root = work_root
            if traces_path is not None:
                self._traces_path = traces_path
            if db_path is not None:
                self._db_path = db_path

    def _resolve_artifact_root(self) -> Path:
        if callable(self._artifact_root):
            return self._artifact_root()
        if self._artifact_root is not None:
            return self._artifact_root
        return get_app_dir() / "recording-artifacts"

    def _resolve_work_root(self) -> Path:
        if callable(self._work_root):
            return self._work_root()
        if self._work_root is not None:
            return self._work_root
        return get_app_dir() / "recording-conversions"

    def _resolve_traces_path(self) -> Path:
        if callable(self._traces_path):
            return self._traces_path()
        if self._traces_path is not None:
            return self._traces_path
        return Path(TRACES_PATH)

    def _resolve_db_path(self) -> Path | None:
        if callable(self._db_path):
            return self._db_path()
        return self._db_path

    def enqueue(self, recording_id: str) -> bool:
        """Queue ``recording_id`` for background conversion and return immediately."""
        if not isinstance(recording_id, str) or not _UUID.fullmatch(recording_id):
            return False
        with self._cond:
            if self._stopping:
                return False
            if recording_id == self._running or recording_id in self._queued:
                return False
            self._queue.append(recording_id)
            self._queued.add(recording_id)
            if self._worker is None or not self._worker.is_alive():
                self._worker = Thread(
                    target=self._worker_loop,
                    name="recording-conversion-worker",
                    daemon=True,
                )
                self._worker.start()
            self._cond.notify_all()
            return True

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        """Wait until queued and in-flight conversions finish (for tests)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._queue or self._running is not None:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def shutdown(self, *, wait: bool = True, timeout: float | None = 30.0) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            worker = self._worker
        if wait and worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        with self._cond:
            if self._worker is worker and (worker is None or not worker.is_alive()):
                self._worker = None

    def recover_on_launch(self) -> int:
        """Remove leftover temp files and enqueue incomplete or disk-full recordings."""
        traces_path = self._resolve_traces_path()
        host_recordings = traces_path / "host-recordings"
        if host_recordings.is_dir():
            for tmp_file in host_recordings.rglob(".*.mp4.tmp"):
                if tmp_file.is_file():
                    tmp_file.unlink(missing_ok=True)

        artifact_root = self._resolve_artifact_root()
        if not artifact_root.is_dir():
            return 0

        candidates: list[_ReadyRecording] = []
        for entry in sorted(artifact_root.iterdir(), key=lambda path: path.name):
            if not entry.is_dir():
                continue
            ready = self._read_ready_recording(entry.name)
            if ready is not None:
                candidates.append(ready)

        if not candidates:
            return 0

        enqueued = 0
        with db_session(self._resolve_db_path()) as conn:
            for ready in candidates:
                if self._is_tombstoned(conn, ready.session_id):
                    continue
                row = conn.execute(
                    "SELECT status, reason FROM video_recordings WHERE video_id = ?",
                    (ready.recording_id,),
                ).fetchone()
                if row is None or (
                    row["status"] == "processing"
                    or (row["status"] == "failed" and row["reason"] == "disk_full")
                ):
                    if self.enqueue(ready.recording_id):
                        enqueued += 1
        return enqueued

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if not self._queue and self._stopping:
                    return
                recording_id = self._queue.popleft()
                self._queued.discard(recording_id)
                self._running = recording_id
            try:
                self._process_recording(recording_id)
            except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
                logger.exception(
                    "event=recording_conversion_worker_error recording_id=%s", recording_id
                )
            finally:
                with self._cond:
                    self._running = None
                    self._cond.notify_all()

    def read_ready_recording(self, recording_id: str) -> ReadyRecording | None:
        if not _UUID.fullmatch(recording_id):
            return None
        recording_dir = self._resolve_artifact_root() / recording_id
        if not recording_dir.is_dir():
            return None

        records: dict[int, dict[str, Any]] = {}
        last_segments: list[int] = []
        try:
            entries = list(recording_dir.iterdir())
        except OSError:
            return None

        for path in entries:
            match = _SEGMENT_RECORD.fullmatch(path.name)
            if match is None or not path.is_file():
                continue
            segment_num = int(match[1])
            if not _MIN_SEGMENT <= segment_num <= _MAX_SEGMENT:
                continue
            try:
                loaded = json.loads(path.read_bytes())
            except (OSError, ValueError):
                return None
            if not isinstance(loaded, dict):
                return None
            if loaded.get("segment") != segment_num or loaded.get("recording_id") != recording_id:
                return None
            records[segment_num] = loaded
            if loaded.get("last") is True:
                last_segments.append(segment_num)

        if len(last_segments) != 1:
            return None
        last_segment = last_segments[0]

        segments: list[Path] = []
        total_bytes = 0
        session_id: str | None = None
        host_id: str | None = None
        published_at: float | None = None

        for seg in range(1, last_segment + 1):
            record = records.get(seg)
            if record is None:
                return None
            mkv_path = recording_dir / f"{seg:04d}.mkv"
            if not mkv_path.is_file():
                return None
            rec_session = _safe_id_part(record.get("session_id"))
            rec_host = record.get("host_id")
            if rec_session is None or not isinstance(rec_host, str) or not rec_host:
                return None
            if session_id is None:
                session_id = rec_session
                host_id = rec_host
                raw_pub = record.get("published_at")
                published_at = float(raw_pub) if isinstance(raw_pub, (int, float)) else None
            elif rec_session != session_id or rec_host != host_id:
                return None
            try:
                total_bytes += mkv_path.stat().st_size
            except OSError:
                return None
            segments.append(mkv_path)

        if session_id is None or host_id is None:
            return None
        return ReadyRecording(
            recording_id=recording_id,
            session_id=session_id,
            host_id=host_id,
            segments=tuple(segments),
            total_bytes=total_bytes,
            published_at=published_at,
        )

    _read_ready_recording = read_ready_recording

    @staticmethod
    def _is_tombstoned(conn: sqlite3.Connection, session_id: str) -> bool:
        try:
            row = conn.execute(
                "SELECT deleted_at FROM run_meta WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None and row["deleted_at"] is not None

    @staticmethod
    def _resolve_device_id(conn: sqlite3.Connection, session_id: str, host_id: str) -> str:
        try:
            row = conn.execute(
                "SELECT device_ref FROM run_meta WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None and row["device_ref"]:
            try:
                device_ref = json.loads(row["device_ref"])
            except ValueError:
                device_ref = None
            if isinstance(device_ref, dict):
                serial = device_ref.get("serial")
                if isinstance(serial, str) and serial:
                    return serial
        return host_id

    def _resolve_start_time(
        self, conn: sqlite3.Connection, recording_id: str, fallback: float | None
    ) -> float:
        try:
            row = conn.execute(
                "SELECT host_started_at, clock_offset, created_at "
                "FROM host_recording_assignments WHERE recording_id = ?",
                (recording_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None:
            host_started_at = row["host_started_at"]
            clock_offset = row["clock_offset"]
            if host_started_at is not None and clock_offset is not None:
                return float(host_started_at) + float(clock_offset)
            if row["created_at"] is not None:
                return float(row["created_at"])
        if fallback is not None:
            return fallback
        return self._clock()

    def _upsert_processing_row(self, ready: _ReadyRecording) -> str | None:
        """Check ready/tombstone and upsert the ``processing`` row. Returns prior status or ``SKIP``."""
        with db_session(self._resolve_db_path()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT status, local_video_path FROM video_recordings WHERE video_id = ?",
                (ready.recording_id,),
            ).fetchone()
            if existing is not None and existing["status"] == "ready":
                local_path = existing["local_video_path"]
                if isinstance(local_path, str) and local_path and Path(local_path).is_file():
                    conn.rollback()
                    return "SKIP"
            if self._is_tombstoned(conn, ready.session_id):
                conn.rollback()
                logger.info(
                    "event=recording_conversion_skipped reason=run_deleted "
                    "recording_id=%s session_id=%s",
                    ready.recording_id,
                    ready.session_id,
                )
                return "SKIP"

            prior_status: str | None = existing["status"] if existing is not None else None
            device_id = self._resolve_device_id(conn, ready.session_id, ready.host_id)
            start_time = self._resolve_start_time(conn, ready.recording_id, ready.published_at)
            conn.execute(
                """
                INSERT INTO video_recordings (
                    video_id, session_id, device_id, start_time, end_time,
                    local_video_path, status, error, reason
                ) VALUES (?, ?, ?, ?, NULL, NULL, 'processing', NULL, NULL)
                ON CONFLICT(video_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    device_id = excluded.device_id,
                    start_time = excluded.start_time,
                    end_time = NULL,
                    local_video_path = NULL,
                    status = 'processing',
                    error = NULL,
                    reason = NULL
                """,
                (ready.recording_id, ready.session_id, device_id, start_time),
            )
            conn.commit()
            return prior_status

    def _mark_failed(self, recording_id: str, reason: str, error: str) -> None:
        with db_session(self._resolve_db_path()) as conn:
            conn.execute(
                "UPDATE video_recordings "
                "SET status = 'failed', reason = ?, error = ?, local_video_path = NULL, "
                "end_time = COALESCE(end_time, ?) "
                "WHERE video_id = ?",
                (reason, error[-_ERROR_TAIL_CHARS:], self._clock(), recording_id),
            )
            conn.commit()

    def _commit_ready(self, ready: _ReadyRecording, target_path: Path, target_dir: Path) -> None:
        with db_session(self._resolve_db_path()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._is_tombstoned(conn, ready.session_id):
                conn.execute(
                    "DELETE FROM video_recordings WHERE video_id = ?",
                    (ready.recording_id,),
                )
                conn.commit()
                target_path.unlink(missing_ok=True)
                self._prune_empty_dir(target_dir)
                logger.info(
                    "event=recording_conversion_skipped reason=run_deleted "
                    "recording_id=%s session_id=%s",
                    ready.recording_id,
                    ready.session_id,
                )
                return
            end_time = self._clock()
            conn.execute(
                "UPDATE video_recordings "
                "SET status = 'ready', error = NULL, reason = NULL, "
                "local_video_path = ?, end_time = COALESCE(end_time, ?) "
                "WHERE video_id = ?",
                (str(target_path), end_time, ready.recording_id),
            )
            conn.execute(
                "UPDATE sessions SET video_filepath = ? WHERE session_id = ?",
                (str(target_path), ready.session_id),
            )
            conn.commit()

    @staticmethod
    def _prune_empty_dir(directory: Path) -> None:
        try:
            directory.rmdir()
        except OSError:
            pass

    @staticmethod
    def _non_empty_file(path: Path) -> bool:
        try:
            return path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def _process_recording(self, recording_id: str) -> None:
        ready = self._read_ready_recording(recording_id)
        if ready is None:
            return

        prior_status = self._upsert_processing_row(ready)
        if prior_status == "SKIP":
            return

        traces_path = self._resolve_traces_path()
        target_dir = traces_path / "host-recordings" / ready.session_id
        target_path = target_dir / f"{recording_id}.mp4"
        temp_path = target_dir / f".{recording_id}.mp4.tmp"

        # Crash recovery after os.replace but before DB commit: target is already published.
        if prior_status in (None, "processing") and self._non_empty_file(target_path):
            temp_path.unlink(missing_ok=True)
            self._commit_ready(ready, target_path, target_dir)
            return

        required = _required_free_bytes(ready.total_bytes)
        disk_usage = self._disk_usage if self._disk_usage is not None else run_storage.disk_usage
        space_path = _existing_space_path(target_dir, traces_path)
        try:
            free_bytes = disk_usage(space_path).free
        except OSError as exc:
            reason = "disk_full" if exc.errno == errno.ENOSPC else "conversion_failed"
            self._mark_failed(recording_id, reason, str(exc))
            return
        if free_bytes < required:
            self._mark_failed(
                recording_id,
                "disk_full",
                f"insufficient disk space: free={free_bytes} required={required}",
            )
            return

        work_root = self._resolve_work_root()
        concat_path = work_root / f"{recording_id}.concat.txt"
        runner = self._ffmpeg_runner if self._ffmpeg_runner is not None else _default_ffmpeg_runner
        replaced = False

        try:
            work_root.mkdir(mode=0o700, exist_ok=True)
            os.chmod(work_root, 0o700)
            target_dir.mkdir(parents=True, exist_ok=True)
            temp_path.unlink(missing_ok=True)

            concat_contents = "".join(_concat_line(segment) for segment in ready.segments)
            concat_path.write_text(concat_contents, encoding="utf-8")

            ffmpeg = get_ffmpeg_path()
            remux_cmd = [
                ffmpeg,
                "-y",
                "-fflags",
                "+genpts",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(temp_path),
            ]
            result = runner(remux_cmd, REMUX_TIMEOUT_SECONDS)
            remux_stderr = _decode_stderr(getattr(result, "stderr", None))
            if result.returncode != 0 and _is_disk_full_stderr(remux_stderr):
                temp_path.unlink(missing_ok=True)
                self._mark_failed(
                    recording_id,
                    "disk_full",
                    remux_stderr[-_ERROR_TAIL_CHARS:]
                    or f"ffmpeg exited with code {result.returncode} and no output",
                )
                return
            if result.returncode != 0:
                temp_path.unlink(missing_ok=True)
                reencode_cmd = [
                    ffmpeg,
                    "-y",
                    "-fflags",
                    "+genpts+discardcorrupt",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_path),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-f",
                    "mp4",
                    str(temp_path),
                ]
                result = runner(reencode_cmd, REENCODE_TIMEOUT_SECONDS)

            stderr_text = _decode_stderr(getattr(result, "stderr", None))
            if result.returncode != 0 or not self._non_empty_file(temp_path):
                temp_path.unlink(missing_ok=True)
                reason = "disk_full" if _is_disk_full_stderr(stderr_text) else "conversion_failed"
                self._mark_failed(
                    recording_id,
                    reason,
                    stderr_text[-_ERROR_TAIL_CHARS:]
                    or f"ffmpeg exited with code {result.returncode} and no output",
                )
                return

            temp_fd = os.open(temp_path, os.O_RDONLY)
            try:
                os.fsync(temp_fd)
            finally:
                os.close(temp_fd)
            os.replace(temp_path, target_path)
            replaced = True
            _fsync_directory(target_dir)
        except subprocess.TimeoutExpired as exc:
            temp_path.unlink(missing_ok=True)
            stderr_text = _decode_stderr(exc.stderr)
            self._mark_failed(
                recording_id,
                "disk_full" if _is_disk_full_stderr(stderr_text) else "conversion_failed",
                stderr_text[-_ERROR_TAIL_CHARS:] or str(exc),
            )
            return
        except (OSError, subprocess.SubprocessError) as exc:
            temp_path.unlink(missing_ok=True)
            if replaced:
                target_path.unlink(missing_ok=True)
            reason = (
                "disk_full"
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                else "conversion_failed"
            )
            self._mark_failed(recording_id, reason, str(exc))
            return
        finally:
            concat_path.unlink(missing_ok=True)

        self._commit_ready(ready, target_path, target_dir)


_default_service_lock = Lock()
_default_service: RecordingConversionService | None = None


def get_conversion_service(
    *,
    artifact_root: Path | Callable[[], Path] | None = None,
    work_root: Path | Callable[[], Path] | None = None,
    traces_path: Path | Callable[[], Path] | None = None,
    db_path: Path | Callable[[], Path | None] | None = None,
) -> RecordingConversionService:
    global _default_service
    with _default_service_lock:
        if _default_service is None:
            _default_service = RecordingConversionService(
                artifact_root=artifact_root,
                work_root=work_root,
                traces_path=traces_path,
                db_path=db_path,
            )
        else:
            _default_service.configure(
                artifact_root=artifact_root,
                work_root=work_root,
                traces_path=traces_path,
                db_path=db_path,
            )
        return _default_service


def reset_default_conversion_service() -> None:
    global _default_service
    with _default_service_lock:
        service = _default_service
        _default_service = None
    if service is not None:
        service.shutdown(wait=True)


def recover_on_launch() -> int:
    return get_conversion_service().recover_on_launch()
