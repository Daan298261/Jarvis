from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..agent.agent_benchmark import (
    apply_expected_solution,
    check_case,
    format_prompt,
    get_case,
    list_results as list_agent_results,
    list_suite,
    prepare_case,
    record_case_result,
    empty_metrics,
)
from ..config import load_settings, save_settings
from ..inference.bgm_consumer import router as bgm_consumer_router
from ..inference.live_agent_suite import agent_suite_root, live_suite_status, start_live_suite
from ..inference.benchmarks import list_benchmarks, record_benchmark_sample, task_outcome_stats
from ..inference.backends import probe_remote_server
from ..inference.hardware_gate import hardware_purchase_gate
from ..inference.harness import load_last_report, run_harness
from ..inference.idle_unload import IDLE_UNLOAD
from ..inference.manager import MANAGER
from ..inference.running_models import RUNNING_MODELS, Action, audit_control
from ..inference.model_launch import ModelStart, vram_snapshot
from ..inference.tool_capability import capability_status, probe_tool_capability
from ..inference.profiles import declared_profiles, resolve_profile
from ..runtime_install import component_status_payload, start_component_install
from ..persona.owner_chat import rebind_owner_conversations_after_hotswap

router = APIRouter(prefix="/api/model", tags=["model"])
router.include_router(bgm_consumer_router)


@router.get("/node-inventory")
async def node_ai_inventory(refresh: bool = False):
    from ..inference.node_inventory import NODE_INVENTORY
    return await NODE_INVENTORY.scan(force=refresh)


class LoadBody(BaseModel):
    profile: str | None = None


class RunningModelChoice(BaseModel):
    action: Action
    confirm: bool = False


@router.get("/running")
async def running_models():
    return RUNNING_MODELS.snapshot()


@router.post("/running/scan")
async def scan_running_models():
    return await RUNNING_MODELS.scan(force=True)


@router.get("/running/profiles")
async def running_model_profiles():
    return await RUNNING_MODELS.profiles()


@router.get("/running/vram")
async def running_model_vram():
    return await asyncio.to_thread(vram_snapshot)


@router.post("/running/start/preview")
async def preview_running_model_start(body: ModelStart):
    try:
        return await RUNNING_MODELS.start_model(body, preview=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/running/start")
async def start_running_model(body: ModelStart):
    if not body.confirm:
        raise HTTPException(400, "Explicit confirmation is required to start a model")
    try:
        return await RUNNING_MODELS.start_model(body)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, f"Model start failed: {exc}") from exc


@router.post("/running/{identifier}/choice")
async def choose_running_model(identifier: str, body: RunningModelChoice):
    audit_control(body.action, detail={"identifier": identifier, "confirm": body.confirm})
    if body.action in {"stop", "replace"} and not body.confirm:
        audit_control(body.action, ok=False, detail={"error": "confirmation required"})
        raise HTTPException(400, "Confirm stopping this model; other clients may be using it")
    try:
        result = await RUNNING_MODELS.decide(identifier, body.action)
        audit_control(body.action, ok=True, detail={"identifier": identifier})
        return result
    except ValueError as exc:
        audit_control(body.action, ok=False, detail={"error": str(exc)[:300]})
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        audit_control(body.action, ok=False, detail={"error": str(exc)[:300]})
        raise HTTPException(503, f"The model choice failed: {exc}") from exc


class HarnessBody(BaseModel):
    live: bool = False
    background: bool = False


@router.post("/install/heretic-27b")
async def install_heretic_27b():
    """Start the owner-requested internal 27B download; never installs LM Studio."""
    state = await start_component_install("heretic_27b_model")
    return {"component": state, "status": component_status_payload()}


class AgentSuiteRunBody(BaseModel):
    case_id: str | None = None
    simulate_success: bool = False


class LiveAgentSuiteBody(BaseModel):
    profiles: list[str] = ["balanced", "expert"]
    case_ids: list[str] | None = None


