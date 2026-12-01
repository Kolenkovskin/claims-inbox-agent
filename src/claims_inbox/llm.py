"""Model access.

Two interchangeable implementations of the same small interface:

* `AnthropicLLM` - the real Claude API (official `anthropic` SDK, structured
  outputs validated against the Pydantic schemas). Enabled with
  CLAIMS_LLM_MODE=live.
* `ReplayLLM` - default. Returns stored model outputs from fixtures/recorded,
  validated against the *same* schemas, so the whole pipeline, the tests and
  the demo run offline and without an API key.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from .inbox import InboxMessage
from .models import DraftReply, LLMCall, TriageResult, Usage
from .prompts import DRAFT_SYSTEM, TRIAGE_SYSTEM

MODEL = "claude-opus-5-5"


class AgentError(RuntimeError):
    """The model step failed; the case goes to manual handling (fail closed)."""


class LLMConfigError(RuntimeError):
    """Credentials or permissions are wrong: stop the whole run instead of failing every case."""


class LLM(Protocol):
    def triage(self, msg: InboxMessage) -> tuple[TriageResult, LLMCall]: ...

    def draft(
        self, msg: InboxMessage, triage: TriageResult, missing: list[str]
    ) -> tuple[DraftReply, LLMCall]: ...


def render_email(msg: InboxMessage) -> str:
    return (
        "<email>\n"
        f"From: {msg.sender}\nSubject: {msg.subject}\nDate: {msg.received}\n\n"
        f"{msg.body}\n"
        "</email>"
    )


class ReplayLLM:
    """Offline mode: serves stored outputs for known message ids."""

    def __init__(self, fixtures_dir: Path):
        self.dir = Path(fixtures_dir)

    def _load(self, message_id: str) -> dict:
        path = self.dir / f"{message_id}.json"
        if not path.is_file():
            raise AgentError(f"replay: no stored model output for {message_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _call() -> LLMCall:
        # Replay costs nothing; tokens are reported as 0 rather than invented.
        return LLMCall(model=f"replay:{MODEL}", mode="replay", usage=Usage(), latency_ms=0)

    def triage(self, msg: InboxMessage) -> tuple[TriageResult, LLMCall]:
        try:
            return TriageResult.model_validate(self._load(msg.message_id)["triage"]), self._call()
        except (ValidationError, KeyError) as exc:
            raise AgentError(f"replay: stored triage for {msg.message_id} is invalid: {exc}") from exc

    def draft(self, msg, triage, missing) -> tuple[DraftReply, LLMCall]:
        try:
            return DraftReply.model_validate(self._load(msg.message_id)["draft"]), self._call()
        except (ValidationError, KeyError) as exc:
            raise AgentError(f"replay: stored draft for {msg.message_id} is invalid: {exc}") from exc


class AnthropicLLM:
    """Live mode. Costs money: only constructed when CLAIMS_LLM_MODE=live."""

    def __init__(
        self,
        model: str = MODEL,
        effort: str = "medium",
        record_dir: Path | None = None,
        client=None,
    ):
        import anthropic  # imported lazily so offline mode never needs credentials

        self._anthropic = anthropic
        # Credentials come from the environment only; `client` is for tests.
        self.client = client or anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.record_dir = record_dir

    def _parse(self, system: str, user: str, schema):
        started = time.monotonic()
        try:
            resp = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
                output_config={"effort": self.effort},
                # If the model declines on policy grounds, let the API retry on
                # its default fallback model instead of failing the case.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except (self._anthropic.AuthenticationError, self._anthropic.PermissionDeniedError) as exc:
            raise LLMConfigError(f"Claude API rejected the credentials ({exc.status_code}); stopping") from exc
        except self._anthropic.APIError as exc:
            raise AgentError(f"Claude API error: {exc}") from exc
        latency = int((time.monotonic() - started) * 1000)
        if resp.stop_reason == "refusal":
            raise AgentError("model declined the request (refusal)")
        if resp.stop_reason == "max_tokens":
            raise AgentError("model output truncated (max_tokens)")
        parsed = resp.parsed_output
        if parsed is None:
            raise AgentError("model returned no parsable output")
        call = LLMCall(
            model=resp.model,  # the model that actually answered (may be a fallback)
            mode="live",
            usage=Usage(
                input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens
            ),
            latency_ms=latency,
        )
        return parsed, call

    def _record(self, message_id: str, key: str, value) -> None:
        if not self.record_dir:
            return
        path = Path(self.record_dir) / f"{message_id}.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data[key] = json.loads(value.model_dump_json())
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def triage(self, msg: InboxMessage) -> tuple[TriageResult, LLMCall]:
        result, call = self._parse(TRIAGE_SYSTEM, render_email(msg), TriageResult)
        self._record(msg.message_id, "triage", result)
        return result, call

    def draft(self, msg, triage, missing) -> tuple[DraftReply, LLMCall]:
        user = (
            render_email(msg)
            + f"\n\nCustomer language: {triage.language}\n"
            + f"Category: {triage.category.value}\n"
            + "Information still missing (ask only for these): "
            + (", ".join(missing) if missing else "none")
        )
        result, call = self._parse(DRAFT_SYSTEM, user, DraftReply)
        self._record(msg.message_id, "draft", result)
        return result, call


def make_llm(fixtures_dir: Path) -> LLM:
    mode = os.environ.get("CLAIMS_LLM_MODE", "replay").strip().lower()
    if mode == "live":
        record = os.environ.get("CLAIMS_RECORD_DIR")
        return AnthropicLLM(record_dir=Path(record) if record else None)
    if mode == "replay":
        return ReplayLLM(fixtures_dir)
    raise ValueError(f"CLAIMS_LLM_MODE must be 'replay' or 'live', got {mode!r}")
