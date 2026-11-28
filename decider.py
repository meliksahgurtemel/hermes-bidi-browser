"""Client for local "System 1" decision models over the ``/v1/systemone`` API.

Decision models (Liquid d1-2B, Perplexity pplx-decider-flash, ...) answer several yes/no or
multiple-choice questions about a piece of state in one forward pass and return calibrated
probabilities instead of generated text. They are served by llama.cpp's ``llama-server`` or by
Ollama (0.35+).

This module is deliberately generic and standalone: it knows nothing about browsers or Hermes,
uses only the standard library, and never raises from ``decide()``. A disabled, missing or slow
decider yields ``Decision(ok=False, ...)`` and the caller carries on without it.

Request (shared by both servers)::

    {"model": "...", "state": "<text or JSON>", "images": ["<raw base64>"],
     "questions": {"cookie_banner": {"type": "noul", "instructions": "Is ...?"},
                   "page": {"type": "choice", "instructions": "...",
                            "criteria": {"ready": "...", "loading": "..."}}}}

Response::

    {"answers": {"cookie_banner": {"type": "noul", "noul": 0.97},
                 "page": {"type": "choice", "choice": "ready",
                          "probabilities": {"ready": 0.9, "loading": 0.1}, "confidence": 0.9}},
     "usage": {"input_tokens": 412, "output_tokens": 0}}
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

LLAMA = "llama"
OLLAMA = "ollama"
DEFAULT_URLS = {
    LLAMA: "http://127.0.0.1:9931/v1/systemone",  # llama-server's default port (1.0.0); launch_decider.sh pins it
    OLLAMA: "http://127.0.0.1:11434/v1/systemone",
}
# Ollama refuses image-free requests over 64 KiB; stay well under it for every backend.
MAX_REQUEST_BYTES = 60 * 1024
MAX_QUESTIONS = 64
_BACKOFF_S = 30.0  # after a connection failure, don't retry (and pay the wait) for this long


@dataclass
class DeciderConfig:
    enabled: bool = False
    backend: str = LLAMA
    url: str = ""
    model: str = ""
    keep_alive: str = "10m"
    timeout_s: float = 2.0

    @property
    def endpoint(self) -> str:
        return self.url or DEFAULT_URLS.get(self.backend, DEFAULT_URLS[LLAMA])

    @classmethod
    def from_mapping(cls, data: Optional[dict]) -> "DeciderConfig":
        data = data or {}
        cfg = cls()
        cfg.enabled = _truthy(data.get("enabled", cfg.enabled))
        backend = str(data.get("backend") or cfg.backend).strip().lower()
        cfg.backend = backend if backend in DEFAULT_URLS else LLAMA
        for key in ("url", "model", "keep_alive"):
            value = data.get(key)
            if isinstance(value, str):
                setattr(cfg, key, value.strip())
        try:
            cfg.timeout_s = max(0.1, float(data.get("timeout_s", cfg.timeout_s)))
        except (TypeError, ValueError):
            pass
        return cfg


@dataclass
class Decision:
    ok: bool
    answers: dict = field(default_factory=dict)  # name -> {"p": float} or {"choice", "probabilities"}
    ms: float = 0.0
    error: str = ""
    input_tokens: Optional[int] = None

    def p(self, name: str, default: Optional[float] = None) -> Optional[float]:
        """Probability that a yes/no (noul) question is true."""
        answer = self.answers.get(name) or {}
        return answer.get("p", default)

    def choice(self, name: str) -> tuple[Optional[str], float]:
        """(label, probability) of the most likely option of a choice question."""
        answer = self.answers.get(name) or {}
        probs = answer.get("probabilities") or {}
        if answer.get("choice") is not None:
            return answer["choice"], float(probs.get(answer["choice"], answer.get("confidence") or 0.0))
        if probs:
            label = max(probs, key=probs.get)
            return label, float(probs[label])
        return None, 0.0


def noul(instructions: str, yes: str = "", no: str = "") -> dict:
    question: dict = {"type": "noul", "instructions": instructions}
    if yes or no:
        question["criteria"] = {"true": yes or "Yes", "false": no or "No"}
    return question


def choice(instructions: str, options: dict[str, Optional[str]]) -> dict:
    return {"type": "choice", "instructions": instructions, "criteria": dict(options)}


class Decider:
    """Thread-safe; one instance per configuration. ``decide()`` never raises."""

    def __init__(self, config: DeciderConfig):
        self.config = config
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._last_error = ""

    @property
    def available(self) -> bool:
        """False when disabled or inside the post-failure backoff window (no network call)."""
        return self.config.enabled and time.monotonic() >= self._down_until

    def status(self) -> dict:
        out = {"enabled": self.config.enabled, "backend": self.config.backend,
               "endpoint": self.config.endpoint, "model": self.config.model or "(server default)"}
        if self._last_error:
            out["last_error"] = self._last_error
        if self.config.enabled and time.monotonic() < self._down_until:
            out["backing_off_s"] = round(self._down_until - time.monotonic(), 1)
        return out

    def decide(self, state: Any, questions: dict, images: Optional[list[str]] = None) -> Decision:
        if not self.config.enabled:
            return Decision(False, error="disabled")
        if time.monotonic() < self._down_until:
            return Decision(False, error=f"unavailable (backing off): {self._last_error}")
        if not questions or len(questions) > MAX_QUESTIONS:
            return Decision(False, error=f"need 1-{MAX_QUESTIONS} questions")
        body = build_request(self.config, state, questions, images)
        started = time.perf_counter()
        try:
            payload = self._post(body)
        except _Unreachable as exc:
            with self._lock:
                self._down_until = time.monotonic() + _BACKOFF_S
                self._last_error = str(exc)
            return Decision(False, ms=_ms(started), error=str(exc))
        except _BadResponse as exc:
            self._last_error = str(exc)
            return Decision(False, ms=_ms(started), error=str(exc))
        answers = parse_answers(payload, questions)
        if not answers:
            self._last_error = "response had no usable answers"
            return Decision(False, ms=_ms(started), error=self._last_error)
        self._last_error = ""
        usage = payload.get("usage") or {}
        return Decision(True, answers, _ms(started), input_tokens=usage.get("input_tokens"))

    def _post(self, body: bytes) -> dict:
        request = urllib.request.Request(self.config.endpoint, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # local server only
        try:
            with opener.open(request, timeout=self.config.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:300].decode("utf-8", "replace")
            except Exception:
                pass
            if exc.code == 404:
                raise _Unreachable(f"{self.config.endpoint} has no /v1/systemone (HTTP 404); the server "
                                   "or model may not support decision questions") from exc
            raise _BadResponse(f"HTTP {exc.code}: {detail}".strip()) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            raise _Unreachable(f"decider at {self.config.endpoint} unreachable: {reason}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise _BadResponse("decider returned non-JSON") from exc
        if not isinstance(payload, dict):
            raise _BadResponse("decider returned an unexpected shape")
        if payload.get("error"):
            raise _BadResponse(str(payload["error"])[:300])
        return payload


class _Unreachable(Exception):
    pass


class _BadResponse(Exception):
    pass


def build_request(config: DeciderConfig, state: Any, questions: dict,
                  images: Optional[list[str]] = None) -> bytes:
    """Serialize a request, shrinking ``state`` until an image-free body fits the size cap."""
    text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    base: dict = {"questions": questions}
    if config.model:
        base["model"] = config.model
    if config.backend == OLLAMA and config.keep_alive:
        base["keep_alive"] = config.keep_alive
    clean_images = [_strip_data_uri(i) for i in images or [] if i]
    if clean_images:
        base["images"] = clean_images
    while True:
        body = json.dumps({**base, "state": text}, ensure_ascii=False).encode()
        if clean_images or len(body) <= MAX_REQUEST_BYTES or len(text) < 256:
            return body
        overflow = len(body) - MAX_REQUEST_BYTES
        text = text[: max(200, len(text) - overflow - 64)] + "…"


def parse_answers(payload: dict, questions: dict) -> dict:
    """Normalize answers from either server into {"p": float} (noul) or {"choice", "probabilities"}."""
    raw = payload.get("answers")
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for name, question in questions.items():
        answer = raw.get(name)
        if not isinstance(answer, dict):
            continue
        kind = question.get("type")
        if kind == "noul":
            p = answer.get("noul", answer.get("probability"))
            if p is None:
                probs = answer.get("probabilities") or {}
                p = probs.get("true", probs.get("yes"))
            if isinstance(p, (int, float)) and 0.0 <= float(p) <= 1.0:
                out[name] = {"p": float(p)}
        elif kind in ("choice", "score"):
            probs = {str(k): float(v) for k, v in (answer.get("probabilities") or {}).items()
                     if isinstance(v, (int, float))}
            label = answer.get("choice")
            if label is None and probs:
                label = max(probs, key=probs.get)
            if label is not None:
                out[name] = {"choice": str(label), "probabilities": probs,
                             "confidence": answer.get("confidence")}
    return out


def _strip_data_uri(image: str) -> str:
    return image.split(",", 1)[1] if image.startswith("data:") and "," in image else image


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
