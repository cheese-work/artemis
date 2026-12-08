import errno
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from apps.admin_console.services import config_store, recording_uploads, run_storage
from apps.admin_console.services.recording_uploads import (
    ChecksumMismatch,
    ChunkTooLarge,
    DeclaredLengthExceeded,
    FileChecksumMismatch,
    InsufficientStorage,
    InvalidUpload,
    OffsetConflict,
    RecordingUploadStore,
    TooManyUploads,
    UploadConflict,
    UploadNotFound,
)

HOST = "host-a"
SESSION = "a5395d15-9fbe-4b3f-bc7a-d15202c02885"
RECORDING = "db39039d-a1d1-435a-a3da-06f89402fdbf"
DIGEST = sha256(b"recording").hexdigest()
CHUNK_LIMIT = 8 * 1024 * 1024


@pytest.fixture(autouse=True)
def synced_run_model() -> None:
    """Do not provision a provider catalog for storage-only tests."""


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "recording-uploads", tmp_path / "recording-artifacts"


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}


def _append(
    store: RecordingUploadStore, upload_id: str, offset: int, chunk: bytes
) -> tuple[int, bool]:
    return store.append(HOST, upload_id, offset, chunk, sha256(chunk).hexdigest())


def test_create_is_idempotent_per_host_and_recording_segment(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    upload_id, offset, complete = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    parsed_id = UUID(hex=upload_id)
    assert parsed_id.hex == upload_id and parsed_id.version == 4
    assert (offset, complete) == (0, False)
    assert store.create(HOST, SESSION, RECORDING, 9, DIGEST) == (upload_id, 0, False)
    assert set(_snapshot(staging)) == {f"{upload_id}.part", f"{upload_id}.json"}
    assert _append(store, upload_id, 0, b"rec") == (3, False)

    new_session = "73c3e890-2a7e-498a-acc4-801949f2416e"
    assert store.create(HOST, new_session, RECORDING, 9, DIGEST) == (upload_id, 3, False)
    before = _snapshot(staging)
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, 10, DIGEST)
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, 9, "0" * 64)
    assert _snapshot(staging) == before
    assert store.create("host-b", SESSION, RECORDING, 9, DIGEST)[0] != upload_id


def test_two_segments_of_one_recording_upload_as_two_uploads(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts, clock=lambda: 200.0)
    seg1_bytes = b"segment-one"
    seg2_bytes = b"segment-two-final"
    seg1_sha = sha256(seg1_bytes).hexdigest()
    seg2_sha = sha256(seg2_bytes).hexdigest()

    first_id, first_offset, first_complete = store.create(
        HOST, SESSION, RECORDING, len(seg1_bytes), seg1_sha, segment=1, last=False
    )
    second_id, second_offset, second_complete = store.create(
        HOST, SESSION, RECORDING, len(seg2_bytes), seg2_sha, segment=2, last=True
    )
    assert first_id != second_id
    assert (first_offset, first_complete) == (0, False)
    assert (second_offset, second_complete) == (0, False)
    assert store.create(
        HOST, SESSION, RECORDING, len(seg1_bytes), seg1_sha, segment=1, last=False
    ) == (first_id, 0, False)
    assert store.create(
        HOST, SESSION, RECORDING, len(seg2_bytes), seg2_sha, segment=2, last=True
    ) == (second_id, 0, False)

    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, len(seg1_bytes), "f" * 64, segment=1)
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, len(seg2_bytes), "f" * 64, segment=2)

    assert _append(store, first_id, 0, seg1_bytes) == (len(seg1_bytes), True)
    assert _append(store, second_id, 0, seg2_bytes) == (len(seg2_bytes), True)
    assert (artifacts / RECORDING / "0001.mkv").read_bytes() == seg1_bytes
    assert (artifacts / RECORDING / "0002.mkv").read_bytes() == seg2_bytes
    assert json.loads((artifacts / RECORDING / "0001.json").read_text())["last"] is False
    assert json.loads((artifacts / RECORDING / "0002.json").read_text())["last"] is True


