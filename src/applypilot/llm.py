"""
Unified LLM client for ApplyPilot.

Auto-detects provider from environment:
  GEMINI_API_KEY  -> Google Gemini (default: gemini-2.0-flash)
  OPENAI_API_KEY  -> OpenAI (default: gpt-4o-mini)
  LLM_URL         -> Local llama.cpp / Ollama compatible endpoint

LLM_MODEL env var overrides the model name for any provider.
"""

import logging
import os
import re
import time

import httpx

log = logging.getLogger(__name__)
# httpx logs every request at INFO, which bloats run logs to tens of MB.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Provider detection
# ---------------------------------------------------------------------------

def _detect_provider() -> tuple[str, str, str]:
    """Return (base_url, model, api_key) based on environment variables.

    Reads env at call time (not module import time) so that load_env() called
    in _bootstrap() is always visible here.
    """
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    local_url = os.environ.get("LLM_URL", "")
    model_override = os.environ.get("LLM_MODEL", "")

    if gemini_key and not local_url:
        return (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            model_override or "gemini-2.0-flash",
            gemini_key,
        )

    if openai_key and not local_url:
        return (
            "https://api.openai.com/v1",
            model_override or "gpt-4o-mini",
            openai_key,
        )

    if local_url:
        return (
            local_url.rstrip("/"),
            model_override or "local-model",
            os.environ.get("LLM_API_KEY", ""),
        )

    raise RuntimeError(
        "No LLM provider configured. "
        "Set GEMINI_API_KEY, OPENAI_API_KEY, or LLM_URL in your environment."
    )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

_MAX_RETRIES = 5
_TIMEOUT = 120  # seconds

# Base wait on first 429/503 (doubles each retry, caps at 60s).
# Gemini free tier is 15 RPM = 4s minimum between requests; 10s gives headroom.
_RATE_LIMIT_BASE_WAIT = 10


_GEMINI_COMPAT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GEMINI_NATIVE_BASE = "https://generativelanguage.googleapis.com/v1beta"
_MIN_THINKING_MAX_TOKENS = 8192
_NATIVE_THINKING_BUDGET_LOW = 1024


def _is_gemini3_or_later(model: str) -> bool:
    """True for Gemini 3.x+ models, which use thinkingLevel instead of thinkingBudget."""
    return bool(re.search(r"gemini-(?:[3-9]|\d{2,})(?:[.-]|$)", (model or "").lower()))


class TruncatedResponseError(RuntimeError):
    """Raised when the LLM stops due to max_tokens (finish_reason='length' / 'MAX_TOKENS')."""


