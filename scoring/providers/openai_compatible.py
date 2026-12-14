"""OpenAI-compatible chat-completions scorer (stdlib only)."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from scoring.base import ScoringError, extract_json_object
from scoring.rubric import DEFAULT_MAX_BODY_CHARS, SYSTEM_PROMPT, build_user_prompt

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_API_KEY_ENV = "CRUMB_SCORER_API_KEY"


class OpenAICompatibleScorer:
    """Works with OpenAI, OpenRouter, Groq, Together, Ollama, vLLM, and the
    OpenAI-compatibility endpoints of Anthropic and Gemini."""

    provider = "openai_compatible"

    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 60,
        max_body_chars: int = DEFAULT_MAX_BODY_CHARS,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        json_mode: bool = True,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("The openai_compatible scorer requires a model name")
        api_key = os.environ.get(api_key_env)
        if not api_key:
            raise ValueError(
                f"{api_key_env} is required when the openai_compatible scorer is enabled"
            )
        self.model = model.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = int(timeout_seconds)
        self.max_body_chars = int(max_body_chars)
        self.api_key = api_key
        self.json_mode = bool(json_mode)

    def check(self) -> None:
        """Verify endpoint reachability and credentials without spending tokens."""
        request = urllib.request.Request(
            f"{self.base_url}/models",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "crumb-radar",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=min(self.timeout_seconds, 15)
            ) as response:
                response.read(1)
        except urllib.error.HTTPError as exc:
            # Not every OpenAI-compatible gateway exposes /models.
            if exc.code in (404, 405):
                return
            if exc.code in (401, 403):
                raise ScoringError(
                    f"Scoring credentials were rejected by {self.base_url} "
                    f"(HTTP {exc.code})"
                ) from exc
            raise ScoringError(
                f"Scoring endpoint preflight failed: HTTP {exc.code} from {self.base_url}"
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ScoringError(f"Scoring endpoint is unreachable: {exc}") from exc

    def score(self, issue: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": build_user_prompt(issue, self.max_body_chars),
                },
            ],
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        content = self._request(payload)
        return extract_json_object(content)

    def _request(self, payload: dict[str, Any]) -> str:
        try:
            body = self._post(payload)
        except urllib.error.HTTPError as exc:
            # Some compatibility layers reject response_format; retry once without it.
            if exc.code == 400 and "response_format" in payload:
                fallback = {k: v for k, v in payload.items() if k != "response_format"}
                try:
                    body = self._post(fallback)
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as retry_exc:
                    raise ScoringError(f"Scoring request failed: {retry_exc}") from retry_exc
            else:
                raise ScoringError(f"Scoring request failed: {exc}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ScoringError(f"Scoring request failed: {exc}") from exc

        try:
            data = json.loads(body)
        except ValueError as exc:
            raise ScoringError(f"Scoring endpoint returned invalid JSON: {exc}") from exc

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ScoringError(
                f"Scoring response is missing choices[0].message.content: {data!r}"
            ) from exc
        if not isinstance(content, str):
            raise ScoringError("Scoring response content must be a string")
        return content

    def _post(self, payload: dict[str, Any]) -> str:
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "crumb-radar",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
            return response.read().decode("utf-8", errors="replace")