@router.get("")
async def model_status():
    settings = load_settings()
    snapshot = await MANAGER.snapshot(settings)
    from ..inference.model_details_cache import MODEL_DETAILS
    snapshot.update(MODEL_DETAILS.read())
    snapshot.setdefault("profiles", [])
    snapshot.setdefault("outcomes", {})
    snapshot.setdefault("benchmarks", [])
    snapshot.setdefault("harness", None)
    snapshot["tool_capability"] = capability_status(MANAGER.provider)
    return snapshot


@router.get("/probe")
async def probe_inference():
    settings = load_settings()
    probe = await probe_remote_server(
        settings.inference.host,
        settings.inference.port,
        settings.inference.api_key,
        timeout=8,
    )
    return {
        "backend": settings.inference.backend,
        "host": settings.inference.host,
        "port": settings.inference.port,
        "base_url": f"http://{settings.inference.host}:{settings.inference.port}/v1",
        **probe,
    }


@router.post("/tool-capability/probe")
async def probe_loaded_tool_capability():
    if not MANAGER.provider or not MANAGER.state.loaded:
        raise HTTPException(409, "Load a model before probing tool calls")
    profile = resolve_profile(MANAGER.state.profile or load_settings().inference.profile)
    return await probe_tool_capability(MANAGER.provider, thinking=profile.thinking, force=True)


@router.get("/benchmarks")
async def model_benchmarks(limit: int = 50):
    outcomes = await task_outcome_stats()
    return {"outcomes": outcomes, "samples": await list_benchmarks(limit=limit)}


@router.post("/benchmarks/snapshot")
async def capture_benchmark():
    settings = load_settings()
    await MANAGER.refresh_resources()
    state = MANAGER.state
    row = await record_benchmark_sample(
        profile=state.profile or settings.inference.profile,
        quantization=state.quant,
        context_size=state.context_size,
        prompt_tps=state.prompt_tps,
        generation_tps=state.generation_tps,
        vram_used_mib=state.vram_used_mib,
        ram_used_gb=state.ram_used_gb,
        load_time_seconds=state.load_time_seconds,
        source="snapshot",
    )
    return {"ok": True, "sample": None if row is None else {
        "id": row.id,
        "tokens_per_second": row.generation_tps,
        "prompt_tokens_per_second": row.prompt_tps,
        "vram_used_mib": row.vram_used_mib,
        "task_success_rate": row.task_success_rate,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }}


def _hardware_gate_aliases(report: dict) -> dict:
    """Keep #31 fields and the #29 names HardwareGateCard still reads."""
    report["purchase_allowed"] = bool(report.get("purchase_recommended"))
    report["recommendation"] = report.get("reason") or report.get("hardware_recommendation") or ""
    report["inference_samples"] = report.get("sample_count") or 0
    report["agent_results"] = report.get("agent_suite_successes") or 0
    report["deferred_until_measured"] = report.get("deferred_purchases") or []
    report["bottlenecks"] = [report["bottleneck"]] if report.get("bottleneck") else []
    return report


@router.get("/hardware-gate")
async def hardware_gate():
    return _hardware_gate_aliases(await hardware_purchase_gate())


@router.get("/agent-suite")
async def agent_suite():
    payload = list_suite()
    payload["live_comparison_blocked"] = False
    payload["live_comparison_reason"] = "Live runs use the selected local models and verify each workspace outcome."
    payload["results"] = await list_agent_results(limit=40)
    return payload


@router.post("/agent-suite/live")
async def launch_live_agent_suite(body: LiveAgentSuiteBody):
    try:
        return await start_live_suite(profiles=body.profiles, case_ids=body.case_ids)
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/agent-suite/live/{job_id}")
async def get_live_agent_suite(job_id: str):
    job = live_suite_status(job_id)
    if job is None:
        raise HTTPException(404, "Live suite job not found")
    return job