@pytest.mark.parametrize(
    ("session_id", "recording_id", "length", "digest", "segment", "last"),
    [
        ("not-a-uuid", RECORDING, 9, DIGEST, 1, False),
        (SESSION, "../recording", 9, DIGEST, 1, False),
        (SESSION.upper(), RECORDING, 9, DIGEST, 1, False),
        (SESSION, UUID(RECORDING).hex, 9, DIGEST, 1, False),
        (SESSION, RECORDING, 9, "bad", 1, False),
        (SESSION, RECORDING, 9, DIGEST.upper(), 1, False),
        (SESSION, RECORDING, 0, DIGEST, 1, False),
        (SESSION, RECORDING, 10, DIGEST, 1, False),
        (SESSION, RECORDING, True, DIGEST, 1, False),
        (SESSION, RECORDING, 9, DIGEST, 0, False),
        (SESSION, RECORDING, 9, DIGEST, -1, False),
        (SESSION, RECORDING, 9, DIGEST, 1000, False),
        (SESSION, RECORDING, 9, DIGEST, True, False),
        (SESSION, RECORDING, 9, DIGEST, "1", False),
        (SESSION, RECORDING, 9, DIGEST, None, False),
        (SESSION, RECORDING, 9, DIGEST, 1, 1),
        (SESSION, RECORDING, 9, DIGEST, 1, "true"),
        (SESSION, RECORDING, 9, DIGEST, 1, None),
    ],
)
def test_invalid_create_writes_no_files(
    tmp_path: Path,
    session_id: Any,
    recording_id: Any,
    length: Any,
    digest: Any,
    segment: Any,
    last: Any,
) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts, max_declared_bytes=9)
    with pytest.raises(InvalidUpload):
        store.create(HOST, session_id, recording_id, length, digest, segment=segment, last=last)
    assert not list(staging.iterdir())
    assert not list(artifacts.iterdir())


def test_store_requires_staging_and_artifact_roots_on_one_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, artifacts = _roots(tmp_path)
    real_stat = os.stat

    def fake_stat(path: os.PathLike[str] | str | int, *args: Any, **kwargs: Any) -> Any:
        result = real_stat(path, *args, **kwargs)
        if not isinstance(path, int) and Path(path) == artifacts:
            return SimpleNamespace(
                **{
                    name: (result.st_dev + 1 if name == "st_dev" else getattr(result, name))
                    for name in dir(result)
                    if name.startswith("st_")
                }
            )
        return result

    monkeypatch.setattr(os, "stat", fake_stat)
    with pytest.raises(OSError) as error:
        RecordingUploadStore(staging, artifacts)
    assert error.value.errno == errno.EXDEV


def test_append_advances_offset_streams_sha256_and_publishes_immutable_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, artifacts = _roots(tmp_path)
    times = iter((100.0, 101.0, 102.0))
    store = RecordingUploadStore(
        staging, artifacts, max_declared_bytes=9, clock=lambda: next(times)
    )
    monkeypatch.setattr(recording_uploads, "_HASH_CHUNK_BYTES", 4)
    upload_id, _, complete = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=7, last=True)
    assert complete is False

    assert _append(store, upload_id, 0, b"rec") == (3, False)
    assert store.offset(HOST, upload_id) == (3, False)
    assert (staging / f"{upload_id}.part").read_bytes() == b"rec"
    assert json.loads((staging / f"{upload_id}.json").read_text()) == {
        "upload_id": upload_id,
        "host_id": HOST,
        "session_id": SESSION,
        "recording_id": RECORDING,
        "declared_length": 9,
        "sha256": DIGEST,
        "offset": 3,
        "created_at": 100.0,
        "updated_at": 101.0,
        "segment": 7,
        "last": True,
        "complete": False,
    }

    assert _append(store, upload_id, 3, b"ording") == (9, True)
    assert store.offset(HOST, upload_id) == (9, True)
    assert not (staging / f"{upload_id}.part").exists()
    assert json.loads((staging / f"{upload_id}.json").read_text()) == {
        "upload_id": upload_id,
        "host_id": HOST,
        "session_id": SESSION,
        "recording_id": RECORDING,
        "declared_length": 9,
        "sha256": DIGEST,
        "offset": 9,
        "created_at": 100.0,
        "updated_at": 102.0,
        "segment": 7,
        "last": True,
        "complete": True,
    }

    assert (artifacts.stat().st_mode & 0o777) == 0o700
    recording_dir = artifacts / RECORDING
    assert (recording_dir.stat().st_mode & 0o777) == 0o700
    artifact_file = recording_dir / "0007.mkv"
    record_file = recording_dir / "0007.json"
    assert artifact_file.read_bytes() == b"recording"
    assert (artifact_file.stat().st_mode & 0o777) == 0o400
    assert json.loads(record_file.read_text()) == {
        "host_id": HOST,
        "session_id": SESSION,
        "recording_id": RECORDING,
        "segment": 7,
        "last": True,
        "length": 9,
        "sha256": DIGEST,
        "published_at": 102.0,
    }


