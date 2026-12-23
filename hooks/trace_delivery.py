"""Durable cloud delivery handoff for verified, removed CT6 worktrees.

No extraction, implicit upload or second copy of the event journal. An atomic
ticket references the verified local snapshot and holds that run's independent
receipts. Explicit export in the primary checkout consumes eligible tickets.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import tarfile
import uuid
import zlib
from pathlib import Path
from typing import Any, Iterator

if __package__:
    from . import decision_trace as trace
else:
    import decision_trace as trace


QUEUE = "worktree-delivery"
SCHEMA = "decision-trace-handoff/v1"
TICKET = re.compile(r"[a-f0-9]{32}\.json")
ARCHIVE = re.compile(r"worktree-[0-9]+T[0-9]+Z-[a-f0-9]{32}\.tar\.gz")
IDENTITY = ".delivery-id"


def prepare(state: trace._Directory, traces: trace._Directory) -> dict[str, Any] | None:
    """Called under source export and writer locks, before archive capture."""
    policy = trace._config(state)
    keys = []
    if policy["enabled"] and policy["cloud"].get("enabled") and os.getenv("CT6_TRACE_DISABLED") != "1":
        keys = [trace._destination_key(item) for item in policy["cloud"].get("destinations", [])
                if item.get("enabled", True) is True]
    # A failed cleanup that is retried after an opt-out must invalidate the
    # previous pending handoff. Never re-enable archived runs retroactively.
    if traces._stat(IDENTITY) is None:
        if not keys:
            return None
        traces.atomic(IDENTITY, uuid.uuid4().hex.encode("ascii"))
    ident = traces.read(IDENTITY, 32).decode("ascii")
    if not TICKET.fullmatch(ident + ".json"):
        raise trace.TraceError("invalid worktree delivery identity")
    checkpoint = trace._load_export_state(traces)
    return {"schema": SCHEMA, "id": ident, "workspace": str(state.path.parent),
            "keys": keys, "checkpoint": checkpoint}


def save(queue: trace._Directory, ticket: dict[str, Any]) -> None:
    raw = trace._json_bytes(ticket)
    if len(raw) > trace.MAX_STATE_BYTES:
        raise trace.TraceError("worktree delivery checkpoint reached capacity")
    queue.atomic(ticket["id"] + ".json", raw)


def finish(queue: trace._Directory, ticket: dict[str, Any], key: str) -> None:
    """Maintain final receipts separately from the immutable pre-export archive."""
    ticket["keys"].remove(key)
    if ticket["keys"]:
        save(queue, ticket)
        return
    # On a crash before unlink, the pending ticket still contains all confirmed
    # ids. Reprocessing the final checkpoint cannot replay those events.
    queue.atomic(ticket["id"] + ".receipt", trace._json_bytes(ticket))
    queue.unlink(ticket["id"] + ".json")
    if queue.fd is not None:
        os.fsync(queue.fd)


def publish(main: trace._Directory, ticket: dict[str, Any] | None, archive: str, checksum: str) -> None:
    """Publish before deletion, under the main writer lock. Retries replace one ticket."""
    if ticket is None:
        return
    with main.child(QUEUE, create=True) as queue:
        name = ticket["id"] + ".json"
        if queue._stat(ticket["id"] + ".receipt"):
            raise trace.TraceError("completed worktree delivery identity cannot be reused")
        if queue._stat(name):
            old = _read(queue, name)
            if old["workspace"] != ticket["workspace"]:
                raise trace.TraceError("worktree delivery identity collision")
        if not ticket["keys"]:
            if queue._stat(name):
                queue.unlink(name)
                if queue.fd is not None:
                    os.fsync(queue.fd)
            return
        ticket.update(archive=archive, sha256=checksum)
        save(queue, ticket)


def _read(queue: trace._Directory, name: str) -> dict[str, Any]:
    value = json.loads(queue.read(name))
    if (not TICKET.fullmatch(name) or not isinstance(value, dict)
            or value.get("schema") != SCHEMA or value.get("id") != name[:-5]
            or not isinstance(value.get("workspace"), str) or not Path(value["workspace"]).is_absolute()
            or not ARCHIVE.fullmatch(str(value.get("archive")))
            or not re.fullmatch("[a-f0-9]{64}", str(value.get("sha256")))
            or not isinstance(value.get("keys"), list) or not value["keys"]
            or not all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}:[a-f0-9]{16}", key)
                       for key in value["keys"])
            or len(set(value["keys"])) != len(value["keys"])):
        raise trace.TraceError("invalid worktree delivery handoff")
    trace._validate_export_state(value.get("checkpoint"))
    return value


def tickets(main: trace._Directory, unreadable: set[str]) -> Iterator[tuple[trace._Directory, dict[str, Any]]]:
    """Export mutex excludes other consumers. Read each pointer under the writer lock.

    If Git removal failed the active checkout still owns delivery. Comparing
    spool identities lets a new run reuse a checkout path without starving a
    previously archived queue. Never consult the old checkout's configuration.
    """
    if main._stat(QUEUE) is None:
        return
    with main.child(QUEUE) as queue:
        for name in sorted(queue.names()):
            if not name.endswith(".json"):
                continue
            try:
                with trace._mutex(main):
                    if not queue._stat(name):
                        continue
                    ticket = _read(queue, name)
                    try:
                        with trace._store(ticket["workspace"]) as (_, source):
                            if source.read(IDENTITY, 32).decode("ascii") == ticket["id"]:
                                continue
                    except FileNotFoundError:
                        pass
            except (OSError, ValueError, RecursionError):
                unreadable.add(name)
                continue
            yield queue, ticket


def count(main: trace._Directory) -> int:
    if main._stat(QUEUE) is None:
        return 0
    with main.child(QUEUE) as queue:
        return sum(name.endswith(".json") for name in queue.names())


class SnapshotError(RuntimeError):
    """A single damaged snapshot must not block unrelated journals."""


def scan(main: trace._Directory, ticket: dict[str, Any], limit: int,
         skip_ids: set[str]) -> dict[str, Any]:
    try:
        return _scan(main, ticket, limit, skip_ids)
    except (OSError, tarfile.TarError, EOFError, ValueError, zlib.error) as exc:
        raise SnapshotError("worktree delivery snapshot is unreadable") from exc


def _scan(main: trace._Directory, ticket: dict[str, Any], limit: int,
         skip_ids: set[str]) -> dict[str, Any]:
    """Verify archive identity, then read only regular JSONL segments, never evidence or links."""
    with main.child("worktree-archives") as archives:
        with os.fdopen(archives.open(ticket["archive"], os.O_RDONLY), "rb") as raw:
            digest = hashlib.sha256()
            for chunk in iter(lambda: raw.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != ticket["sha256"]:
                raise trace.TraceError("worktree delivery snapshot failed verification")
            raw.seek(0)
            with tarfile.open(fileobj=raw, mode="r|gz") as bundle:
                return trace._scan_chunks(_segments(bundle), limit=limit, skip_ids=skip_ids)


def _segments(bundle: tarfile.TarFile) -> Iterator[bytes]:
    for member in bundle:
        if not member.isfile() or not member.name.startswith(trace.TRACE_RELATIVE_PATH + "/"):
            continue
        name = member.name.removeprefix(trace.TRACE_RELATIVE_PATH + "/")
        compressed = name.startswith("archives/") and name.endswith(".gz")
        if compressed:
            name = name.removeprefix("archives/").removesuffix(".gz")
        if not trace._SEGMENT.fullmatch(name):
            continue
        stream = bundle.extractfile(member)
        if stream is None:
            raise trace.TraceError("cannot read archived trace segment")
        maximum = 128 * 1024 * 1024
        with stream:
            if compressed:
                with gzip.GzipFile(fileobj=stream) as zipped:
                    data = zipped.read(maximum + 1)
            else:
                data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise trace.TraceError("worktree trace segment exceeds supported size")
        yield data
