"""Read incoming messages. Here: .eml files in a folder; in production: Gmail / Microsoft Graph."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
from pathlib import Path

from pydantic import BaseModel


class InboxMessage(BaseModel):
    message_id: str  # stable id = file stem, e.g. "03-et-motor-claim"
    sender: str
    subject: str
    received: str
    body: str


def load_message(path: Path) -> InboxMessage:
    msg = BytesParser(policy=policy.default).parse(path.open("rb"))
    part = msg.get_body(preferencelist=("plain",))
    body = part.get_content() if part is not None else ""
    return InboxMessage(
        message_id=path.stem,
        sender=str(msg.get("From", "")),
        subject=str(msg.get("Subject", "")),
        received=str(msg.get("Date", "")),
        body=body.strip(),
    )


class Inbox:
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def list(self) -> list[InboxMessage]:
        return [load_message(p) for p in sorted(self.folder.glob("*.eml"))]

    def get(self, message_id: str) -> InboxMessage:
        path = self.folder / f"{message_id}.eml"
        if not path.is_file() or path.parent.resolve() != self.folder.resolve():
            raise KeyError(f"unknown message: {message_id}")
        return load_message(path)