def test_whole_file_checksum_mismatch_deletes_staging_and_publishes_nothing(
    tmp_path: Path,
) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    wrong_file_digest = sha256(b"different").hexdigest()
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, wrong_file_digest, segment=2)

    assert _append(store, upload_id, 0, b"rec") == (3, False)
    with pytest.raises(FileChecksumMismatch):
        _append(store, upload_id, 3, b"ording")

    assert not list(staging.iterdir())
    assert not list(artifacts.iterdir())
    with pytest.raises(UploadNotFound):
        store.offset(HOST, upload_id)
    new_id, offset, complete = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=2)
    assert new_id != upload_id
    assert (offset, complete) == (0, False)


def test_lost_ack_repeated_final_append_and_create_before_and_after_sweep(
    tmp_path: Path,
) -> None:
    staging, artifacts = _roots(tmp_path)
    now = 100.0
    store = RecordingUploadStore(staging, artifacts, clock=lambda: now)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=3, last=True)
    assert _append(store, upload_id, 0, b"rec") == (3, False)
    assert _append(store, upload_id, 3, b"ording") == (9, True)

    artifact_file = artifacts / RECORDING / "0003.mkv"
    record_file = artifacts / RECORDING / "0003.json"
    os.utime(artifact_file, (50.0, 50.0))
    os.utime(record_file, (50.0, 50.0))
    before_artifact = artifact_file.stat()
    before_record = record_file.stat()

    now += 10.0
    assert _append(store, upload_id, 3, b"ording") == (9, True)
    after_artifact = artifact_file.stat()
    after_record = record_file.stat()
    assert (after_artifact.st_ino, after_artifact.st_mtime_ns) == (
        before_artifact.st_ino,
        before_artifact.st_mtime_ns,
    )
    assert (after_record.st_ino, after_record.st_mtime_ns) == (
        before_record.st_ino,
        before_record.st_mtime_ns,
    )

    with pytest.raises(OffsetConflict) as conflict:
        _append(store, upload_id, 3, b"XXXXXX")
    assert conflict.value.durable_offset == 9

    assert store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=3, last=True) == (
        upload_id,
        9,
        True,
    )
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, 9, "0" * 64, segment=3)

    now += 24 * 3600
    assert store.sweep_abandoned() == [upload_id]
    assert not list(staging.iterdir())
    assert artifact_file.read_bytes() == b"recording"

    post_sweep_id, post_offset, post_complete = store.create(
        HOST, SESSION, RECORDING, 9, DIGEST, segment=3, last=True
    )
    assert UUID(hex=post_sweep_id).version == 4
    assert (post_offset, post_complete) == (9, True)
    assert not list(staging.iterdir())
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, 9, "0" * 64, segment=3)
    with pytest.raises(UploadConflict):
        store.create(HOST, SESSION, RECORDING, 10, DIGEST, segment=3)
    with pytest.raises(UploadConflict):
        store.create("host-b", SESSION, RECORDING, 9, DIGEST, segment=3)


