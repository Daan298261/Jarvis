from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import investigations

from .agent.queue_watcher import QUEUE_WATCHER, enqueue_prompt_file
from .api import advisor, agent_policy, agent_portability, agent_rooms, amazon_ads, approvals, auth, automation_breaker, autonomy, blackgrid, capability_lab, coding, companion, computer_use, context_repo, custom_presence, cyber_ato, decision, delegation, diagnostics, guest_portals, help as help_api, hexstrike, ingest, installer, integrations, license, lmstudio, lta, mcp, media, memory, mobile, model, modules, named_personas, owner_chat, packs, perception, perception_commentary, perception_identity, permissions, projects, queue, recovery, reversibility, runtime_profiles, security_agents, self_dev, session_personality, settings, setup, skill_forge, supermemory, swarm, system, tasks, tools, trajectories, vault, voice, voice_profiles, worker_environments, workflows, rea
from .api import model_unload_all
from .inference.bgm_consumer import router as bgm_consumer_router
from .auth import authenticate_request, authenticate_websocket
from .guests.service import authenticate_guest_request, extract_guest_token_from_request
from . import startup_health
from .config import default_allowed_directories, load_settings, logs_dir, repo_root, save_settings
from .db import init_db
from .events import BUS
from .hardware import hardware_dict
from .inference.hotswap import local_lmstudio_fallback_settings
from .inference.manager import MANAGER
from .inference.profiles import preferred_startup_profile
from .integrations.setup import WHATSAPP_PAIRING
from .swarm.capabilities import register_localhost_capabilities
from .swarm.nodes import register_localhost_node
from .swarm.workers import bind_workers_to_node
from .observability.rolling_log import install_rolling_log, record_event
from .tools.mcp_runtime import MCP
from .tools.registry import REGISTRY
from .mobile.calls import router as companion_calls_router
from .mobile.runtime import MobileRuntime

logging.basicConfig(level=logging.INFO, filename=str(logs_dir() / "jarvis.log"), filemode="a")
console = logging.StreamHandler()
console.setLevel(logging.INFO)
logging.getLogger().addHandler(console)

