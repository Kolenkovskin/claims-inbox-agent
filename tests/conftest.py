from __future__ import annotations

from pathlib import Path

import pytest

from claims_inbox.desk import ClaimsDesk
from claims_inbox.llm import ReplayLLM

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Tests never reach the real API: no key, replay mode."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAIMS_LLM_MODE", "replay")


@pytest.fixture
def desk(tmp_path) -> ClaimsDesk:
    d = ClaimsDesk.from_root(ROOT, var_dir=tmp_path / "var", llm=ReplayLLM(ROOT / "fixtures" / "recorded"))
    yield d
    d.store.close()


def outbox_files(desk: ClaimsDesk) -> list[Path]:
    return sorted(desk.outbox.folder.glob("*.eml")) if desk.outbox.folder.exists() else []