class LLMClient:
    """Thin LLM client supporting OpenAI-compatible and native Gemini endpoints.

    For Gemini keys, starts on the OpenAI-compat layer. On a 403 (which
    happens with preview/experimental models not exposed via compat), it
    automatically switches to the native generateContent API and stays there
    for the lifetime of the process.
    """

    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self._client = httpx.Client(timeout=_TIMEOUT)
        # True once we've confirmed the native Gemini API works for this model
        self._use_native_gemini: bool = False
        self._is_gemini: bool = base_url.startswith(_GEMINI_COMPAT_BASE)
        self._is_openai: bool = base_url.startswith("https://api.openai.com")
        # Set once a model rejects the temperature parameter (OpenAI reasoning models).
        self._no_temperature: bool = False
        # Set once Gemini compat rejects reasoning_effort or native rejects thinkingConfig.
        self._no_reasoning_effort: bool = False
        self._no_thinking_config: bool = False

    # -- Native Gemini API --------------------------------------------------

    def _chat_native_gemini(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Call the native Gemini generateContent API.

        Used automatically when the OpenAI-compat endpoint returns 403,
        which happens for preview/experimental models not exposed via compat.

        Converts OpenAI-style messages to Gemini's contents/systemInstruction
        format transparently.
        """
        contents: list[dict] = []
        system_parts: list[dict] = []

        for msg in messages:
            role = msg["role"]
            text = msg.get("content", "")
            if role == "system":
                system_parts.append({"text": text})
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": text}]})
            elif role == "assistant":
                # Gemini uses "model" instead of "assistant"
                contents.append({"role": "model", "parts": [{"text": text}]})

        effective_max_tokens = max(max_tokens, _MIN_THINKING_MAX_TOKENS)
        generation_config: dict = {
            "temperature": temperature,
            "maxOutputTokens": effective_max_tokens,
        }
        if not self._no_thinking_config:
            if _is_gemini3_or_later(self.model):
                generation_config["thinkingConfig"] = {"thinkingLevel": "LOW"}
            else:
                generation_config["thinkingConfig"] = {"thinkingBudget": _NATIVE_THINKING_BUDGET_LOW}

        payload: dict = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}

        url = f"{_GEMINI_NATIVE_BASE}/models/{self.model}:generateContent"
        resp = self._client.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            params={"key": self.api_key},
        )
        if (
            resp.status_code == 400
            and not self._no_thinking_config
            and "thinkingConfig" in generation_config
        ):
            log.info(
                "Gemini native API rejected thinkingConfig for '%s' (HTTP 400); retrying without it.",
                self.model,
            )
            self._no_thinking_config = True
            return self._chat_native_gemini(messages, temperature, max_tokens)

        resp.raise_for_status()
        data = resp.json()
        candidate = data["candidates"][0]
        finish_reason = candidate.get("finishReason")
        if finish_reason == "MAX_TOKENS":
            log.warning(
                "LLM response truncated (finishReason=MAX_TOKENS) for model '%s' "
                "(requested max_tokens=%d, effective maxOutputTokens=%d).",
                self.model,
                max_tokens,
                effective_max_tokens,
            )
            raise TruncatedResponseError(
                f"LLM response truncated (finishReason=MAX_TOKENS) for model '{self.model}'"
            )
        parts = (candidate.get("content") or {}).get("parts") or []
        text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
        if text_parts:
            return "".join(text_parts)
        return parts[0].get("text", "") if parts else ""

    # -- OpenAI-compat API --------------------------------------------------

    def _chat_compat(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Call the OpenAI-compatible endpoint."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict = {"model": self.model, "messages": messages}
        if not self._no_temperature:
            payload["temperature"] = temperature
        if self._is_openai:
            # Newer OpenAI models reject max_tokens; the budget also covers reasoning tokens.
            payload["max_completion_tokens"] = max(max_tokens, _MIN_THINKING_MAX_TOKENS)
        elif self._is_gemini:
            # Gemini thinking models count thought tokens against max_tokens.
            payload["max_tokens"] = max(max_tokens, _MIN_THINKING_MAX_TOKENS)
            if not self._no_reasoning_effort:
                payload["reasoning_effort"] = "low"
        else:
            payload["max_tokens"] = max_tokens

        resp = self._client.post(
            f"{self.base_url}/chat/completions",
            json=payload,
            headers=headers,
        )

        if (
            resp.status_code == 400
            and self._is_openai
            and not self._no_temperature
            and "temperature" in resp.text
            and "unsupported" in resp.text.lower()
        ):
            log.info("Model '%s' rejects the temperature parameter; retrying without it.", self.model)
            self._no_temperature = True
            return self._chat_compat(messages, temperature, max_tokens)

        if (
            resp.status_code == 400
            and self._is_gemini
            and not self._no_reasoning_effort
            and "reasoning_effort" in payload
        ):
            log.info(
                "Gemini compat rejected reasoning_effort for '%s' (HTTP 400); retrying without it.",
                self.model,
            )
            self._no_reasoning_effort = True
            return self._chat_compat(messages, temperature, max_tokens)

        # 403 on Gemini compat = model not available on compat layer.
        # Raise a specific sentinel so chat() can switch to native API.
        if resp.status_code == 403 and self._is_gemini:
            raise _GeminiCompatForbidden(resp)

        return self._handle_compat_response(resp, max_tokens=max_tokens)

    def _handle_compat_response(self, resp: httpx.Response, max_tokens: int = 0) -> str:
        resp.raise_for_status()
        data = resp.json()
        _record_usage(data)
        choice = data["choices"][0]
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            log.warning(
                "LLM response truncated (finish_reason=length) for model '%s' "
                "(requested max_tokens=%d).",
                self.model,
                max_tokens,
            )
            raise TruncatedResponseError(
                f"LLM response truncated (finish_reason=length) for model '{self.model}'"
            )
        return choice["message"].get("content") or ""

    # -- public API ---------------------------------------------------------

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        """Send a chat completion request and return the assistant message text."""
        # Qwen3 optimization: prepend /no_think to skip chain-of-thought
        # reasoning, saving tokens on structured extraction tasks.
        if "qwen" in self.model.lower() and messages:
            first = messages[0]
            if first.get("role") == "user" and not first["content"].startswith("/no_think"):
                messages = [{"role": first["role"], "content": f"/no_think\n{first['content']}"}] + messages[1:]

        for attempt in range(_MAX_RETRIES):
            try:
                # Route to native Gemini if we've already confirmed it's needed
                if self._use_native_gemini:
                    return self._chat_native_gemini(messages, temperature, max_tokens)

                return self._chat_compat(messages, temperature, max_tokens)

            except _GeminiCompatForbidden as exc:
                # Model not available on OpenAI-compat layer — switch to native.
                log.warning(
                    "Gemini compat endpoint returned 403 for model '%s'. "
                    "Switching to native generateContent API. "
                    "(Preview/experimental models are often compat-only on native.)",
                    self.model,
                )
                self._use_native_gemini = True
                # Retry immediately with native — don't count as a rate-limit wait
                try:
                    return self._chat_native_gemini(messages, temperature, max_tokens)
                except httpx.HTTPStatusError as native_exc:
                    raise RuntimeError(
                        f"Both Gemini endpoints failed. Compat: 403 Forbidden. "
                        f"Native: {native_exc.response.status_code} — "
                        f"{native_exc.response.text[:200]}"
                    ) from native_exc

            except httpx.HTTPStatusError as exc:
                resp = exc.response
                if resp.status_code in (429, 503) and attempt < _MAX_RETRIES - 1:
                    # Respect Retry-After header if provided (Gemini sends this).
                    retry_after = (
                        resp.headers.get("Retry-After")
                        or resp.headers.get("X-RateLimit-Reset-Requests")
                    )
                    if retry_after:
                        try:
                            wait = float(retry_after)
                        except (ValueError, TypeError):
                            wait = _RATE_LIMIT_BASE_WAIT * (2 ** attempt)
                    else:
                        wait = min(_RATE_LIMIT_BASE_WAIT * (2 ** attempt), 60)

                    log.warning(
                        "LLM rate limited (HTTP %s). Waiting %ds before retry %d/%d. "
                        "Tip: Gemini free tier = 15 RPM. Consider a paid account "
                        "or switching to a local model.",
                        resp.status_code, wait, attempt + 1, _MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

            except httpx.TimeoutException:
                if attempt < _MAX_RETRIES - 1:
                    wait = min(_RATE_LIMIT_BASE_WAIT * (2 ** attempt), 60)
                    log.warning(
                        "LLM request timed out, retrying in %ds (attempt %d/%d)",
                        wait, attempt + 1, _MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

        raise RuntimeError("LLM request failed after all retries")

    def ask(self, prompt: str, **kwargs) -> str:
        """Convenience: single user prompt -> assistant response."""
        return self.chat([{"role": "user", "content": prompt}], **kwargs)

    def close(self) -> None:
        self._client.close()


def _record_usage(data: dict) -> None:
    """Append one line per LLM call to logs/llm_usage.jsonl (tokens per pipeline stage)."""
    try:
        import json, sys
        from datetime import datetime, timezone
        from applypilot.config import LOG_DIR
        usage = data.get("usage") or {}
        stage = "other"
        f = sys._getframe(1)
        while f is not None:
            mod = f.f_globals.get("__name__", "")
            if mod.startswith("applypilot.") and not mod.startswith("applypilot.llm"):
                stage = mod.rsplit(".", 1)[-1]
                fn = f.f_code.co_name
                if "judge" in fn:
                    stage = "judge"
                break
            f = f.f_back
        details = usage.get("completion_tokens_details") or {}
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        row = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": data.get("model"), "stage": stage,
            "input": usage.get("prompt_tokens", 0), "cached_input": cached,
            "output": usage.get("completion_tokens", 0),
            "reasoning": details.get("reasoning_tokens", 0),
        }
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "llm_usage.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:
        pass  # usage logging must never break a run


class _GeminiCompatForbidden(Exception):
    """Sentinel: Gemini OpenAI-compat returned 403. Switch to native API."""
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"Gemini compat 403: {response.text[:200]}")


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_instance: LLMClient | None = None


def get_client() -> LLMClient:
    """Return (or create) the module-level LLMClient singleton."""
    global _instance
    if _instance is None:
        base_url, model, api_key = _detect_provider()
        log.info("LLM provider: %s  model: %s", base_url, model)
        _instance = LLMClient(base_url, model, api_key)
    return _instance