def test_crash_around_each_durable_write_of_publish_recovers_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SimulatedCrash(BaseException):
        pass

    def run_with_fault(case_dir: Path, fail_on_step: int | None) -> tuple[int, Path, Path, str]:
        case_dir.mkdir()
        staging, artifacts = _roots(case_dir)
        store = RecordingUploadStore(staging, artifacts, clock=lambda: 500.0)
        upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=4, last=True)
        assert _append(store, upload_id, 0, b"rec") == (3, False)

        step = 0
        real_fsync = os.fsync
        real_replace = os.replace
        real_chmod = os.chmod

        def tick() -> None:
            nonlocal step
            step += 1
            if fail_on_step is not None and step == fail_on_step:
                raise SimulatedCrash(f"crash at durable step {step}")

        def counted_fsync(fd: int) -> None:
            tick()
            real_fsync(fd)

        def counted_replace(src: Any, dst: Any) -> None:
            tick()
            real_replace(src, dst)

        def counted_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
            tick()
            real_chmod(path, mode, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", counted_fsync)
            patch.setattr(os, "replace", counted_replace)
            patch.setattr(os, "chmod", counted_chmod)
            if fail_on_step is None:
                assert _append(store, upload_id, 3, b"ording") == (9, True)
            else:
                with pytest.raises(SimulatedCrash):
                    _append(store, upload_id, 3, b"ording")
        return step, staging, artifacts, upload_id

    total_steps, _, _, _ = run_with_fault(tmp_path / "baseline", None)
    assert total_steps >= 8

    saw_resumable = False
    saw_completed = False
    for fail_step in range(1, total_steps + 1):
        _, staging, artifacts, upload_id = run_with_fault(tmp_path / f"step-{fail_step}", fail_step)
        artifact_file = artifacts / RECORDING / "0004.mkv"
        record_file = artifacts / RECORDING / "0004.json"
        if artifact_file.exists():
            assert artifact_file.read_bytes() == b"recording"
            assert (artifact_file.stat().st_mode & 0o777) == 0o400

        restarted = RecordingUploadStore(staging, artifacts, clock=lambda: 501.0)
        offset, complete = restarted.offset(HOST, upload_id)
        if not complete:
            saw_resumable = True
            assert offset == 3
            assert (staging / f"{upload_id}.part").read_bytes() == b"rec"
            assert not artifact_file.exists()
            assert not record_file.exists()
            assert _append(restarted, upload_id, 3, b"ording") == (9, True)
        else:
            saw_completed = True
            assert offset == 9
            assert not (staging / f"{upload_id}.part").exists()
        assert artifact_file.read_bytes() == b"recording"
        assert (artifact_file.stat().st_mode & 0o777) == 0o400
        assert json.loads(record_file.read_text())["sha256"] == DIGEST
        assert not list((artifacts / RECORDING).glob(".*"))

    assert saw_resumable and saw_completed


def test_bad_chunk_checksum_leaves_upload_unchanged(tmp_path: Path) -> None:
    store = RecordingUploadStore(tmp_path)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    before = _snapshot(tmp_path)

    with pytest.raises(ChecksumMismatch):
        store.append(HOST, upload_id, 0, b"rec", DIGEST)

    assert store.offset(HOST, upload_id) == (0, False)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("offset", [-1, 2, 4])
def test_wrong_offset_reports_durable_offset(tmp_path: Path, offset: int) -> None:
    store = RecordingUploadStore(tmp_path)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"rec") == (3, False)
    before = _snapshot(tmp_path)

    with pytest.raises(OffsetConflict) as conflict:
        _append(store, upload_id, offset, b"or")

    assert conflict.value.durable_offset == 3
    assert _snapshot(tmp_path) == before


def test_duplicate_range_must_match_stored_bytes(tmp_path: Path) -> None:
    times = iter((100.0, 101.0))
    store = RecordingUploadStore(tmp_path, clock=lambda: next(times))
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"record") == (6, False)
    before = _snapshot(tmp_path)

    assert _append(store, upload_id, 1, b"ec") == (6, False)
    with pytest.raises(OffsetConflict) as conflict:
        _append(store, upload_id, 1, b"xx")

    assert conflict.value.durable_offset == 6
    assert _snapshot(tmp_path) == before


def test_chunk_and_declared_length_limits(tmp_path: Path) -> None:
    store = RecordingUploadStore(tmp_path)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, CHUNK_LIMIT + 1, DIGEST)
    chunk = b"x" * CHUNK_LIMIT
    before = _snapshot(tmp_path)

    with pytest.raises(ChunkTooLarge):
        _append(store, upload_id, 0, chunk + b"x")
    assert _snapshot(tmp_path) == before
    assert _append(store, upload_id, 0, chunk) == (CHUNK_LIMIT, False)
    with pytest.raises(DeclaredLengthExceeded):
        _append(store, upload_id, CHUNK_LIMIT, b"xx")
    assert store.offset(HOST, upload_id) == (CHUNK_LIMIT, False)
    assert (tmp_path / f"{upload_id}.part").stat().st_size == CHUNK_LIMIT


def test_foreign_or_unknown_upload_is_not_found(tmp_path: Path) -> None:
    store = RecordingUploadStore(tmp_path)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    before = _snapshot(tmp_path)
    for host, identifier in [("host-b", upload_id), (HOST, "0" * 32), (HOST, "../invalid")]:
        with pytest.raises(UploadNotFound):
            store.offset(host, identifier)
        with pytest.raises(UploadNotFound):
            store.append(host, identifier, 0, b"not checked", "bad checksum")
        with pytest.raises(UploadNotFound):
            store.abort(host, identifier)
    assert _snapshot(tmp_path) == before


