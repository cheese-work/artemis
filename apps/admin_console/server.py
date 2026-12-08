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

"""Artemis Admin & Trace Console Server

Modular entrypoint for full trace inspection, step replay, and task execution management.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager
import importlib
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import sys
from types import FrameType

# Bootstrap sys.path to allow running from any CWD
_current_p = Path(__file__).resolve().parent
while _current_p != _current_p.parent:
    if (_current_p / "pyproject.toml").exists() or (_current_p / "artemis").is_dir():
        _workspace_root = _current_p
        break
    _current_p = _current_p.parent
else:
    _workspace_root = Path(__file__).resolve().parent.parent.parent

_apps_dir = _workspace_root / "apps"
_admin_console_dir = _apps_dir / "admin_console"
_cloud_service_dir = _apps_dir / "cloud_service"

for _p in (str(_workspace_root), str(_apps_dir), str(_admin_console_dir), str(_cloud_service_dir)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Select the profile before any import below can run an import-time side effect.
from apps.admin_console.core.preview_profile import (
    prepare_preview_environment,
    preview_demo_selected,
    preview_identity_switch_selected,
    preview_profile_selected,
)
from apps.admin_console.core.preview_routes import PreviewRouteGuard, require_classified

PREVIEW_PROFILE = preview_profile_selected()
preview_identity_switch_selected(PREVIEW_PROFILE)
preview_demo_selected(PREVIEW_PROFILE)
PREVIEW_ROOT = prepare_preview_environment() if PREVIEW_PROFILE else None

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import uvicorn
from copy import deepcopy
from artemis.utils.redaction import Redactor, configure_logging
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

configure_logging()

REDACTED_UVICORN_LOGGING = deepcopy(uvicorn.config.LOGGING_CONFIG)
REDACTED_UVICORN_LOGGING["formatters"]["access"]["fmt"] = (
    '%(levelprefix)s session_id=%(session_id)s %(client_addr)s - "%(request_line)s" %(status_code)s'
)
REDACTED_UVICORN_LOGGING["filters"] = {"redaction": {"()": Redactor}}
for handler_config in REDACTED_UVICORN_LOGGING["handlers"].values():
    handler_config["filters"] = ["redaction"]

from artemis.runtime import (
    DeviceExecutionLock,
    clear_server_info,
    device_pool,
    shutdown_awake_service,
    start_awake_service,
    write_server_info,
)

from artemis.config import (
    DB_PATH,
    IMAGES_DIR,
    REPLAY_BASE_DIR,
    TEST_DATA_DIR,
    TEST_OUTPUTS_DIR,
    TRACES_PATH,
    WORKSPACE_ROOT,
    init_ls_address,
)
from artemis.resources import get_bundled_showcase_dist
from artemis.runtime.lifecycle import InterruptReason
from apps.admin_console.services import failure_ledger, qa_results, run_retention
from apps.admin_console.services import device_reconciler
from apps.admin_console.services.device_identity import device_identity
from apps.admin_console.services.host_registry import host_agent_enabled, host_registry
from apps.admin_console.services.host_tunnel import host_tunnels
from apps.admin_console.core.access_control import (
    AdminAPIError,
    CloudflareAccessVerifier,
    ServicePrincipalMiddleware,
    admin_api_error_handler,
    config_from_environment,
    public_tier,
    require_loopback_bind,
    require_qa,
)
from apps.admin_console.core.preview_access import preview_access_verifier
from apps.admin_console.core.preview_identity import configure_preview_identities
from apps.admin_console.core.preview_fixtures import initialize_preview_fixtures
from apps.admin_console.services.run_images import RequestSizeLimitMiddleware

try:
    from admin_console.core.security import SameOriginBoundaryMiddleware
    from admin_console.core.state import IN_FLIGHT_STATUSES, ServerState, state
    from admin_console.database.connection import db_session, get_db
    from admin_console.database.repositories.session_repository import session_repo
    from admin_console.database.repositories.step_repository import step_repo
    from admin_console.database.repositories.trace_repository import trace_repo
    from admin_console.routers import (
        agent,
        device_bridge,
        drain,
        failures,
        hosts,
        leases,
        media,
        preview_synthetic,
        prompt_critiques,
        replay,
        run_admin,
        run_annotations,
        run_bundle,
        runs,
        sessions,
        smartqa_check,
        steps,
        stream,
        system,
        tasks,
    )
    from admin_console.routers.replay import replay_manager
    from admin_console.services.ipc_service import ipc_service
    from admin_console.services.media_service import media_service
    from admin_console.services.model_service import model_service
    from admin_console.services.task_queue_service import task_queue_service
except ImportError:
    from apps.admin_console.core.security import SameOriginBoundaryMiddleware
    from apps.admin_console.core.state import IN_FLIGHT_STATUSES, state
    from apps.admin_console.database.repositories.session_repository import session_repo
    from apps.admin_console.routers import (
        agent,
        device_bridge,
        drain,
        failures,
        hosts,
        leases,
        media,
        preview_synthetic,
        prompt_critiques,
        replay,
        run_admin,
        run_annotations,
        run_bundle,
        runs,
        sessions,
        smartqa_check,
        steps,
        stream,
        system,
        tasks,
    )
    from apps.admin_console.routers.replay import replay_manager
    from apps.admin_console.services.ipc_service import ipc_service
    from apps.admin_console.services.model_service import model_service
    from apps.admin_console.services.task_queue_service import task_queue_service

# Initialize language server synchronization address
if not PREVIEW_PROFILE:
    init_ls_address()


@asynccontextmanager
async def _lifespan(_app: "FastAPI"):
    """Start server resources and release them on shutdown."""
    await on_startup()
    try:
        yield
    finally:
        await host_tunnels.close()
        await on_shutdown()


# Initialize FastAPI application
app = FastAPI(
    title="Artemis Admin & Trace Console",
    lifespan=_lifespan,
    dependencies=[Depends(public_tier), *([Depends(require_qa)] if PREVIEW_PROFILE else [])],
)
app.add_exception_handler(AdminAPIError, admin_api_error_handler)


async def safe_validation_error(_request, error: RequestValidationError):
    from artemis.utils.redaction import redact

    details = [
        {key: value for key, value in entry.items() if key in {"loc", "msg", "type"}}
        for entry in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": redact(details)})


app.add_exception_handler(RequestValidationError, safe_validation_error)
app.state.access_config = config_from_environment()
app.state.preview_profile = PREVIEW_PROFILE
app.state.preview_identities = configure_preview_identities(
    app.state.access_config, preview_profile=PREVIEW_PROFILE
)
if app.state.preview_identities:
    app.state.access_verifier = None
else:
    app.state.access_verifier = (
        preview_access_verifier(app.state.access_config)
        if PREVIEW_PROFILE
        else CloudflareAccessVerifier()
    )
logging.getLogger(__name__).info(
    "Admin access configured: mode=%s issuer=%s audience=%s admin_count=%d spaces=%s",
    app.state.access_config.auth_mode,
    app.state.access_config.issuer or "none",
    app.state.access_config.audience or "none",
    len(app.state.access_config.admin_subjects)
    + (0 if app.state.access_config.spaces_enabled else len(app.state.access_config.admin_emails)),
    app.state.access_config.spaces_enabled,
)
logger = logging.getLogger(__name__)
# A preview never adopts the live service's token: its own is fresh and container-local.
LIFECYCLE_TOKEN = (
    secrets.token_urlsafe(32)
    if PREVIEW_PROFILE
    else os.environ.get("ARTEMIS_LIFECYCLE_TOKEN") or secrets.token_urlsafe(32)
)
app.state.lifecycle_token = LIFECYCLE_TOKEN

# The console UI is served same-origin from this process, so no CORS grants
# exist at all; the boundary middleware rejects cross-origin browser traffic
# and unrecognized Host headers (DNS rebinding) instead.
if PREVIEW_PROFILE:
    # Innermost, so the Host/Origin boundary still screens requests before this answers.
    app.add_middleware(PreviewRouteGuard, route_source=app)
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(SameOriginBoundaryMiddleware)
app.add_middleware(ServicePrincipalMiddleware)


class TransportPeerProxyHeadersMiddleware:
    def __init__(self, app):
        self.app = ProxyHeadersMiddleware(
            app,
            trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            scope = {**scope, "artemis.transport_peer": scope.get("client")}
        await self.app(scope, receive, send)


proxy_aware_app = TransportPeerProxyHeadersMiddleware(app)


async def on_startup():
    """Startup lifecycle hooks."""
    state.is_shutting_down = False
    state.shutdown_event.clear()
    if PREVIEW_PROFILE:
        initialize_preview_fixtures(PREVIEW_ROOT, app.state.access_config)
        await asyncio.to_thread(run_annotations.initialize_notes)
        return
    qa_results.activate(session_repo.db_path, app.state.access_config.admin_emails)
    await asyncio.to_thread(run_annotations.initialize_notes)
    from apps.admin_console.services.config_store import ConfigStoreError
    from apps.admin_console.services.provider_settings import get_provider_settings

    try:
        provider_settings = get_provider_settings()
        await provider_settings.read()
        await provider_settings.activate_runtime()
    except ConfigStoreError:
        logging.getLogger(__name__).warning(
            "Provider settings are unavailable; complete server setup."
        )
    write_server_info(
        port=getattr(state, "port", 8000),
        host=getattr(state, "host", "127.0.0.1"),
        lifecycle_token=LIFECYCLE_TOKEN,
    )
    await asyncio.to_thread(start_awake_service)
    cleaned_device_locks = DeviceExecutionLock.cleanup_stale_locks()
    if cleaned_device_locks:
        print(f"[ServerStartup] Removed {cleaned_device_locks} stale device lock(s).")

    # Server adb and bridge phones resolve to durable devices (CHE-1473).
    importlib.import_module(
        "artemis.runtime.device_pool"
    ).identity_observer = device_identity.observe_adb

    # Warm the adb server and complete one enumeration before requests are
    # served, so submissions in the first seconds never race an adb cold start
    # and get a false "no devices attached" rejection.
    try:
        adb_warmed = await device_pool.warm_up_async()
    except Exception as exc:
        adb_warmed = False
        print(f"[ServerStartup] ADB warm-up failed: {exc}")
    if not adb_warmed:
        print(
            "[ServerStartup] ADB warm-up did not confirm a responding adb server; "
            "device enumeration will retry on demand."
        )
    asyncio.create_task(asyncio.to_thread(task_queue_service.archive_older_replays_on_launch))
    asyncio.create_task(
        asyncio.to_thread(task_queue_service.verify_chunks_exist_on_launch, replay_manager)
    )

    cleaned = session_repo.cleanup_orphans_on_startup()
    if cleaned > 0:
        print(f"[ServerStartup] Marked {cleaned} orphaned running session(s) as interrupted.")
    # Announce (and acknowledge) the interruptions committed above or left
    # pending by a previous server that stopped before delivering them.
    task_queue_service._drain_outcome_events()
    task_queue_service.restore_drained_queue()
    # Workers killed together with a previous daemon never remuxed their
    # recordings; publish whatever raw files they left behind.
    asyncio.create_task(asyncio.to_thread(task_queue_service.recover_orphaned_recordings_on_launch))
    from apps.admin_console.services import recording_conversion

    asyncio.create_task(asyncio.to_thread(recording_conversion.recover_on_launch))

    if host_agent_enabled():
        host_registry.reset_for_boot()

    await ipc_service.start_server()
    state.worker_task = asyncio.create_task(task_queue_service.queue_worker())
    # Finishes deferred deletions, and enforces retention only once an admin enabled it.
    state.retention_task = asyncio.create_task(run_retention.sweep_forever())
    state.retention_task.add_done_callback(run_retention.log_task_failure)
    state.failure_task = asyncio.create_task(failure_ledger.sweep_forever())
    state.failure_task.add_done_callback(run_retention.log_task_failure)
    # Expires silent hosts and connections to Unknown (CHE-1477).
    state.reconciler_task = asyncio.create_task(
        device_reconciler.tick_forever(host_registry.db_path)
    )
    state.reconciler_task.add_done_callback(run_retention.log_task_failure)


async def on_shutdown():
    """Stop task and IPC children before the UI server exits."""
    state.is_shutting_down = True
    state.shutdown_event.set()
    if PREVIEW_PROFILE:
        state.queue_items.clear()
        state.ipc_subscribers.clear()
        return
    task_queue_service._broadcast_event("server_shutdown", {"status": "stopping"})
    owned_items = {
        str(item["session_id"]): item
        for item in state.queue_items
        if isinstance(item, dict)
        and item.get("status") in IN_FLIGHT_STATUSES
        and item.get("session_id")
    }

    worker = state.worker_task
    if worker is not None and not worker.done():
        worker.cancel()
        try:
            await asyncio.wait_for(worker, timeout=5.0)
        except (asyncio.CancelledError, TimeoutError):
            pass
    state.worker_task = None
    retention = state.retention_task
    if retention is not None and not retention.done():
        retention.cancel()
        await asyncio.gather(retention, return_exceptions=True)
    state.retention_task = None
    failure_sweep = state.failure_task
    if failure_sweep is not None and not failure_sweep.done():
        failure_sweep.cancel()
        await asyncio.gather(failure_sweep, return_exceptions=True)
    state.failure_task = None
    reconciler_tick = state.reconciler_task
    if reconciler_tick is not None and not reconciler_tick.done():
        reconciler_tick.cancel()
        await asyncio.gather(reconciler_tick, return_exceptions=True)
    state.reconciler_task = None

    # Cancel in-flight run coroutines and wait for their finalizers (DB status,
    # session_ended broadcast, trace sync, recording recovery) to run.
    run_tasks = [t for t in list(task_queue_service._run_tasks) if not t.done()]
    for run_task in run_tasks:
        run_task.cancel()
    if run_tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*run_tasks, return_exceptions=True), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass
    for run in list(state.active_runs.values()):
        run_proc = run.get("process")
        if run_proc is not None and run_proc.returncode is None:
            await task_queue_service._terminate_worker_process(run_proc)
    state.active_runs.clear()
    if state.current_process is not None and state.current_process.returncode is None:
        await task_queue_service._terminate_worker_process(state.current_process)
    for item in state.queue_items:
        if isinstance(item, dict):
            DeviceExecutionLock.cancel_reservation(item.get("queue_ticket"))
    DeviceExecutionLock.cleanup_stale_locks()
    state.current_process = None
    state.queue_items.clear()
    # The runs were cut short by this server stopping, not by a user. A locked
    # or broken database must not skip the rest of the teardown below; whatever
    # stays pending is delivered by the next startup's drain.
    try:
        for session_id in owned_items:
            session_repo.lifecycle.interrupt(session_id, InterruptReason.SERVER_RESTARTED)
        for session_id, item in owned_items.items():
            task_queue_service._deliver_outcome(session_id, item)
        task_queue_service._drain_outcome_events()
    except (OSError, sqlite3.Error):
        logger.warning("Could not record or deliver shutdown interruptions", exc_info=True)

    await ipc_service.stop_server()
    state.ipc_subscribers.clear()
    await asyncio.to_thread(shutdown_awake_service)
    clear_server_info(
        port=getattr(state, "port", 8000),
        lifecycle_token=LIFECYCLE_TOKEN,
    )


# Mount modular routers
if PREVIEW_PROFILE:
    # Ahead of the real routers: first match wins, so these answer their real twins.
    app.include_router(preview_synthetic.router)
app.include_router(stream.router)
app.include_router(media.router)
app.include_router(sessions.router)
from apps.admin_console.routers import chats

app.include_router(chats.router)
app.include_router(runs.router)
app.include_router(run_bundle.router)
app.include_router(run_admin.router)
app.include_router(run_annotations.router)
app.include_router(run_annotations.comment_router)
app.include_router(prompt_critiques.router)
app.include_router(failures.router)
app.include_router(smartqa_check.router)
app.include_router(steps.router)
app.include_router(tasks.router)
app.include_router(replay.router)
app.include_router(system.router)
from apps.admin_console.routers import providers

app.include_router(providers.router)
app.include_router(drain.router)
app.include_router(device_bridge.router)
app.include_router(hosts.router)
app.include_router(leases.router)
app.include_router(agent.router)

# Mount cloud gateway router for Frappe / Cloud integration if present
try:
    from cloud_service.gateway import cloud_router

    app.include_router(cloud_router)
except ImportError:
    try:
        from apps.cloud_service.gateway import cloud_router

        app.include_router(cloud_router)
    except ImportError:
        pass


# ------------------------------------------------------------------------------
# Showcase UI (Angular 19) Unified Single-Port SPA Static Hosting
# ------------------------------------------------------------------------------
def _get_showcase_dist() -> Path:
    """Return the source build, or the immutable build bundled in a wheel."""
    base_dist = _workspace_root / "apps" / "showcase_ui" / "dist"
    candidates = [
        base_dist / "frontend" / "browser",
        base_dist / "browser",
        base_dist / "frontend",
        base_dist,
    ]
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "index.html").exists():
            return candidate
    bundled_dist = get_bundled_showcase_dist()
    if bundled_dist is not None:
        return bundled_dist
    return base_dist / "frontend" / "browser"


def _resolve_static_file(root: Path, relative_path: str) -> Path | None:
    """Return the requested file only when it truly lives under ``root``."""
    try:
        root = root.resolve()
        target = (root / relative_path).resolve()
    except (OSError, ValueError):
        return None
    if target.is_file() and target.is_relative_to(root):
        return target
    return None


@app.get("/", include_in_schema=False, dependencies=[Depends(public_tier)])
async def serve_showcase_root():
    """Explicitly serve the Showcase UI at the root path by default."""
    return await serve_showcase_spa("")


@app.get("/{full_path:path}", include_in_schema=False, dependencies=[Depends(public_tier)])
async def serve_showcase_spa(full_path: str):
    # Do not intercept API, media, or replay paths
    if (
        full_path.startswith("api/")
        or full_path.startswith("images/")
        or full_path.startswith("videos/")
        or full_path.startswith("local_file")
        or full_path == "docs"
        or full_path == "openapi.json"
        or full_path.startswith("redoc")
    ):
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Endpoint not found")

    clean_path = full_path.strip("/")

    if not PREVIEW_PROFILE and (
        preview_path := re.match(r"preview/pr/([0-9]+)(?:/|$)", clean_path)
    ):
        return HTMLResponse(
            f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Preview not available</title></head>
<body><main><h1>Preview for PR #{preview_path[1]} is not available</h1>
<p>No live preview is available at this URL.</p></main></body>
</html>""",
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )

    # Admin / Debug Console routes
    if (
        clean_path in ("admin", "debug")
        or clean_path.startswith("admin/")
        or clean_path.startswith("debug/")
    ):
        admin_index = _admin_console_dir / "index.html"
        if admin_index.exists():
            return HTMLResponse(admin_index.read_text(encoding="utf-8"))

    showcase_dist = _get_showcase_dist()

    # Exact static file match (js, css, images, fonts, favicon, logo).
    # Resolve and re-anchor under the static root so encoded traversal
    # sequences cannot address files outside the build directories.
    if clean_path:
        target_file = _resolve_static_file(showcase_dist, clean_path)
        if target_file is not None:
            return FileResponse(target_file)

        # Fallback for icons/logos if showcase UI hasn't been built yet
        public_root = _workspace_root / "apps" / "showcase_ui" / "public"
        public_file = _resolve_static_file(public_root, clean_path)
        if public_file is not None:
            return FileResponse(public_file)

    # Serve Showcase UI Angular SPA index.html
    index_file = showcase_dist / "index.html"
    if index_file.exists():
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    # Fallback message if Showcase UI is not built
    fallback_html = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Artemis Showcase UI - Not Built</title>
    <style>
        body {
            font-family: system-ui, -apple-system, sans-serif;
            background: #0f172a;
            color: #f8fafc;
            display: flex;
            align-items: center;
            justify-content: center;
            height: 100vh;
            margin: 0;
        }
        .card {
            background: #1e293b;
            padding: 2.5rem;
            border-radius: 1rem;
            box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5);
            max-width: 500px;
            text-align: center;
            border: 1px solid #334155;
        }
        h1 { color: #38bdf8; margin-top: 0; }
        code {
            background: #0f172a;
            padding: 0.25rem 0.5rem;
            border-radius: 0.375rem;
            color: #e2e8f0;
            font-size: 0.9em;
        }
        .btn {
            display: inline-block;
            margin-top: 1.5rem;
            padding: 0.75rem 1.5rem;
            background: #38bdf8;
            color: #0f172a;
            font-weight: bold;
            text-decoration: none;
            border-radius: 0.5rem;
            transition: background 0.2s;
        }
        .btn:hover { background: #0284c7; color: #fff; }
    </style>
</head>
<body>
    <div class="card">
        <h1>✨ Artemis Showcase UI</h1>
        <p>The Showcase UI (Angular frontend) has not been built yet.</p>
        <p>To compile the Showcase UI, run:</p>
        <p><code>cd apps/showcase_ui && npm install && npm run build</code></p>
        <p>Or launch using <code>./start.sh</code> or <code>artemis ui</code> to build automatically.</p>
        <a class="btn" href="/admin">Go to Admin Debug Console →</a>
    </div>
</body>
</html>"""
    return HTMLResponse(fallback_html)


if PREVIEW_PROFILE:
    # Refuse to boot a preview with a route nobody has classified.
    require_classified(app)


# ------------------------------------------------------------------------------
# Backward compatibility exports
# ------------------------------------------------------------------------------
get_active_model_info = model_service.get_active_model_info
start_ipc_server = ipc_service.start_server
queue_worker = task_queue_service.queue_worker
active_connections = state.active_connections
ipc_subscribers = state.ipc_subscribers
task_queue = state.task_queue
queue_goals = state.queue_goals


class ArtemisUvicornServer(uvicorn.Server):
    """Notify application streams before Uvicorn waits for them to close."""

    @staticmethod
    def _task_is_active() -> bool:
        """Check task state without doing process I/O from a signal handler."""
        proc = state.current_process
        if proc is not None and proc.returncode is None:
            return True
        return any(
            isinstance(item, dict) and item.get("status") in IN_FLIGHT_STATUSES
            for item in state.queue_items
        )

    @staticmethod
    def _schedule_signal_report(message: str) -> None:
        """Defer console output so a signal cannot re-enter Colorama writes."""
        try:
            asyncio.get_running_loop().call_soon(print, message)
        except RuntimeError:
            try:
                os.write(2, f"{message}\n".encode(errors="replace"))
            except OSError:
                pass

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        try:
            signal_name = signal.Signals(sig).name
        except ValueError:
            signal_name = "UNKNOWN"
        frame_location = "unknown"
        if frame is not None:
            frame_location = f"{frame.f_code.co_filename}:{frame.f_lineno}"
        signal_report = (
            f"[ServerSignal] Received {signal_name} ({sig}); "
            f"server PID={os.getpid()}, parent PID={os.getppid()}, frame={frame_location}"
        )
        self._schedule_signal_report(signal_report)

        if sys.platform == "win32" and sig == signal.SIGINT and self._task_is_active():
            self._schedule_signal_report(
                "[ServerSignal] Ignored Windows SIGINT while a mobile task is active. "
                "Stop the task first, or press Ctrl+Break to force server shutdown."
            )
            return

        state.is_shutting_down = True
        state.shutdown_event.set()
        super().handle_exit(sig, frame)


def run_ui_server(host: str, port: int, reload: bool = False) -> None:
    """Run the UI server with bounded, signal-aware graceful shutdown."""
    from artemis.config.host_agent import host_agent_enabled
    from apps.admin_console.services.bridge_session_service import MAX_ADB_PACKET_BYTES

    require_loopback_bind(app.state.access_config, host)
    websocket_options = {"ws_max_size": MAX_ADB_PACKET_BYTES} if host_agent_enabled() else {}
    configure_logging(streams=True)
    state.host = host
    state.port = port
    if not PREVIEW_PROFILE:
        write_server_info(port=port, host=host, lifecycle_token=LIFECYCLE_TOKEN)

    try:
        if reload:
            uvicorn.run(
                "apps.admin_console.server:proxy_aware_app",
                host=host,
                port=port,
                reload=True,
                log_config=REDACTED_UVICORN_LOGGING,
                proxy_headers=False,
                timeout_graceful_shutdown=5,
                **websocket_options,
            )
            return

        config = uvicorn.Config(
            proxy_aware_app,
            log_config=REDACTED_UVICORN_LOGGING,
            host=host,
            port=port,
            proxy_headers=False,
            timeout_graceful_shutdown=5,
            **websocket_options,
        )
        configure_logging()
        server = ArtemisUvicornServer(config)
        app.state.uvicorn_server = server
        server.run()
    finally:
        app.state.uvicorn_server = None
        if not PREVIEW_PROFILE:
            clear_server_info(port=port, lifecycle_token=LIFECYCLE_TOKEN)


def main(argv: list[str] | None = None) -> None:
    """Parse the daemon/standalone server bind address and run Uvicorn."""
    parser = argparse.ArgumentParser(description="Run the Artemis Admin Console server")
    parser.add_argument(
        "--host",
        default=os.environ.get("ARTEMIS_SERVER_HOST", "127.0.0.1"),
        help=(
            "Address to bind the HTTP server to. Defaults to loopback; expose "
            "remotely via a Tailscale/SSH tunnel rather than a wide bind."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "8000")),
        help="TCP port for the HTTP server.",
    )
    args = parser.parse_args(argv)
    run_ui_server(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
