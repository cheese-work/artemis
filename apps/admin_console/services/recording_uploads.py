"""Durable staging and atomic artifact publish for resumable host recording segments."""

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
import errno
from hashlib import sha256 as sha256_digest
import json
import os
from pathlib import Path
import re
from threading import Lock
import time
from typing import Any
from uuid import uuid4

from apps.admin_console.services import run_storage
from apps.admin_console.services.config_store import _atomic_write, _fsync_directory

MAX_CHUNK_BYTES = 8 * 1024 * 1024
_HASH_CHUNK_BYTES = 64 * 1024
_MAX_UPLOADS_PER_HOST = 2
_MIN_SEGMENT = 1
_MAX_SEGMENT = 999
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
_SEGMENT_STEM = re.compile(r"[0-9]{4}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class InvalidUpload(ValueError):
    pass


class UploadConflict(Exception):
    pass


class UploadNotFound(Exception):
    pass


class InsufficientStorage(Exception):
    pass


class TooManyUploads(Exception):
    pass


class ChunkTooLarge(Exception):
    pass


class DeclaredLengthExceeded(Exception):
    pass


class ChecksumMismatch(Exception):
    pass


class FileChecksumMismatch(Exception):
    pass


class OffsetConflict(Exception):
    def __init__(self, durable_offset: int) -> None:
        super().__init__(durable_offset)
        self.durable_offset = durable_offset


@dataclass(frozen=True)
class _Upload:
    upload_id: str
    host_id: str
    session_id: str
    recording_id: str
    declared_length: int
    sha256: str
    offset: int
    created_at: float
    updated_at: float
    segment: int = 1
    last: bool = False
    complete: bool = False


def _file_sha256(path: Path) -> str:
    digest = sha256_digest()
    with path.open("rb") as stream:
        while block := stream.read(_HASH_CHUNK_BYTES):
            digest.update(block)
    return digest.hexdigest()


def _range_sha256(path: Path, offset: int, length: int) -> str:
    digest = sha256_digest()
    remaining = length
    with path.open("rb") as stream:
        stream.seek(offset)
        while remaining > 0:
            block = stream.read(min(_HASH_CHUNK_BYTES, remaining))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


class RecordingUploadStore:
    def __init__(
        self,
        staging_root: Path,
        artifact_root: Path | None = None,
        max_declared_bytes: int = 1024**3,
        clock: Callable[[], float] = time.time,
        disk_usage: Callable[[Path], Any] | None = None,
        abandoned_after_seconds: float = 24 * 3600,
        on_abandoned: Callable[[str, str], None] | None = None,
    ) -> None:
        self.clock = clock
        self._root = staging_root
        self._artifact_root = (
            artifact_root
            if artifact_root is not None
            else (
                staging_root.parent / "recording-artifacts"
                if staging_root.name == "recording-uploads"
                else staging_root.parent / f"{staging_root.name}-artifacts"
            )
        )
        if self._root.resolve() == self._artifact_root.resolve():
            raise ValueError("staging and artifact roots must be distinct directories")
        self._max_declared_bytes = max_declared_bytes
        self._disk_usage = disk_usage
        self._abandoned_after_seconds = abandoned_after_seconds
        self._on_abandoned = on_abandoned
        self._deleted_run_uploads: deque[tuple[str, str]] = deque(maxlen=256)
        self._lock = Lock()
        self._pending_directory_syncs: dict[Path, None] = {}
        self._root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self._root, 0o700)
        self._artifact_root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self._artifact_root, 0o700)
        _fsync_directory(self._root.parent)
        if self._artifact_root.parent != self._root.parent:
            _fsync_directory(self._artifact_root.parent)
        if os.stat(self._root).st_dev != os.stat(self._artifact_root).st_dev:
            raise OSError(errno.EXDEV, "staging and artifact roots must be on the same filesystem")
        self._recover()

    def create(
        self,
        host_id: str,
        session_id: str,
        recording_id: str,
        declared_length: int,
        sha256: str,
        segment: int = 1,
        last: bool = False,
    ) -> tuple[str, int, bool]:
        if not (
            isinstance(session_id, str)
            and _UUID.fullmatch(session_id)
            and isinstance(recording_id, str)
            and _UUID.fullmatch(recording_id)
            and isinstance(sha256, str)
            and _SHA256.fullmatch(sha256)
            and type(declared_length) is int
            and 0 < declared_length <= self._max_declared_bytes
            and type(segment) is int
            and _MIN_SEGMENT <= segment <= _MAX_SEGMENT
            and type(last) is bool
        ):
            raise InvalidUpload(
                "invalid recording identifiers, segment, checksum, or declared length"
            )

        abandoned_unfinished: list[tuple[str, str]] = []
        skip_recording_id: str | None = None
        try:
            with self._lock:
                self._sync_pending_directories()
                now = self.clock()
                retained_uploads, _, abandoned_unfinished = self._sweep_abandoned(now)
                for upload in retained_uploads:
                    if (upload.host_id, upload.recording_id, upload.segment) != (
                        host_id,
                        recording_id,
                        segment,
                    ):
                        continue
                    if (upload.declared_length, upload.sha256) != (declared_length, sha256):
                        raise UploadConflict
                    if not upload.complete:
                        skip_recording_id = recording_id
                    return upload.upload_id, upload.offset, upload.complete

                published = self._read_published_record(recording_id, segment)
                if published is not None:
                    if published.get("host_id") != host_id or (
                        published.get("length"),
                        published.get("sha256"),
                    ) != (declared_length, sha256):
                        raise UploadConflict
                    return uuid4().hex, declared_length, True

                active_uploads = [upload for upload in retained_uploads if not upload.complete]
                if (
                    sum(upload.host_id == host_id for upload in active_uploads)
                    >= _MAX_UPLOADS_PER_HOST
                ):
                    raise TooManyUploads

                outstanding_bytes = declared_length + sum(
                    upload.declared_length - upload.offset for upload in active_uploads
                )
                required_bytes = outstanding_bytes + (outstanding_bytes + 4) // 5
                disk_usage = (
                    self._disk_usage if self._disk_usage is not None else run_storage.disk_usage
                )
                if disk_usage(self._root).free < required_bytes:
                    raise InsufficientStorage

                upload_id = uuid4().hex
                upload = _Upload(
                    upload_id=upload_id,
                    host_id=host_id,
                    session_id=session_id,
                    recording_id=recording_id,
                    declared_length=declared_length,
                    sha256=sha256,
                    offset=0,
                    created_at=now,
                    updated_at=now,
                    segment=segment,
                    last=last,
                    complete=False,
                )
                part_path = self._root / f"{upload_id}.part"
                self._mark_directory_dirty(self._root)
                descriptor = os.open(part_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                self._write_metadata(upload)
                skip_recording_id = recording_id
                return upload_id, 0, False
        finally:
            self._notify_abandoned(abandoned_unfinished, skip_recording_id=skip_recording_id)

    def sweep_abandoned(self) -> list[str]:
        """Remove expired staging records and return their upload IDs."""
        with self._lock:
            self._sync_pending_directories()
            _, deleted_ids, abandoned_unfinished = self._sweep_abandoned(self.clock())
        self._notify_abandoned(abandoned_unfinished)
        return deleted_ids

    def _notify_abandoned(
        self,
        abandoned: list[tuple[str, str]],
        *,
        skip_recording_id: str | None = None,
    ) -> None:
        if self._on_abandoned is None:
            return
        seen: set[tuple[str, str]] = set()
        for session_id, recording_id in abandoned:
            if recording_id == skip_recording_id or (session_id, recording_id) in seen:
                continue
            seen.add((session_id, recording_id))
            self._on_abandoned(session_id, recording_id)

    def offset(self, host_id: str, upload_id: str) -> tuple[int, bool]:
        with self._lock:
            upload = self._owned_upload(host_id, upload_id)
            return upload.offset, upload.complete

    def upload_info_for(self, host_id: str, upload_id: str) -> tuple[str, str] | None:
        """Return ``(session_id, recording_id)`` for an upload owned by ``host_id``, if present."""
        if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
            return None
        with self._lock:
            try:
                upload = self._read_metadata(self._root / f"{upload_id}.json")
            except FileNotFoundError:
                return None
            if upload.host_id != host_id:
                return None
            return upload.session_id, upload.recording_id

    def recording_id_for(self, host_id: str, upload_id: str) -> str | None:
        """Return the recording ID for an upload owned by ``host_id``, if present."""
        info = self.upload_info_for(host_id, upload_id)
        return info[1] if info is not None else None

    def was_aborted_for_deleted_run(self, host_id: str, upload_id: str) -> bool:
        if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
            return False
        with self._lock:
            return (host_id, upload_id) in self._deleted_run_uploads

    def abort_for_deleted_run(self, host_id: str, upload_id: str) -> bool:
        """Remove a staging upload whose run was tombstoned; False if missing or foreign."""
        if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
            return False
        with self._lock:
            try:
                upload = self._read_metadata(self._root / f"{upload_id}.json")
            except FileNotFoundError:
                return (host_id, upload_id) in self._deleted_run_uploads
            if upload.host_id != host_id:
                return False
            self._delete_upload(upload_id)
            if (host_id, upload_id) not in self._deleted_run_uploads:
                self._deleted_run_uploads.append((host_id, upload_id))
            return True

    def append(
        self, host_id: str, upload_id: str, offset: int, chunk: bytes, chunk_sha256: str
    ) -> tuple[int, bool]:
        with self._lock:
            upload = self._owned_upload(host_id, upload_id)
            if len(chunk) > MAX_CHUNK_BYTES:
                raise ChunkTooLarge
            if sha256_digest(chunk).hexdigest() != chunk_sha256:
                raise ChecksumMismatch
            if type(offset) is not int or offset < 0:
                raise OffsetConflict(upload.offset)
            end = offset + len(chunk)
            if end > upload.declared_length:
                raise DeclaredLengthExceeded

            part_path = self._root / f"{upload_id}.part"
            if upload.complete:
                if offset == upload.offset:
                    return upload.offset, True
                artifact_path = self._artifact_file_path(upload.recording_id, upload.segment)
                if end <= upload.offset and (
                    _range_sha256(artifact_path, offset, len(chunk)) == chunk_sha256
                ):
                    return upload.offset, True
                raise OffsetConflict(upload.offset)

            if offset != upload.offset:
                if end <= upload.offset and (
                    _range_sha256(part_path, offset, len(chunk)) == chunk_sha256
                ):
                    return upload.offset, False
                raise OffsetConflict(upload.offset)

            with part_path.open("r+b") as part:
                part.seek(offset)
                part.write(chunk)
                part.truncate(end)
                part.flush()
                os.fsync(part.fileno())

            if end == upload.declared_length:
                if _file_sha256(part_path) != upload.sha256:
                    self._delete_upload(upload_id)
                    raise FileChecksumMismatch
                committed = replace(upload, offset=end, updated_at=self.clock())
                self._write_metadata(committed)
                completed = self._publish(committed)
                return completed.offset, True

            self._write_metadata(replace(upload, offset=end, updated_at=self.clock()))
            return end, False

    def abort(self, host_id: str, upload_id: str) -> tuple[str, str, bool]:
        with self._lock:
            upload = self._owned_upload(host_id, upload_id)
            self._delete_upload(upload_id)
            return upload.session_id, upload.recording_id, upload.complete

    def _artifact_file_path(self, recording_id: str, segment: int) -> Path:
        return self._artifact_root / recording_id / f"{segment:04d}.mkv"

    def _artifact_record_path(self, recording_id: str, segment: int) -> Path:
        return self._artifact_root / recording_id / f"{segment:04d}.json"

    def _read_published_record(self, recording_id: str, segment: int) -> dict[str, Any] | None:
        artifact_path = self._artifact_file_path(recording_id, segment)
        record_path = self._artifact_record_path(recording_id, segment)
        if not (artifact_path.is_file() and record_path.is_file()):
            return None
        loaded = json.loads(record_path.read_bytes())
        if not isinstance(loaded, dict):
            raise ValueError("published recording record must be a JSON object")
        return loaded

    def _publish(self, upload: _Upload) -> _Upload:
        self._sync_pending_directories()
        if upload.complete:
            return upload
        part_path = self._root / f"{upload.upload_id}.part"
        recording_dir = self._artifact_root / upload.recording_id
        artifact_path = self._artifact_file_path(upload.recording_id, upload.segment)
        record_path = self._artifact_record_path(upload.recording_id, upload.segment)

        dir_created = not recording_dir.exists()
        if dir_created:
            self._mark_directory_dirty(self._artifact_root)
        recording_dir.mkdir(mode=0o700, exist_ok=True)
        if dir_created:
            os.chmod(recording_dir, 0o700)
            self._sync_directory(self._artifact_root)

        if not artifact_path.exists():
            if not part_path.is_file() or part_path.stat().st_size != upload.declared_length:
                raise OSError("staged recording is missing or incomplete before publish")
            os.chmod(part_path, 0o400)
            part_fd = os.open(part_path, os.O_RDONLY)
            try:
                os.fsync(part_fd)
            finally:
                os.close(part_fd)
            self._mark_directory_dirty(recording_dir)
            self._mark_directory_dirty(self._root)
            os.replace(part_path, artifact_path)
            self._sync_directory(recording_dir)
            self._sync_directory(self._root)
        else:
            if (
                not artifact_path.is_file()
                or artifact_path.stat().st_size != upload.declared_length
            ):
                raise OSError("published recording artifact is missing or incomplete")
            if part_path.exists():
                self._mark_directory_dirty(self._root)
                part_path.unlink()
                self._sync_directory(self._root)
            self._sync_directory(recording_dir)

        if not record_path.exists():
            record = {
                "host_id": upload.host_id,
                "session_id": upload.session_id,
                "recording_id": upload.recording_id,
                "segment": upload.segment,
                "last": upload.last,
                "length": upload.declared_length,
                "sha256": upload.sha256,
                "published_at": upload.updated_at,
            }
            self._mark_directory_dirty(recording_dir)
            _atomic_write(record_path, json.dumps(record).encode())
            self._pending_directory_syncs.pop(recording_dir, None)

        completed = replace(upload, complete=True)
        self._write_metadata(completed)
        return completed

    def _sweep_abandoned(
        self, now: float
    ) -> tuple[list[_Upload], list[str], list[tuple[str, str]]]:
        retained_uploads: list[_Upload] = []
        deleted_ids: list[str] = []
        abandoned_unfinished: list[tuple[str, str]] = []
        for upload in self._uploads():
            if not upload.complete and upload.offset == upload.declared_length:
                upload = self._publish(upload)
            if now - upload.updated_at >= self._abandoned_after_seconds:
                self._delete_upload(upload.upload_id)
                deleted_ids.append(upload.upload_id)
                if not upload.complete:
                    abandoned_unfinished.append((upload.session_id, upload.recording_id))
            else:
                retained_uploads.append(upload)
        return retained_uploads, deleted_ids, abandoned_unfinished

    def _delete_upload(self, upload_id: str) -> None:
        self._mark_directory_dirty(self._root)
        (self._root / f"{upload_id}.json").unlink()
        self._sync_pending_directories()
        self._mark_directory_dirty(self._root)
        (self._root / f"{upload_id}.part").unlink(missing_ok=True)
        self._sync_directory(self._root)

    def _owned_upload(self, host_id: str, upload_id: str) -> _Upload:
        if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
            raise UploadNotFound
        try:
            upload = self._read_metadata(self._root / f"{upload_id}.json")
        except FileNotFoundError:
            raise UploadNotFound from None
        if upload.host_id != host_id:
            raise UploadNotFound
        self._sync_pending_directories()
        if not upload.complete and upload.offset == upload.declared_length:
            upload = self._publish(upload)
        return upload

    def _uploads(self) -> Iterator[_Upload]:
        for path in self._root.glob("*.json"):
            yield self._read_metadata(path)

    @staticmethod
    def _read_metadata(path: Path) -> _Upload:
        upload = _Upload(**json.loads(path.read_bytes()))
        if not _UPLOAD_ID.fullmatch(path.stem) or upload.upload_id != path.stem:
            raise ValueError("recording upload metadata does not match its filename")
        if not (
            isinstance(upload.session_id, str)
            and _UUID.fullmatch(upload.session_id)
            and isinstance(upload.recording_id, str)
            and _UUID.fullmatch(upload.recording_id)
            and isinstance(upload.sha256, str)
            and _SHA256.fullmatch(upload.sha256)
            and type(upload.segment) is int
            and _MIN_SEGMENT <= upload.segment <= _MAX_SEGMENT
            and type(upload.last) is bool
            and type(upload.complete) is bool
        ):
            raise ValueError("recording upload metadata has invalid fields")
        if not 0 <= upload.offset <= upload.declared_length:
            raise ValueError("recording upload metadata has an invalid offset")
        if upload.complete and upload.offset != upload.declared_length:
            raise ValueError("completed recording upload has an incomplete offset")
        return upload

    def _write_metadata(self, upload: _Upload) -> None:
        self._mark_directory_dirty(self._root)
        _atomic_write(self._root / f"{upload.upload_id}.json", json.dumps(asdict(upload)).encode())
        self._pending_directory_syncs.pop(self._root, None)

    def _mark_directory_dirty(self, path: Path) -> None:
        self._pending_directory_syncs[path] = None

    def _sync_directory(self, path: Path) -> None:
        self._pending_directory_syncs[path] = None
        _fsync_directory(path)
        self._pending_directory_syncs.pop(path, None)

    def _sync_pending_directories(self) -> None:
        """Resolve any interrupted directory syncs before acknowledging a retry."""
        for directory in list(self._pending_directory_syncs):
            _fsync_directory(directory)
            self._pending_directory_syncs.pop(directory, None)

    def _recover(self) -> None:
        for path in self._root.glob(".*.json.*"):
            parts = path.name.split(".")
            if len(parts) >= 4 and _UPLOAD_ID.fullmatch(parts[1]):
                path.unlink()

        for recording_dir in self._artifact_root.iterdir():
            if not recording_dir.is_dir():
                continue
            cleaned = False
            for path in recording_dir.glob(".*.json.*"):
                parts = path.name.split(".")
                if len(parts) >= 4 and _SEGMENT_STEM.fullmatch(parts[1]):
                    path.unlink()
                    cleaned = True
            if cleaned:
                _fsync_directory(recording_dir)

        for upload in list(self._uploads()):
            part_path = self._root / f"{upload.upload_id}.part"
            if upload.complete:
                artifact_path = self._artifact_file_path(upload.recording_id, upload.segment)
                record_path = self._artifact_record_path(upload.recording_id, upload.segment)
                if not (artifact_path.is_file() and record_path.is_file()):
                    raise OSError("completed recording upload is missing its published artifact")
                if part_path.exists():
                    part_path.unlink()
                continue

            if upload.offset == upload.declared_length:
                if part_path.exists():
                    size = part_path.stat().st_size
                    if size < upload.declared_length:
                        raise OSError("staged recording is shorter than its durable offset")
                    if size > upload.declared_length:
                        with part_path.open("r+b") as part:
                            part.truncate(upload.declared_length)
                            os.fsync(part.fileno())
                    if _file_sha256(part_path) != upload.sha256:
                        raise OSError("staged recording checksum does not match durable metadata")
                self._publish(upload)
                continue

            size = part_path.stat().st_size
            if size < upload.offset:
                raise OSError("staged recording is shorter than its durable offset")
            if size > upload.offset:
                with part_path.open("r+b") as part:
                    part.truncate(upload.offset)
                    os.fsync(part.fileno())

        for part_path in self._root.glob("*.part"):
            if not part_path.with_suffix(".json").exists():
                part_path.unlink()
        _fsync_directory(self._artifact_root)
        _fsync_directory(self._root)