def test_restart_truncates_uncommitted_bytes_and_removes_orphans(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"rec") == (3, False)
    (staging / f"{upload_id}.part").write_bytes(b"recording")
    (staging / f"{'0' * 32}.part").write_bytes(b"orphan")
    (staging / f".{upload_id}.json.uncommitted").write_bytes(b"uncommitted metadata")
    (artifacts / RECORDING).mkdir(mode=0o700)
    (artifacts / RECORDING / ".0001.json.uncommitted").write_bytes(b"uncommitted record")

    restarted = RecordingUploadStore(staging, artifacts)

    assert not (artifacts / RECORDING / ".0001.json.uncommitted").exists()
    assert restarted.offset(HOST, upload_id) == (3, False)
    assert restarted.create(HOST, SESSION, RECORDING, 9, DIGEST) == (upload_id, 3, False)
    assert set(_snapshot(staging)) == {f"{upload_id}.part", f"{upload_id}.json"}
    assert (staging / f"{upload_id}.part").read_bytes() == b"rec"
    assert _append(restarted, upload_id, 3, b"ording") == (9, True)


def test_abort_removes_both_files_and_allows_a_new_upload(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"rec") == (3, False)

    store.abort(HOST, upload_id)

    assert not list(staging.iterdir())
    restarted = RecordingUploadStore(staging, artifacts)
    with pytest.raises(UploadNotFound):
        restarted.offset(HOST, upload_id)
    new_id, offset, complete = restarted.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert new_id != upload_id and (offset, complete) == (0, False)


def test_append_io_failure_before_metadata_commit_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"rec") == (3, False)

    def interrupted_write(path: Path, contents: bytes) -> None:
        assert (staging / f"{upload_id}.part").read_bytes() == b"recording"
        raise OSError("interrupted metadata write")

    with monkeypatch.context() as patch:
        patch.setattr(recording_uploads, "_atomic_write", interrupted_write)
        with pytest.raises(OSError, match="interrupted metadata write"):
            _append(store, upload_id, 3, b"ording")
    assert not list(artifacts.iterdir())
    assert store.offset(HOST, upload_id) == (3, False)
    assert _append(store, upload_id, 3, b"ord") == (6, False)
    assert (staging / f"{upload_id}.part").read_bytes() == b"record"


def test_retry_syncs_directory_after_metadata_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    original_sync = recording_uploads._fsync_directory
    synced: list[Path] = []

    def directory_sync_error(path: Path) -> None:
        assert json.loads((staging / f"{upload_id}.json").read_bytes())["offset"] == 3
        raise OSError("interrupted directory sync")

    def track_sync(path: Path) -> None:
        original_sync(path)
        synced.append(path)

    with monkeypatch.context() as patch:
        patch.setattr(config_store, "_fsync_directory", directory_sync_error)
        with pytest.raises(OSError, match="interrupted directory sync"):
            _append(store, upload_id, 0, b"rec")

    monkeypatch.setattr(recording_uploads, "_fsync_directory", track_sync)
    assert _append(store, upload_id, 0, b"rec") == (3, False)
    assert synced == [staging]


