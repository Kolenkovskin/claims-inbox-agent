"""Command-line interface for the human reviewer (and for running the agent pass)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import textwrap
from pathlib import Path

from .desk import ClaimsDesk, DecisionRefused
from .evaluate import format_report, load_expected, run_eval
from .llm import AnthropicLLM, LLMConfigError
from .models import Status
from .outbox import SendBlocked
from .stats import compute


def _root(args) -> Path:
    return Path(args.root or os.environ.get("CLAIMS_ROOT") or Path.cwd()).resolve()


def _desk(args) -> ClaimsDesk:
    root = _root(args)
    if not (root / "config" / "policy.toml").is_file():
        sys.exit(f"error: {root} is not a claims-inbox-agent checkout (use --root)")
    return ClaimsDesk.from_root(root, var_dir=Path(args.var) if args.var else None)


def _print_case(desk: ClaimsDesk, case_id: str) -> None:
    case = desk.store.get(case_id)
    msg = desk.inbox.get(case_id)
    print(f"== {case_id}  [{case.status.value if case else 'new'}]")
    print(f"From: {msg.sender}\nSubject: {msg.subject}\n")
    print(textwrap.indent(msg.body, "  > ", lambda line: True))
    if not case or not case.triage:
        return
    t = case.triage
    print(f"\nAgent: {t.category.value} | lang={t.language} | confidence={t.confidence:.2f}")
    print(f"Summary: {t.summary}")
    fields = {k: v for k, v in t.fields.model_dump(mode='json').items() if v is not None}
    print("Fields: " + json.dumps(fields, ensure_ascii=False))
    if case.missing:
        print("Missing: " + "; ".join(case.missing))
    if t.risk_flags:
        print("Risk flags: " + ", ".join(t.risk_flags))
    print(f"Route: {case.route.value if case.route else '-'}"
          + (f"  ({'; '.join(case.reasons)})" if case.reasons else ""))
    if case.draft_body:
        print(f"\n--- agent draft ---\nSubject: {case.draft_subject}\n\n{case.draft_body}\n-------------------")
    if case.final_body and case.decision == "edited":
        print(f"\n--- human-edited text ---\n{case.final_body}\n-------------------------")
    if case.error:
        print(f"Error: {case.error}")


def cmd_inbox(desk, args):
    for msg in desk.inbox.list():
        case = desk.store.get(msg.message_id)
        status = case.status.value if case else "new"
        print(f"{msg.message_id:32} {status:18} {msg.subject[:60]}")


def cmd_process(desk, args):
    cases = [desk.process(args.id)] if args.id else desk.process_inbox()
    for c in cases:
        cat = c.triage.category.value if c.triage else "-"
        route = c.route.value if c.route else "-"
        print(f"{c.case_id:32} {c.status.value:18} {cat:16} {route}")
    print("\nNothing has been sent. Review with: claims-inbox review --reviewer <name>")


def cmd_queue(desk, args):
    cases = desk.store.list(Status.AWAITING_APPROVAL)
    if not cases:
        print("No cases awaiting approval.")
    for c in cases:
        print(f"{c.case_id:32} {c.route.value:11} {'; '.join(c.reasons)}")


def cmd_show(desk, args):
    _print_case(desk, args.id)


def _read_body(args) -> str:
    if args.file:
        return Path(args.file).read_text(encoding="utf-8")
    if args.body:
        return args.body
    sys.exit("error: give --body or --file")


def cmd_approve(desk, args):
    desk.approve(args.id, args.reviewer)
    print(f"{args.id}: approved by {args.reviewer}. Send with: claims-inbox send {args.id} --reviewer {args.reviewer}")


def cmd_edit(desk, args):
    desk.edit(args.id, args.reviewer, _read_body(args), subject=args.subject)
    print(f"{args.id}: edited and approved by {args.reviewer}.")


def cmd_reject(desk, args):
    desk.reject(args.id, args.reviewer, args.reason)
    print(f"{args.id}: rejected by {args.reviewer}.")


def cmd_send(desk, args):
    ids = [c.case_id for c in desk.store.list(Status.APPROVED)] if args.all_approved else [args.id]
    if not ids or ids == [None]:
        sys.exit("error: give a case id or --all-approved")
    for case_id in ids:
        path = desk.send(case_id, triggered_by=args.reviewer)
        print(f"{case_id}: sent -> {path}")


def cmd_review(desk, args):
    cases = desk.store.list(Status.AWAITING_APPROVAL)
    if not cases:
        print("No cases awaiting approval.")
        return
    for case in cases:
        _print_case(desk, case.case_id)
        while True:
            choice = input("\n[a]pprove  [e]dit  [r]eject  [s]kip  [q]uit > ").strip().lower()
            try:
                if choice == "a":
                    desk.approve(case.case_id, args.reviewer)
                    desk.send(case.case_id, triggered_by=args.reviewer)
                    print("approved and sent")
                elif choice == "e":
                    print("Type the reply. End with a line containing only '.'")
                    lines = []
                    while (line := input()) != ".":
                        lines.append(line)
                    desk.edit(case.case_id, args.reviewer, "\n".join(lines))
                    desk.send(case.case_id, triggered_by=args.reviewer)
                    print("edited, approved and sent")
                elif choice == "r":
                    desk.reject(case.case_id, args.reviewer, input("reason: ").strip() or "rejected")
                    print("rejected")
                elif choice == "q":
                    return
                elif choice != "s":
                    continue
                break
            except (DecisionRefused, SendBlocked) as exc:
                print(f"refused: {exc}")
        print()


def cmd_audit(desk, args):
    for rec in desk.audit.read(case_id=args.id, limit=args.limit):
        print(json.dumps(rec, ensure_ascii=False))


def cmd_stats(desk, args):
    data = compute(desk.store, desk.audit, len(desk.inbox.list()))
    if args.json:
        print(json.dumps(data, indent=2))
        return
    width = max(len(k) for k in data)
    for key, value in data.items():
        if isinstance(value, float):
            value = f"{value:.1%}" if key.endswith("_rate") else value
        elif isinstance(value, dict):
            value = ", ".join(f"{k}={v}" for k, v in value.items()) or "-"
        print(f"{key:<{width}}  {value if value is not None else '-'}")


def cmd_eval(desk, args):
    live = isinstance(desk.llm, AnthropicLLM)
    if live and not args.allow_live:
        print("refused: CLAIMS_LLM_MODE=live would call the paid API; add --allow-live to confirm", file=sys.stderr)
        return 2
    expected = load_expected(_root(args) / "samples" / "expected.json")
    if live and args.max_usd is None:
        print("refused: a live eval needs --max-usd (cost ceiling)", file=sys.stderr)
        return 2
    report = run_eval(desk.inbox, desk.llm, desk.policy, expected, max_usd=args.max_usd)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json
          else format_report(report, "live" if live else "replay"))
    if args.fail_under is not None:
        acc = report["route_accuracy"] or 0.0
        if acc < args.fail_under or report["missed_escalations"] or report["errors"]:
            return 1
    return 0


def cmd_reset(desk, args):
    var = desk.audit.path.parent
    desk.store.close()
    for path in [var / "claims.db", var / "audit.jsonl", *sorted((var / "outbox").glob("*.eml"))]:
        if path.exists():
            path.unlink()
    print(f"cleared runtime state in {var}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claims-inbox", description=__doc__)
    p.add_argument("--root", help="project checkout (default: $CLAIMS_ROOT or current dir)")
    p.add_argument("--var", help="runtime state dir (default: <root>/var)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("inbox", help="list inbound messages").set_defaults(fn=cmd_inbox)
    s = sub.add_parser("process", help="agent pass: triage + draft + request approval")
    s.add_argument("--id")
    s.set_defaults(fn=cmd_process)
    sub.add_parser("queue", help="cases awaiting a human").set_defaults(fn=cmd_queue)
    s = sub.add_parser("show", help="show one case")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    def human(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("id", nargs="?" if name == "send" else None)
        s.add_argument("--reviewer", required=True)
        s.set_defaults(fn=fn)
        return s

    human("approve", cmd_approve, "approve the agent draft unchanged")
    s = human("edit", cmd_edit, "replace the draft with your text and approve it")
    s.add_argument("--body")
    s.add_argument("--file")
    s.add_argument("--subject")
    s = human("reject", cmd_reject, "reject: nothing will be sent")
    s.add_argument("--reason", required=True)
    s = human("send", cmd_send, "send an approved case")
    s.add_argument("--all-approved", action="store_true")
    s = sub.add_parser("review", help="interactive review of the queue")
    s.add_argument("--reviewer", required=True)
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("audit", help="print audit records (JSONL)")
    s.add_argument("--id")
    s.add_argument("--limit", type=int)
    s.set_defaults(fn=cmd_audit)
    s = sub.add_parser("stats", help="monitoring numbers")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_stats)
    s = sub.add_parser("eval", help="compare triage + routing with samples/expected.json")
    s.add_argument("--json", action="store_true")
    s.add_argument("--fail-under", type=float, help="exit 1 if route accuracy is lower, or any escalation is missed")
    s.add_argument("--allow-live", action="store_true", help="permit a paid run when CLAIMS_LLM_MODE=live")
    s.add_argument("--max-usd", type=float, help="cost ceiling for a live run; stops before crossing it")
    s.add_argument("--out", help="also write the JSON report to this file")
    s.set_defaults(fn=cmd_eval)
    sub.add_parser("reset", help="delete runtime state (cases, audit, outbox)").set_defaults(fn=cmd_reset)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    desk = _desk(args)
    try:
        rc = args.fn(desk, args)
        if rc:
            return rc
    except (DecisionRefused, SendBlocked) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
