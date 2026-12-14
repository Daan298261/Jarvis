from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from ..config import AppSettings, logs_dir, runtime_dir
from ..hardware import detect_hardware
from ..providers.base import ChatMessage
from .profiles import ModelProfile, profile_gguf, resolve_mmproj

log = logging.getLogger("jarvis.inference.backends")

LLAMA_CPP_ALIASES = {
    "llama.cpp",
    "llamacpp",
    "llama_cpp",
    "llama",
    "local",
    "local-llama",
    "local_llama",
    "local-llama.cpp",
}
OLLAMA_ALIASES = {"ollama"}
LMSTUDIO_ALIASES = {"lmstudio", "lm-studio", "lm_studio"}
VLLM_ALIASES = {"vllm"}
SGLANG_ALIASES = {"sglang"}
REMOTE_ALIASES = {
    "remote",
    "openai",
    "openai-compat",
    "openai-compatible",
    "lan",
} | OLLAMA_ALIASES | LMSTUDIO_ALIASES | VLLM_ALIASES | SGLANG_ALIASES

DEFAULT_PORTS = {
    "llama.cpp": 8088,
    "ollama": 11434,
    "lmstudio": 1234,
    "vllm": 8000,
    "sglang": 30000,
    "remote": 8088,
}

STOCK_PORTS = set(DEFAULT_PORTS.values())

PROBE_PATHS = ("/health", "/v1/models", "/models", "/api/tags")
# Live n_ctx lives here — not on the OpenAI /v1/models name listing.
CONTEXT_PROBE_PATHS = ("/props", "/api/v1/models", "/api/v0/models")


def _message_text(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content)