@pytest.mark.parametrize("retry_op", ["offset", "append", "create"])
def test_same_process_retry_syncs_every_publish_directory_before_complete_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_op: str
) -> None:
    baseline_staging, baseline_artifacts = _roots(tmp_path / "baseline")
    (tmp_path / "baseline").mkdir()
    baseline_store = RecordingUploadStore(baseline_staging, baseline_artifacts)
    baseline_id, _, _ = baseline_store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=6)
    original_ru_sync = recording_uploads._fsync_directory
    original_cs_sync = config_store._fsync_directory
    observed_dirs: list[Path] = []

    def record_ru(path: Path) -> None:
        observed_dirs.append(path)
        original_ru_sync(path)

    def record_cs(path: Path) -> None:
        observed_dirs.append(path)
        original_cs_sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(recording_uploads, "_fsync_directory", record_ru)
        patch.setattr(config_store, "_fsync_directory", record_cs)
        assert _append(baseline_store, baseline_id, 0, b"recording") == (9, True)

    assert baseline_artifacts in observed_dirs
    total_dir_syncs = len(observed_dirs)

    for fail_index in range(1, total_dir_syncs + 1):
        case_dir = tmp_path / f"case-{retry_op}-{fail_index}"
        case_dir.mkdir()
        staging, artifacts = _roots(case_dir)
        store = RecordingUploadStore(staging, artifacts)
        upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=6)

        call_number = 0
        failed_target: Path | None = None
        keep_failing = True
        retry_synced: list[Path] = []

        def fault_sync(path: Path, *, delegate: Any) -> None:
            nonlocal call_number, failed_target
            call_number += 1
            if failed_target is None and call_number == fail_index:
                failed_target = path
                raise OSError(f"injected directory sync failure on {path.name}")
            if keep_failing and failed_target is not None and path == failed_target:
                raise OSError(f"persistent directory sync failure on {path.name}")
            retry_synced.append(path)
            delegate(path)

        with monkeypatch.context() as patch:
            patch.setattr(
                recording_uploads,
                "_fsync_directory",
                lambda p: fault_sync(p, delegate=original_ru_sync),
            )
            patch.setattr(
                config_store,
                "_fsync_directory",
                lambda p: fault_sync(p, delegate=original_cs_sync),
            )
            with pytest.raises(OSError, match="injected directory sync failure"):
                _append(store, upload_id, 0, b"recording")
            assert failed_target is not None

            # While the failed directory still cannot fsync, retry must not report complete.
            with pytest.raises(OSError):
                if retry_op == "offset":
                    store.offset(HOST, upload_id)
                elif retry_op == "append":
                    _append(store, upload_id, 0, b"recording")
                else:
                    store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=6)

            # Once fsync recovers in the same process, retry must sync the failed directory before ACK.
            keep_failing = False
            retry_synced.clear()
            if retry_op == "offset":
                assert store.offset(HOST, upload_id) == (9, True)
            elif retry_op == "append":
                assert _append(store, upload_id, 0, b"recording") == (9, True)
            else:
                assert store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=6) == (
                    upload_id,
                    9,
                    True,
                )
            assert failed_target in retry_synced


def test_create_rounds_up_required_space_and_reads_default_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, artifacts = _roots(tmp_path)
    store = RecordingUploadStore(staging, artifacts)
    disk = SimpleNamespace(free=121)

    def disk_usage(path: Path) -> SimpleNamespace:
        assert path == staging
        return disk

    monkeypatch.setattr(run_storage, "disk_usage", disk_usage)
    with pytest.raises(InsufficientStorage):
        store.create(HOST, SESSION, RECORDING, 101, DIGEST)
    assert not list(staging.iterdir())

    disk.free = 122
    assert store.create(HOST, SESSION, RECORDING, 101, DIGEST)[1:] == (0, False)


def test_create_reserves_only_remaining_bytes_across_hosts(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    disk = SimpleNamespace(free=120)
    store = RecordingUploadStore(staging, artifacts, disk_usage=lambda _path: disk)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 100, DIGEST)
    assert _append(store, upload_id, 0, b"x" * 40) == (40, False)
    before = _snapshot(staging)

    disk.free = 191
    with pytest.raises(InsufficientStorage):
        store.create("host-b", SESSION, RECORDING, 100, DIGEST)
    assert _snapshot(staging) == before

    disk.free = 192
    assert store.create("host-b", SESSION, RECORDING, 100, DIGEST)[1:] == (0, False)


