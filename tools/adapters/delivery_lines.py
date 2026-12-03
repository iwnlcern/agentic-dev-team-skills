"""Render API delivery rows without depending on a project relay path."""
from collections.abc import Mapping

from relay_engine.adt_cli import printable


def arrival_line(row: Mapping) -> str:
    relay_id = printable(row["relay_id"])
    sender = "a closed team" if row["sender"] is None else printable(row["sender"])
    subject = printable(row["subject"])
    return f"relay: {relay_id} from {sender}: {subject} — read it with adt read {relay_id}"


def overflow_line(more: int) -> str:
    return f"and {more} more — run adt connect --list"