def normalize_chat_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Merge all system turns to the front for Qwen 3.5 jinja chat templates.

    History compaction injects extra system blocks after the first user turn.
    llama.cpp with --jinja rejects that ordering with:
    "Jinja Exception: System message must be at the beginning."
    """
    if not messages:
        return messages
    system_parts: list[str] = []
    ordered: list[ChatMessage] = []
    for message in messages:
        if message.role == "system":
            text = _message_text(message.content).strip()
            if text:
                system_parts.append(text)
            continue
        ordered.append(message)
    if not system_parts:
        return messages
    merged = ChatMessage(role="system", content="\n\n".join(system_parts))
    return [merged, *ordered]


def is_inference_template_error(exc: BaseException) -> bool:
    """llama.cpp --jinja crashes that must not wipe a task that already used tools."""
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "jinja",
            "callexpression",
            "prompt template",
            "system message must be at the beginning",
            "no user query",
        )
    )


def inference_headers(api_key: str | None) -> dict[str, str]:
    key = (api_key or "").strip()
    if not key:
        return {}
    return {"Authorization": f"Bearer {key}"}


def parse_models_payload(path: str, payload: Any) -> list[str]:
    names: list[str] = []
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id"):
                    names.append(str(item["id"]))
        models = payload.get("models")
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("model") or item.get("id")
                    if name:
                        names.append(str(name))
                elif isinstance(item, str):
                    names.append(item)
        if payload.get("object") == "list" and not names and isinstance(payload.get("data"), list):
            pass
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def resolve_advertised_model(hint: str, advertised: list[str]) -> str:
    """Resolve a runtime catalog hint to the model identifier an endpoint exposes."""
    cleaned_hint = (hint or "").strip()
    names = [str(item).strip() for item in advertised if str(item).strip()]
    if not names:
        return cleaned_hint
    if len(names) == 1:
        return names[0]
    if not cleaned_hint:
        return names[0]
    lower_hint = cleaned_hint.lower()
    for name in names:
        if name.lower() == lower_hint:
            return name
    stem_hint = Path(cleaned_hint).stem.lower()
    for name in names:
        lower_name = name.lower()
        if lower_hint in lower_name or lower_name in lower_hint:
            return name
        if stem_hint and (stem_hint in lower_name or Path(name).stem.lower() in stem_hint):
            return name
    return cleaned_hint


async def probe_remote_server(
    host: str,
    port: int,
    api_key: str = "",
    timeout: float = 8.0,
    retry: bool = False,
) -> dict[str, Any]:
    """Health-check an OpenAI-compatible (or Ollama) server and list advertised models.

    llama.cpp answers `/health`. LM Studio / vLLM / SGLang answer `/v1/models`.
    Ollama answers `/api/tags` and also `/v1/models` on recent builds.
    """
    base = f"http://{host}:{port}"
    headers = inference_headers(api_key)
    health_path = None
    models: list[str] = []
    payloads: list[Any] = []
    last_error = ""
    deadline = time.time() + timeout
    n_ctx = 0
    loaded_model_contexts: dict[str, int] = {}
    loaded_model_contexts_error = ""
    async with httpx.AsyncClient(timeout=2, headers=headers) as client:
        while True:
            for path in PROBE_PATHS:
                try:
                    response = await client.get(base + path)
                except Exception as exc:
                    last_error = str(exc)
                    continue
                if not response.is_success:
                    last_error = f"{path} returned {response.status_code}"
                    continue
                if health_path is None:
                    health_path = path
                if path in {"/v1/models", "/models", "/api/tags"}:
                    try:
                        body = response.json()
                        payloads.append(body)
                        models = parse_models_payload(path, body) or models
                    except Exception:
                        pass
                if health_path == "/health" and not models:
                    continue
                if health_path:
                    break
            if health_path or not retry or time.time() >= deadline:
                break
            await asyncio.sleep(0.4)
        if health_path:
            n_ctx = await _probe_loaded_n_ctx(client, base, payloads)
            try:
                response = await client.get(base + "/api/ps")
                response.raise_for_status()
                for row in response.json().get("models", []):
                    name = str(row.get("name") or row.get("model") or "")
                    context = row.get("context_length")
                    if name and isinstance(context, int) and context > 0:
                        loaded_model_contexts[name] = context
            except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
                # Non-Ollama servers have no /api/ps; the generic n_ctx is used for every model then.
                loaded_model_contexts_error = f"/api/ps unavailable: {exc}"[:300]
                log.debug("%s %s; per-model contexts unknown, using n_ctx", base, loaded_model_contexts_error)
    return {
        "ok": health_path is not None,
        "host": host,
        "port": port,
        "base_url": f"{base}/v1",
        "health_path": health_path,
        "models": models,
        "n_ctx": n_ctx,
        "loaded_model_contexts": loaded_model_contexts,
        "loaded_model_contexts_error": loaded_model_contexts_error,
        "error": "" if health_path else (last_error or "no health endpoint answered"),
    }


async def _probe_loaded_n_ctx(client: httpx.AsyncClient, base: str, payloads: list[Any]) -> int:
    """Best-effort live window from llama.cpp /props or LM Studio catalog JSON."""
    from .context_window import extract_loaded_n_ctx

    for payload in payloads:
        found = extract_loaded_n_ctx(payload)
        if found:
            return found
    for path in CONTEXT_PROBE_PATHS:
        try:
            response = await client.get(base + path)
        except Exception:
            continue
        if response.status_code >= 400:
            continue
        try:
            found = extract_loaded_n_ctx(response.json())
        except Exception:
            continue
        if found:
            return found
    return 0


async def wait_for_health(url: str, timeout: float, process: Any | None = None) -> bool:
    deadline = time.time() + timeout
    async with httpx.AsyncClient(timeout=3) as client:
        while time.time() < deadline:
            if process is not None and process.returncode is not None:
                return False
            try:
                response = await client.get(url)
                if response.status_code < 500:
                    return True
            except Exception:
                await asyncio.sleep(1.2)
                continue
            await asyncio.sleep(0.8)
    return False


class InferenceBackend:
    """A way to make an OpenAI-compatible endpoint available.

    Chat always goes through `ModelProvider`. A backend only decides whether
    Jarvis has to bring the server up itself and how.
    """

    name = "abstract"
    manages_process = False
    requires_local_files = False

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.last_probe: dict[str, Any] = {}

    @property
    def pid(self) -> int | None:
        return None

    def health_url(self) -> str:
        host = getattr(self, "host_override", None) or self.settings.inference.host
        port = getattr(self, "port_override", None) or self.settings.inference.port
        return f"http://{host}:{port}/health"

    def missing_requirements(self, profile: ModelProfile) -> list[str]:
        return []

    async def start(
        self,
        profile: ModelProfile,
        timeout: float = 300,
        vision: bool = False,
        **kwargs: Any,
    ) -> bool:
        """Attach to an already-running OpenAI-compatible server.

        Process-owning backends (llama.cpp) override this to spawn ``llama-server``.
        """
        del profile, vision, kwargs
        self.last_probe = await probe_remote_server(
            self.settings.inference.host,
            self.settings.inference.port,
            self.settings.inference.api_key,
            timeout=timeout,
            retry=True,
        )
        return bool(self.last_probe.get("ok"))

    async def stop(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        payload = {"backend": self.name, "manages_process": self.manages_process}
        if self.last_probe:
            payload["probe"] = {
                "ok": self.last_probe.get("ok"),
                "health_path": self.last_probe.get("health_path"),
                "models": self.last_probe.get("models") or [],
            }
        return payload


class LlamaCppBackend(InferenceBackend):
    """Local llama.cpp `llama-server`, started and supervised by Jarvis."""

    name = "llama.cpp"
    manages_process = True
    requires_local_files = True

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(settings)
        self._process: asyncio.subprocess.Process | None = None
        self._log_handle = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    def owns_running_pid(self, pid: int) -> bool:
        process = self._process
        return process is not None and process.pid == pid and process.returncode is None

    def server_path(self) -> Path:
        exe = "llama-server.exe" if os.name == "nt" else "llama-server"
        candidate = runtime_dir() / exe
        if candidate.exists():
            return candidate
        return runtime_dir() / "llama-server.exe"

    def model_path(self, profile: ModelProfile) -> Path:
        return profile_gguf(profile)

    def missing_requirements(self, profile: ModelProfile) -> list[str]:
        missing = []
        model = self.model_path(profile)
        if not model.exists():
            missing.append(
                f"{profile.label} weights are missing at {model}. "
                f"Install {profile.filename} (or run Jarvis Setup) and try this slot again."
            )
        if not self.server_path().exists():
            missing.append(f"llama-server missing at {self.server_path()}")
        return missing

    def build_args(
        self,
        profile: ModelProfile,
        *,
        context_size: int | None = None,
        vision: bool = False,
        port: int | None = None,
        host: str | None = None,
        reasoning: bool | None = None,
        parallel: int | None = None,
        n_gpu_layers: int | None = None,
        keep: int | None = None,
        prompt_cache: bool | None = None,
    ) -> list[str]:
        hardware = detect_hardware()
        inference = self.settings.inference
        # Attach mmproj only for this start. Idle/text loads pass vision=False.
        projector = resolve_mmproj(profile) if vision else None
        threads = inference.threads or hardware.cpu_cores
        ctx = int(context_size or profile.context_size or inference.context_size)
        think = profile.thinking if reasoning is None else bool(reasoning)
        args = [
            str(self.server_path()),
            "--model",
            str(self.model_path(profile)),
            "--alias",
            profile.alias,
            "--host",
            host or inference.host,
            "--port",
            str(inference.port if port is None else int(port)),
            "--ctx-size",
            str(ctx),
            "--keep",
            str(0 if keep is None else int(keep)),
            "--flash-attn",
            inference.flash_attn,
            "--jinja",
            "--reasoning-format",
            "deepseek",
            "--reasoning",
            "on" if think else "off",
            "--cache-type-k",
            inference.cache_type_k,
            "--cache-type-v",
            inference.cache_type_v,
            "--threads",
            str(threads),
            "--temp",
            str(profile.temperature),
            "--top-p",
            str(profile.top_p),
            "--top-k",
            str(profile.top_k),
            "--min-p",
            "0",
            "--prio",
            "3",
            "--metrics",
        ]
        if parallel is not None and int(parallel) > 0:
            args.extend(["--parallel", str(int(parallel))])
        # Prompt KV reuse is on in current llama-server builds. Only the off
        # switch is explicit, so the worker command line stays unchanged.
        if prompt_cache is False:
            args.append("--no-cache-prompt")
        if n_gpu_layers is not None:
            # Explicit layer count (0 = CPU / SSD, no VRAM). Do not also pass
            # --fit: fit can still park layers on the GPU or steal worker RAM.
            args.extend(["--n-gpu-layers", str(int(n_gpu_layers))])
        elif inference.fit:
            from .ram_policy import effective_fit_target_mib

            fit_target = effective_fit_target_mib(self.settings)
            args.extend(["--fit", "on", "--fit-target", str(fit_target)])
        else:
            args.extend(["--n-gpu-layers", "99"])
        # P0.5: do not reserve VRAM for the projector unless this start is a vision request.
        if vision and projector is not None:
            args.extend(["--mmproj", str(projector), "--image-min-tokens", "256"])
        return args

    async def start(
        self,
        profile: ModelProfile,
        timeout: float = 300,
        *,
        context_size: int | None = None,
        vision: bool = False,
        port: int | None = None,
        host: str | None = None,
        reasoning: bool | None = None,
        parallel: int | None = None,
        n_gpu_layers: int | None = None,
        keep: int | None = None,
        prompt_cache: bool | None = None,
        log_name: str | None = None,
    ) -> bool:
        await self.stop()
        self.host_override = host
        self.port_override = port
        log_file = logs_dir() / (log_name or "llama-server.log")
        self._log_handle = open(log_file, "ab", buffering=0)
        env = os.environ.copy()
        env["CUDA_MODULE_LOADING"] = "LAZY"
        self._process = await asyncio.create_subprocess_exec(
            *self.build_args(
                profile,
                context_size=context_size,
                vision=vision,
                port=port,
                host=host,
                reasoning=reasoning,
                parallel=parallel,
                n_gpu_layers=n_gpu_layers,
                keep=keep,
                prompt_cache=prompt_cache,
            ),
            cwd=str(runtime_dir()),
            stdout=self._log_handle,
            stderr=self._log_handle,
            env=env,
        )
        ready = await wait_for_health(self.health_url(), timeout, self._process)
        if ready:
            ctx = int(context_size or profile.context_size or self.settings.inference.context_size or 0)
            self.last_probe = {
                "ok": True,
                "health_path": "/health",
                # The managed server is launched with --alias profile.alias.
                # Reporting a hardcoded 27B alias made successful 9B hotswaps
                # look unchanged in the HUD and routed requests under the
                # wrong model id.
                "models": [profile.alias],
                "n_ctx": ctx,
            }
        return ready

    async def stop(self) -> None:
        if self._process and self._process.returncode is None:
            try:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=8)
                except TimeoutError:
                    self._process.kill()
                    await self._process.wait()
            except Exception:
                pass
        self._process = None
        if self._log_handle:
            try:
                self._log_handle.close()
            except Exception:
                pass
            self._log_handle = None


class RemoteOpenAICompatibleBackend(InferenceBackend):
    """An OpenAI-compatible server Jarvis does not own.

    Covers another PC on the LAN, a dedicated GPU box, LM Studio, Ollama,
    vLLM, or SGLang. Jarvis only checks that it answers.
    """

    name = "remote-openai-compatible"
    manages_process = False
    requires_local_files = False

    def health_url(self) -> str:
        return f"http://{self.settings.inference.host}:{self.settings.inference.port}/v1/models"


class OllamaBackend(RemoteOpenAICompatibleBackend):
    name = "ollama"

    def health_url(self) -> str:
        return f"http://{self.settings.inference.host}:{self.settings.inference.port}/api/tags"


class LMStudioBackend(RemoteOpenAICompatibleBackend):
    name = "lmstudio"


class VLLMBackend(RemoteOpenAICompatibleBackend):
    name = "vllm"


class SGLangBackend(RemoteOpenAICompatibleBackend):
    name = "sglang"


def resolve_backend(settings: AppSettings) -> InferenceBackend:
    requested = (settings.inference.backend or "llama.cpp").strip().lower()
    if requested in OLLAMA_ALIASES:
        return OllamaBackend(settings)
    if requested in LMSTUDIO_ALIASES:
        return LMStudioBackend(settings)
    if requested in VLLM_ALIASES:
        return VLLMBackend(settings)
    if requested in SGLANG_ALIASES:
        return SGLangBackend(settings)
    if requested in REMOTE_ALIASES:
        return RemoteOpenAICompatibleBackend(settings)
    if requested in LLAMA_CPP_ALIASES:
        return LlamaCppBackend(settings)
    # An unknown name with a non-local host can only mean somebody else's server.
    if settings.inference.host not in {"127.0.0.1", "localhost", "::1"}:
        return RemoteOpenAICompatibleBackend(settings)
    return LlamaCppBackend(settings)


def suggested_port(backend: str, current_port: int) -> int:
    key = (backend or "llama.cpp").strip().lower()
    if key in OLLAMA_ALIASES:
        family = "ollama"
    elif key in LMSTUDIO_ALIASES:
        family = "lmstudio"
    elif key in VLLM_ALIASES:
        family = "vllm"
    elif key in SGLANG_ALIASES:
        family = "sglang"
    elif key in REMOTE_ALIASES:
        family = "remote"
    else:
        family = "llama.cpp"
    default = DEFAULT_PORTS[family]
    if current_port in STOCK_PORTS:
        return default
    return current_port