def test_create_limits_new_uploads_per_host_but_allows_retry(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    disk = SimpleNamespace(free=1000)
    store = RecordingUploadStore(staging, artifacts, disk_usage=lambda _path: disk)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    assert _append(store, upload_id, 0, b"rec") == (3, False)
    store.create(HOST, SESSION, str(UUID(int=2)), 9, DIGEST)
    before = _snapshot(staging)

    disk.free = 0
    with pytest.raises(TooManyUploads):
        store.create(HOST, SESSION, str(UUID(int=3)), 9, DIGEST)
    assert store.create(HOST, SESSION, RECORDING, 9, DIGEST) == (upload_id, 3, False)
    assert _snapshot(staging) == before

    disk.free = 1000
    assert store.create("host-b", SESSION, RECORDING, 9, DIGEST)[0] != upload_id


def test_completed_upload_frees_per_host_slot_and_reserved_space(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    payload = b"x" * 100
    digest = sha256(payload).hexdigest()
    disk = SimpleNamespace(free=240)
    store = RecordingUploadStore(staging, artifacts, disk_usage=lambda _path: disk)

    first_id, _, _ = store.create(HOST, SESSION, RECORDING, 100, digest, segment=1)
    store.create(HOST, SESSION, RECORDING, 100, digest, segment=2)
    with pytest.raises(TooManyUploads):
        store.create(HOST, SESSION, RECORDING, 100, digest, segment=3)
    with pytest.raises(InsufficientStorage):
        store.create("host-b", SESSION, str(UUID(int=9)), 100, digest, segment=1)

    assert _append(store, first_id, 0, payload) == (100, True)
    assert (staging / f"{first_id}.json").is_file()

    disk.free = 239
    with pytest.raises(InsufficientStorage):
        store.create(HOST, SESSION, RECORDING, 100, digest, segment=3)
    disk.free = 240
    third_id, offset, complete = store.create(HOST, SESSION, RECORDING, 100, digest, segment=3)
    assert third_id != first_id
    assert (offset, complete) == (0, False)


def test_sweep_abandoned_uses_last_update_and_removes_both_files(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    now = 100.0
    store = RecordingUploadStore(staging, artifacts, clock=lambda: now)
    stale_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST)
    active_id, _, _ = store.create(HOST, SESSION, str(UUID(int=2)), 9, DIGEST)
    now += 3600
    assert _append(store, active_id, 0, b"rec") == (3, False)

    now += 23 * 3600 - 1
    assert store.sweep_abandoned() == []
    now += 1
    assert store.sweep_abandoned() == [stale_id]
    assert set(_snapshot(staging)) == {f"{active_id}.json", f"{active_id}.part"}
    assert store.offset(HOST, active_id) == (3, False)
    with pytest.raises(UploadNotFound):
        store.offset(HOST, stale_id)
    with pytest.raises(UploadNotFound):
        _append(store, stale_id, 0, b"rec")
    with pytest.raises(UploadNotFound):
        store.abort(HOST, stale_id)


def test_sweep_removes_completed_staging_record_after_24h_and_keeps_artifact(
    tmp_path: Path,
) -> None:
    staging, artifacts = _roots(tmp_path)
    now = 100.0
    store = RecordingUploadStore(staging, artifacts, clock=lambda: now)
    upload_id, _, _ = store.create(HOST, SESSION, RECORDING, 9, DIGEST, segment=5, last=True)
    now += 50.0
    assert _append(store, upload_id, 0, b"recording") == (9, True)

    artifact_file = artifacts / RECORDING / "0005.mkv"
    record_file = artifacts / RECORDING / "0005.json"
    assert set(_snapshot(staging)) == {f"{upload_id}.json"}
    assert artifact_file.read_bytes() == b"recording"

    now += 24 * 3600 - 1
    assert store.sweep_abandoned() == []
    assert (staging / f"{upload_id}.json").is_file()

    now += 1
    assert store.sweep_abandoned() == [upload_id]
    assert not list(staging.iterdir())
    with pytest.raises(UploadNotFound):
        store.offset(HOST, upload_id)
    assert artifact_file.read_bytes() == b"recording"
    assert (artifact_file.stat().st_mode & 0o777) == 0o400
    assert json.loads(record_file.read_text())["segment"] == 5


def test_create_sweeps_before_checking_slots_and_space(tmp_path: Path) -> None:
    staging, artifacts = _roots(tmp_path)
    now = 100.0
    disk = SimpleNamespace(free=240)
    store = RecordingUploadStore(
        staging,
        artifacts,
        clock=lambda: now,
        disk_usage=lambda _path: disk,
        abandoned_after_seconds=60,
    )
    stale_id, _, _ = store.create(HOST, SESSION, RECORDING, 100, DIGEST)
    now += 30
    active_id, _, _ = store.create(HOST, SESSION, str(UUID(int=2)), 100, DIGEST)
    now += 30

    new_id, offset, complete = store.create(HOST, SESSION, str(UUID(int=3)), 100, DIGEST)

    assert (offset, complete) == (0, False)
    assert new_id not in {stale_id, active_id}
    assert set(_snapshot(staging)) == {
        f"{upload_id}.{suffix}" for upload_id in (active_id, new_id) for suffix in ("json", "part")
    }