app = FastAPI(title="Jarvis", version=__version__)
settings_obj = load_settings()
origins = [
    f"http://127.0.0.1:{settings_obj.bind_port}",
    f"http://localhost:{settings_obj.bind_port}",
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "https://tauri.localhost",
    "http://tauri.localhost",
    "https://asset.localhost",
    "http://asset.localhost",
    "*",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(investigations.router)
app.include_router(tasks.router)
app.include_router(delegation.router)
app.include_router(advisor.router)
app.include_router(queue.router)
app.include_router(system.router)
app.include_router(model.router)
app.include_router(bgm_consumer_router, prefix="/api/model")
app.include_router(model_unload_all.router)
app.include_router(tools.router)
app.include_router(settings.router)
app.include_router(mcp.router)
app.include_router(memory.router)
app.include_router(voice.router)
app.include_router(owner_chat.router)
app.include_router(projects.router)
app.include_router(session_personality.router)
app.include_router(named_personas.router)
app.include_router(custom_presence.router)
app.include_router(help_api.router)
app.include_router(voice_profiles.router)
app.include_router(workflows.router)
app.include_router(self_dev.router)
app.include_router(coding.router)
app.include_router(mobile.router)
app.include_router(companion.router)
app.include_router(companion.owner_router)
app.include_router(media.router)
app.include_router(swarm.router)
app.include_router(worker_environments.router)
app.include_router(runtime_profiles.router)
app.include_router(hexstrike.router)
app.include_router(permissions.router)
app.include_router(approvals.router)
app.include_router(reversibility.router)
app.include_router(computer_use.router)
app.include_router(lmstudio.router)
app.include_router(packs.router)
app.include_router(modules.router)
app.include_router(blackgrid.router)
app.include_router(trajectories.router)
app.include_router(skill_forge.router)
app.include_router(agent_rooms.router)
app.include_router(context_repo.router)
app.include_router(supermemory.router)
app.include_router(vault.router)
app.include_router(agent_portability.router)
app.include_router(guest_portals.owner_router)
app.include_router(guest_portals.guest_router)
app.include_router(license.router)
app.include_router(decision.router)
app.include_router(capability_lab.router)
app.include_router(cyber_ato.router)
app.include_router(security_agents.router)
app.include_router(lta.router)
app.include_router(rea.router)
app.include_router(autonomy.router)
app.include_router(automation_breaker.router)
app.include_router(agent_policy.router)
app.include_router(amazon_ads.router)
app.include_router(setup.router)
app.include_router(integrations.router)
app.include_router(diagnostics.router)
app.include_router(recovery.router)
app.include_router(installer.router)
app.include_router(ingest.router)
app.include_router(perception.router)
app.include_router(perception_commentary.router)
app.include_router(perception_identity.router)
app.include_router(companion_calls_router)
mobile_runtime = MobileRuntime()
_startup_tasks: set[asyncio.Task] = set()


def _start_optional_step(name, fn) -> None:
    task = asyncio.create_task(startup_health.run_step(name, fn), name=f"startup-{name}")
    _startup_tasks.add(task)
    task.add_done_callback(_startup_tasks.discard)

frontend_dist = repo_root() / "frontend" / "dist"


@app.middleware("http")
async def rolling_log_http_middleware(request: Request, call_next):
    try:
        response = await call_next(request)
        if response.status_code >= 500:
            record_event(
                "http_error",
                message=f"HTTP {response.status_code}",
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
            )
        return response
    except Exception as exc:
        record_event(
            "exception",
            message=str(exc),
            source="http",
            method=request.method,
            path=request.url.path,
        )
        raise


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    # Companion routes enforce device proof/session auth even on localhost.
    # They never inherit the owner's key or the desktop convenience exemption.
    if request.url.path.startswith("/api/companion/"):
        return await call_next(request)
    if authenticate_request(request):
        return await call_next(request)

    path = request.url.path
    if path.startswith("/api/guest/"):
        guest_ctx = authenticate_guest_request(request)
        if guest_ctx is not None:
            request.state.guest = guest_ctx
            return await call_next(request)
        if extract_guest_token_from_request(request):
            return await call_next(request)
        return JSONResponse(
            {"detail": "Guest portal authentication required"},
            status_code=401,
        )

    return JSONResponse(
        {
            "detail": "Authentication required. Provide a valid private key via Authorization: Bearer, X-Jarvis-Key header, or ?key= query parameter."
        },
        status_code=401,
    )


@app.on_event("startup")
async def startup() -> None:
    app.state.startup_id = str(uuid.uuid4())
    startup_health.reset()
    await startup_health.run_step("database", init_db, critical=True)
    from .agent.development_scheduler import DEVELOPMENT

    # RFC-0211: the scheduler needs the database; a failure degrades startup instead of aborting it.
    await startup_health.run_step("development_scheduler", DEVELOPMENT.start)
    try:
        from .recovery.hooks import startup_recovery

        startup_recovery()
    except Exception:
        logging.debug("Recovery journal startup reconcile skipped", exc_info=True)
    try:
        from .agent.durable_execution.recovery import reconcile_execution_on_startup

        await reconcile_execution_on_startup()
    except Exception:
        logging.debug("Execution lease reconcile skipped", exc_info=True)
    async def _register_node():
        node = await register_localhost_node()
        await bind_workers_to_node(node.id)
        await register_localhost_capabilities(node.id)
        await _auto_start_supermemory_and_refresh_node(node.id)
        return node

    _start_optional_step("localhost_node", _register_node)
    try:
        from .decision.laya import runtime as laya_runtime

        laya_runtime.restore_on_startup()
    except Exception:
        logging.debug("Laya startup restore skipped", exc_info=True)
    current = load_settings()
    persist_dirs = False
    try:
        from .config import is_ephemeral_workspace_path, settings_path

        raw_path = settings_path()
        if raw_path.exists():
            raw_dirs = json.loads(raw_path.read_text(encoding="utf-8")).get("allowed_directories") or []
            if any(is_ephemeral_workspace_path(str(item)) for item in raw_dirs):
                persist_dirs = True
    except Exception:
        persist_dirs = False
    if not current.allowed_directories:
        current.allowed_directories = default_allowed_directories()
        persist_dirs = True
    if persist_dirs:
        save_settings(current)
    await startup_health.run_step("tool_registry", lambda: REGISTRY.apply_settings(current))
    try:
        from .auth import ensure_owner_private_key

        ensure_owner_private_key()
    except Exception:
        logging.debug("Owner private key ensure on startup skipped", exc_info=True)
    try:
        from .decision.hooks import register_decision_hooks

        register_decision_hooks()
    except Exception:
        logging.debug("Decision-tier hook registration skipped", exc_info=True)
    logs_dir().mkdir(exist_ok=True)
    try:
        from .runtime.elevation import log_elevation_startup_status

        log_elevation_startup_status()
    except Exception:
        logging.debug("Elevation startup status skipped", exc_info=True)
    try:
        from .installer.license_sidecar import apply_pending_sidecar_license

        apply_pending_sidecar_license()
    except Exception:
        logging.exception("License sidecar pending apply failed")
    install_rolling_log(loop=asyncio.get_running_loop())
    record_event("startup", message="Jarvis backend started", startup_id=app.state.startup_id)
    try:
        from .config import apply_playwright_browsers_path
        from .inference.lmstudio_catalog import apply_huggingface_home

        apply_huggingface_home()
        apply_playwright_browsers_path()
    except Exception:
        logging.debug("Extra-drive cache dest apply on startup skipped", exc_info=True)
    _start_optional_step(
        "hardware_snapshot",
        lambda: asyncio.to_thread(
            lambda: Path(repo_root() / "data" / "hardware.json").write_text(json.dumps(hardware_dict(), indent=2), encoding="utf-8")
        ),
    )
    try:
        from .licensing.clock_log import record_clock_sample

        record_clock_sample()
    except Exception:
        logging.debug("UTC clock log sample skipped", exc_info=True)
    if current.mcp_servers:
        _start_optional_step("mcp", lambda: MCP.refresh(current.mcp_servers))
    if current.rea.enabled:
        try:
            from .security.rea_mcp import register_rea_mcp

            await register_rea_mcp()
        except Exception:
            logging.exception("REA MCP registration failed")
    try:
        from .memory.obsidian_vault import bind_vault, ensure_default_vault, public_binding_status

        kv = current.knowledge_vault
        skip_default = os.environ.get("JARVIS_SKIP_DEFAULT_VAULT") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )
        if skip_default:
            if kv.vault_path.strip() and not public_binding_status().get("bound"):
                bind_vault(kv.vault_path.strip(), init_layout=kv.jarvis_managed_layout)
        else:
            result = ensure_default_vault(
                configured_path=kv.vault_path.strip(),
                init_layout=kv.jarvis_managed_layout or not kv.vault_path.strip(),
            )
            bound_path = str(result.get("vault_path") or "").strip()
            if bound_path and (
                current.knowledge_vault.vault_path != bound_path
                or not current.knowledge_vault.jarvis_managed_layout
            ):
                current.knowledge_vault.vault_path = bound_path
                current.knowledge_vault.jarvis_managed_layout = True
                if bound_path not in current.allowed_directories:
                    current.allowed_directories.append(bound_path)
                save_settings(current)
    except Exception:
        logging.debug("Vault bind on startup skipped", exc_info=True)
    try:
        asyncio.create_task(_auto_start_crucix())
        asyncio.create_task(_auto_start_blackgrid())
    except Exception:
        logging.debug("Supermemory auto-start scheduling skipped", exc_info=True)
    from .engine_mode import model_enabled
    if model_enabled(current) and current.inference.auto_load and not os.environ.get("JARVIS_SKIP_MODEL"):
        asyncio.create_task(_autoload_model(current))

    launch_prompt = os.environ.get("JARVIS_LAUNCH_PROMPT")
    if launch_prompt:
        enqueue_prompt_file(launch_prompt)

    launch_prompt_file = os.environ.get("JARVIS_LAUNCH_PROMPT_FILE")
    if launch_prompt_file and Path(launch_prompt_file).exists():
        try:
            content = Path(launch_prompt_file).read_text(encoding="utf-8")
            enqueue_prompt_file(content)
        except Exception:
            logging.exception("Failed to read JARVIS_LAUNCH_PROMPT_FILE %s", launch_prompt_file)

    QUEUE_WATCHER.start()
    if not os.environ.get("JARVIS_SKIP_MODEL"):
        from .inference.running_models import RUNNING_MODELS

        RUNNING_MODELS.start()
    mobile_runtime.start()
    try:
        from .inference.status_monitor import STATUS_MONITOR

        STATUS_MONITOR.start()
    except Exception:
        logging.debug("Model status monitor start skipped", exc_info=True)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        from .inference.idle_unload import IDLE_UNLOAD

        IDLE_UNLOAD.start()
    # Never await queue ingest on the startup path — create_task / routing can
    # stall (model/network) and leave Uvicorn stuck at "Waiting for application
    # startup" with nothing listening on :4780.
    asyncio.create_task(QUEUE_WATCHER.process_pending())
    try:
        from .tts.warm_start import schedule_tts_warm_start

        schedule_tts_warm_start()
    except Exception:
        logging.debug("TTS warm-start scheduling skipped", exc_info=True)
    if model_enabled(current) and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from .inference.front_runtime import FRONT_RUNTIME

            asyncio.create_task(FRONT_RUNTIME.ensure_started(current))
        except Exception:
            logging.debug("Front runtime start skipped", exc_info=True)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from .persona.named_persona import reapply_stored_main_persona
            from .presence.custom_ui import reapply_stored_custom_presence

            def _restore_presence():
                reapply_stored_main_persona()
                reapply_stored_custom_presence()

            _start_optional_step("presence", lambda: asyncio.to_thread(_restore_presence))
        except Exception:
            logging.debug("Named persona reapply skipped", exc_info=True)
    asyncio.create_task(_maybe_launch_greeting(app.state.startup_id))
    asyncio.create_task(_maybe_notify_health())


