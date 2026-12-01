"""CLI smoke test: the commands a reviewer uses."""

from __future__ import annotations

import json

from claims_inbox.cli import main

from .conftest import ROOT


def test_cli_review_flow(tmp_path, capsys):
    base = ["--root", str(ROOT), "--var", str(tmp_path / "var")]
    assert main(base + ["process"]) == 0
    assert "Nothing has been sent" in capsys.readouterr().out

    assert main(base + ["send", "01-et-motor-claim", "--reviewer", "handler"]) == 2
    assert "not 'approved'" in capsys.readouterr().err

    assert main(base + ["approve", "04-et-fire-large-claim", "--reviewer", "handler"]) == 2
    assert "senior" in capsys.readouterr().err

    assert main(base + ["approve", "01-et-motor-claim", "--reviewer", "handler"]) == 0
    assert main(base + ["send", "01-et-motor-claim", "--reviewer", "handler"]) == 0
    capsys.readouterr()

    assert main(base + ["stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["sent"] == 1 and stats["send_blocked"] == 1 and stats["decisions_refused"] == 1