@router.post("/agent-suite/run")
async def run_agent_suite_case(body: AgentSuiteRunBody | None = None):
    body = body or AgentSuiteRunBody()
    try:
        case = get_case(body.case_id or "json-update")
    except KeyError:
        raise HTTPException(404, "Unknown agent-suite case")
    workspace = agent_suite_root() / case.id
    ctx = prepare_case(case, workspace)
    prompt = format_prompt(case, ctx)
    if body.simulate_success:
        apply_expected_solution(case, ctx)
        ok, notes = check_case(case, workspace, ctx)
        metrics = {**empty_metrics(), "success": True, "verification_result": notes}
        await record_case_result(case=case, metrics=metrics, source="simulated", workspace=str(workspace), notes=notes)
        return {"success": True, "prompt": prompt, "notes": notes, "case_id": case.id}
    ok, notes = check_case(case, workspace, ctx)
    metrics = {**empty_metrics(), "success": ok, "verification_result": notes}
    await record_case_result(case=case, metrics=metrics, source="unsolved", workspace=str(workspace), notes=notes)
    return {"success": ok, "prompt": prompt, "notes": notes, "case_id": case.id}


@router.get("/harness")
async def model_harness():
    return load_last_report() or {"ran_at": None, "model_available": False, "blocked_reason": "not run yet"}


@router.post("/harness/run")
async def run_model_harness():
    report = await run_harness(
        loaded=MANAGER.state.loaded,
        chat=MANAGER.provider.chat if MANAGER.provider else None,
        refresh_resources=MANAGER.refresh_resources,
        state=MANAGER.state,
        persist=True,
    )
    return report.as_dict()


@router.post("/load")
async def load_model(body: LoadBody | None = None):
    settings = load_settings()
    from ..engine_mode import model_enabled
    if not model_enabled(settings):
        raise HTTPException(status_code=409, detail="JEV/Laya only is active. Enable a model mode before loading.")
    IDLE_UNLOAD.explicit_load()  # an explicit Load lifts the Unload hold
    profile = (body.profile if body else None) or settings.inference.profile
    previous_context = int(MANAGER.state.context_size or settings.inference.context_size or 0)
    target = resolve_profile(profile)
    target_context = int(target.context_size or settings.inference.context_size or 0)
    try:
        if settings.inference.backend == "ollama":
            from ..inference.ollama_runtime import ensure_local_ollama, is_loopback_host

            if is_loopback_host(settings.inference.host):
                boot = await ensure_local_ollama(
                    host=settings.inference.host, port=settings.inference.port,
                    model=settings.inference.remote_model, pull_if_missing=False,
                )
                if not boot.get("ok"):
                    raise RuntimeError(boot.get("detail") or "The selected Ollama model did not load")
        await MANAGER.load(settings, profile)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)[:500])
    if body and body.profile:
        settings.inference.profile = body.profile
        settings.inference.gguf_path = ""
        save_settings(settings)
    rebind_owner_conversations_after_hotswap(
        int(MANAGER.state.context_size or target_context),
        previous_context_limit=previous_context if previous_context > 0 else None,
    )
    from ..inference.status_monitor import STATUS_MONITOR

    return await STATUS_MONITOR.get_snapshot(settings, force_refresh=True)


@router.post("/unload")
async def unload_model():
    await MANAGER.unload()
    settings = load_settings()
    from ..inference.status_monitor import STATUS_MONITOR

    return await STATUS_MONITOR.get_snapshot(settings, force_refresh=True)


class DiscoverLocalBody(BaseModel):
    deep: bool = False
    import_new: bool = False
    paths: list[str] | None = None


@router.get("/discover-local")
async def discover_local_models(deep: bool = False):
    from ..inference.model_discovery import scan_local_ggufs
    return await asyncio.to_thread(scan_local_ggufs, deep=deep)


@router.post("/discover-local")
async def discover_local_models_action(body: DiscoverLocalBody):
    from ..inference.model_discovery import register_all_from_scan, register_discovered_paths, scan_local_ggufs
    if body.paths:
        return await asyncio.to_thread(register_discovered_paths, body.paths)
    if body.import_new:
        return await asyncio.to_thread(register_all_from_scan, deep=body.deep)
    return await asyncio.to_thread(scan_local_ggufs, deep=body.deep)