async def _maybe_notify_health() -> None:
    try:
        from .systems.health_notify import maybe_notify_health

        await maybe_notify_health()
    except Exception:
        logging.exception("Health notify failed")


async def _maybe_launch_greeting(startup_id: str) -> None:
    try:
        from .persona.greeting import maybe_send_launch_greeting

        await maybe_send_launch_greeting(startup_id)
    except Exception:
        logging.exception("Launch greeting failed")


async def _auto_start_supermemory_and_refresh_node(node_id: str) -> None:
    """Start the private sidecar after Jarvis starts, then refresh node inventory."""
    try:
        from .modules.supermemory_runtime import auto_start as auto_start_supermemory

        await auto_start_supermemory()
    except Exception:
        logging.exception("Supermemory auto-start failed")
    finally:
        try:
            await bind_workers_to_node(node_id)
            await register_localhost_capabilities(node_id)
        except Exception:
            logging.debug("Supermemory node registration refresh skipped", exc_info=True)


async def _auto_start_crucix() -> None:
    try:
        from .modules.crucix_runtime import auto_start as auto_start_crucix
        await auto_start_crucix()
    except Exception:
        logging.exception("Crucix auto-start failed")


async def _auto_start_blackgrid() -> None:
    try:
        from .studio.blackgrid_runtime import auto_start as auto_start_blackgrid
        await auto_start_blackgrid()
    except Exception:
        logging.exception("BlackGrid auto-start failed")


