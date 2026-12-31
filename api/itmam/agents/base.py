"""What every agent returns, and the optional language model behind two of them.

The model is never assumed to be working. Every call records whether Gemini answered and, if it
did not, why. A fallback to the rules therefore shows up in the server log, the AI governance
panel and `/api/ai-health`, instead of passing for an AI result.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-3.5-flash-lite"

log = logging.getLogger("itmam.ai")


@dataclass
class Proposal:
    """One agent's suggestion. `apply` names an engine command a person can approve."""

    agent: str
    case_id: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    apply: dict[str, Any] | None = None
    source: str = "rules"  # "rules" or "gemini"
    checks: list[str] = field(default_factory=list)  # guardrails that ran

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def ai_enabled() -> bool:
    """The kill switch: ITMAM_AI=off sends every agent to its rules, with no model calls."""
    return os.environ.get("ITMAM_AI", "on").lower() not in {"off", "0", "false"}


def _setting(name: str) -> str:
    """An environment variable without stray spaces or line breaks. Secrets often end in a line
    break, and one in the key or the model name would make every call fail."""
    return os.environ.get(name, "").strip()


def model_name() -> str | None:
    if not _setting("GEMINI_API_KEY") or not ai_enabled():
        return None
    return _setting("GEMINI_MODEL") or DEFAULT_MODEL


@dataclass(frozen=True)
class Answer:
    """What came back from the model: its text, or why there is none. Both are empty when the
    model was not asked, because there is no key or the kill switch is on."""

    text: str = ""
    failure: str = ""  # short and safe to show: never the key, the prompt or Google's message

    def fallback(self, used: str) -> list[str]:
        """A note for the reviewer when the rules had to stand in for the model."""
        return [f"Gemini gave no answer ({self.failure}): {used} used"] if self.failure else []


class NoAnswer(Exception):
    """Gemini replied, but with no usable text."""


class ModelHealth:
    """Whether Gemini is really answering, learned only from real calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._asked = 0
        self._answered = 0
        self._failure = ""  # why the latest call gave nothing; empty when it answered
        self._at: datetime | None = None
        self._tick = 0.0

    def record(self, answer: Answer) -> None:
        with self._lock:
            self._asked += 1
            self._answered += bool(answer.text)
            self._failure = answer.failure
            self._at, self._tick = datetime.now(UTC), time.monotonic()

    def fresh(self, seconds: float) -> bool:
        with self._lock:
            return self._at is not None and time.monotonic() - self._tick < seconds

    def report(self) -> dict[str, Any]:
        with self._lock:
            if not ai_enabled():
                state = "off"
            elif model_name() is None:
                state = "no_key"
            elif self._at is None:
                state = "untested"
            else:
                state = "failing" if self._failure else "answering"
            return {
                "state": state,
                "model": model_name(),
                "reason": self._failure if state == "failing" else "",
                "answered": self._answered,
                "asked": self._asked,
                "checked_at": self._at.isoformat(timespec="seconds") if self._at else None,
            }


HEALTH = ModelHealth()
_probe = threading.Lock()


def check_model(max_age: float = 60.0) -> dict[str, Any]:
    """Is Gemini answering right now? Asks it a one-word question, unless a real call settled the
    matter within `max_age` seconds. One probe runs at a time, so a public health page can
    neither run up calls nor pile up requests behind a slow model."""
    if model_name() and not HEALTH.fresh(max_age) and _probe.acquire(blocking=False):
        try:
            gemini("Reply with the single word: ready")
        finally:
            _probe.release()
    return HEALTH.report()


def gemini(prompt: str, timeout: float = 8.0) -> Answer:
    """Ask Gemini for text. With no answer the agent uses its rules, and `failure` says why. The
    model is configurable: GEMINI_MODEL."""
    key, model = _setting("GEMINI_API_KEY"), model_name()
    if model is None:
        return Answer()
    body = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            # No temperature: newer models ignore it, and Google says later ones will refuse it.
            # The limit is roomy because any thinking counts towards it; the guard caps the length.
            "generationConfig": {"maxOutputTokens": 1000},
        }
    ).encode()
    request = urllib.request.Request(
        f"{GEMINI_URL}/{model}:generateContent",
        data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = Answer(text=_text(json.load(response)))
    except Exception as error:  # noqa: BLE001 - any failure means "use the rules", but say why
        reason, detail = _why(error)
        answer = Answer(failure=reason)
        log.warning("Gemini gave no answer: %s (%s). %s", reason, model, detail.replace(key, "***"))
    HEALTH.record(answer)
    return answer


def _text(data: dict[str, Any]) -> str:
    """The text of a reply. A blocked, cut-off or empty reply counts as no answer."""
    blocked = data.get("promptFeedback", {}).get("blockReason")
    if blocked:
        raise NoAnswer(f"blocked: {blocked}")
    candidate = (data.get("candidates") or [{}])[0]
    finish = candidate.get("finishReason", "STOP")
    if finish != "STOP":
        raise NoAnswer(f"stopped early: {finish}")
    parts = candidate.get("content", {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise NoAnswer("empty reply")
    return text


def _why(error: Exception) -> tuple[str, str]:
    """A short reason that is safe to show anyone, and the detail for the server log."""
    if isinstance(error, NoAnswer):
        return str(error), ""
    if isinstance(error, urllib.error.HTTPError):
        status, detail = "", ""
        try:
            detail = error.read(20_000).decode("utf-8", "replace")
            info = json.loads(detail)["error"]
            status, detail = str(info.get("status") or info.get("code") or ""), str(info["message"])
        except Exception:  # noqa: BLE001 - an unreadable error page still has its HTTP code
            detail = detail[:300]
        label = status if re.fullmatch(r"[A-Za-z_]{1,40}", status) else ""
        return f"HTTP {error.code} {label}".strip(), detail
    if isinstance(getattr(error, "reason", error), TimeoutError):
        return "timed out", repr(error)
    if isinstance(error, OSError):
        return "could not be reached", repr(error)
    if isinstance(error, UnicodeEncodeError) or "header value" in str(error):
        return "the API key is malformed", ""  # Python's message repeats the key: never log it
    return "unreadable reply", type(error).__name__