@app.on_event("shutdown")
async def shutdown() -> None:
    tasks = list(_startup_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    try:
        from .agent.development_scheduler import DEVELOPMENT

        await DEVELOPMENT.close()
    except Exception:
        logging.exception("RFC-0211 development scheduler shutdown failed")
    try:
        from .inference.front_runtime import FRONT_RUNTIME

        from .api.settings import stop_front_reconfigure
        await stop_front_reconfigure()
        await FRONT_RUNTIME.stop()
    except Exception:
        logging.debug("Front runtime shutdown skipped", exc_info=True)
    from .reverse_engineering.runtime import SERVICE as INVESTIGATIONS

    await INVESTIGATIONS.shutdown()
    QUEUE_WATCHER.stop()
    from .inference.running_models import RUNNING_MODELS

    RUNNING_MODELS.stop()
    from .inference.idle_unload import IDLE_UNLOAD

    IDLE_UNLOAD.stop()
    try:
        from .inference.status_monitor import STATUS_MONITOR

        STATUS_MONITOR.stop()
        from .inference.model_details_cache import MODEL_DETAILS
        MODEL_DETAILS.stop()
    except Exception:
        logging.debug("Model status monitor stop skipped", exc_info=True)
    try:
        from .memory.obsidian_vault import stop_watch

        stop_watch()
    except Exception:
        logging.debug("Obsidian vault watch stop skipped", exc_info=True)
    await WHATSAPP_PAIRING.close()
    await mobile_runtime.stop()
    try:
        from .security.hexstrike import HEXSTRIKE

        await HEXSTRIKE.stop()
    except Exception:
        logging.debug("HexStrike shutdown skipped", exc_info=True)
    try:
        from .modules.supermemory_runtime import shutdown as shutdown_supermemory
        await shutdown_supermemory()
    except Exception:
        logging.debug("Supermemory shutdown skipped", exc_info=True)
    try:
        from .modules.crucix_runtime import shutdown as shutdown_crucix
        await shutdown_crucix()
    except Exception:
        logging.debug("Crucix shutdown skipped", exc_info=True)
    try:
        await MCP.close_all()
    except Exception:
        logging.debug("MCP shutdown skipped", exc_info=True)
    try:
        from .db.session import dispose_database_engine

        await dispose_database_engine()
    except Exception:
        logging.debug("Database engine dispose skipped", exc_info=True)
    try:
        from .studio.blackgrid_runtime import stop as shutdown_blackgrid
        await shutdown_blackgrid()
    except Exception:
        logging.debug("BlackGrid shutdown skipped", exc_info=True)


async def _autoload_model(current) -> None:
    from .engine_mode import model_enabled
    if not model_enabled(current):
        return
    # Discovery offers are independent of the saved boot choice. New servers
    # must neither take it over nor leave autoload waiting for a modal choice.
    try:
        if current.inference.backend in {"lmstudio", "lm-studio", "lm_studio"}:
            from .inference.lmstudio_server import ensure_local_lmstudio, is_loopback_host

            if is_loopback_host(current.inference.host):
                boot = await ensure_local_lmstudio(
                    host=current.inference.host, port=current.inference.port,
                    model=current.inference.remote_model,
                    context_size=current.inference.context_size,
                )
                if not boot.get("ok"):
                    raise RuntimeError(boot.get("detail") or "The selected LM Studio model did not load")
        if current.inference.backend == "ollama":
            from .inference.ollama_runtime import ensure_local_ollama, is_loopback_host

            if is_loopback_host(current.inference.host):
                boot = await ensure_local_ollama(
                    host=current.inference.host, port=current.inference.port,
                    model=current.inference.remote_model, pull_if_missing=False,
                )
                if not boot.get("ok"):
                    raise RuntimeError(boot.get("detail") or "The selected Ollama model did not load")
        await MANAGER.load(current, context_size=current.inference.context_size)
    except Exception as exc:
        MANAGER.state.last_error = str(exc)[:500]
        fallback = local_lmstudio_fallback_settings(current)
        if fallback is None:
            logging.exception("Model auto-load failed; it can be loaded from the Model page")
            return
        try:
            profile = preferred_startup_profile(fallback.inference.profile)
            await MANAGER.load(fallback, profile)
        except Exception:
            logging.exception("LM Studio was unavailable and local fallback failed")
            return
        logging.warning(
            "LM Studio was unavailable at startup; temporarily using local profile %s; saved selection retained",
            profile,
        )


@app.get("/api/health")
async def health():
    """Liveness only — must never block the event loop.

    Elevation / computer-use probes are expensive (schtasks, path walks) and used
    to run inline here. Cold-start and companion clients poll this endpoint often;
    any sync stall starves task APIs. Heavy detail lives on /api/system/status.
    """
    from .runtime.elevation import is_elevated

    return {
        "ok": startup_health.ready(),
        "elevated": is_elevated(),
        "pid": os.getpid(),
        "executable": sys.executable,
        "platform": os.name,
        "startup": startup_health.report(),
    }


@app.websocket("/api/ws")
async def websocket_endpoint(ws: WebSocket):
    if not authenticate_websocket(ws):
        await ws.close(code=4401, reason="Unauthorized: invalid private key")
        return
    await ws.accept()
    queue_bus = BUS.subscribe()
    try:
        while True:
            event = await queue_bus.get()
            await ws.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        BUS.unsubscribe(queue_bus)


if frontend_dist.exists():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def spa(full_path: str):
        candidate = frontend_dist / full_path
        if full_path and candidate.exists() and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(frontend_dist / "index.html")
