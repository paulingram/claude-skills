#!/usr/bin/env python3
"""Local operational decision trace; stdlib-only library, CLI, and hook.

This is a record of observable decisions and evidence, never hidden reasoning.
Automatic hooks whitelist metadata; semantic records explicitly capture concise
assessments, questions/answers, impact, choices, feedback, and review results.
No raw transcript, prompt, tool arguments, or tool output is copied by hooks.

Files live in .architect-team/traces, excluded from Git, with private modes.
Cooperating processes use a bounded OS mutex for append/rotation/checkpoints.
Old segments are compressed locally; retention NEVER deletes unsent evidence.
Network export is explicit, opt-in, and lazily loads trace_cloud. A checkpoint
marks attempts unknown BEFORE sending, so a crash cannot masquerade as delivery.
Hook errors are sanitized, nonblocking warnings; CLI errors return nonzero.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import gzip
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

try:
    from hooks.shared_util import _utc_now_iso
except ImportError:
    _HERE = str(Path(__file__).resolve().parent)
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from shared_util import _utc_now_iso

SCHEMA = "decision-trace/v1"
CONFIG_SCHEMA = "decision-trace-config/v1"
EXPORT_SCHEMA = "decision-trace-export/v1"
TRACE_RELATIVE_PATH = ".architect-team/traces"
CONFIG_RELATIVE_PATH = ".architect-team/trace-config.json"
MAX_EVENT_BYTES = 16384
MAX_INPUT_BYTES = 262144
MAX_STATE_BYTES = 16 * 1024 * 1024
LOCK_TIMEOUT_SECONDS = 2.0
DEFAULT_CONFIG = {
    "schema": CONFIG_SCHEMA, "enabled": True, "max_file_bytes": 5 * 1024 * 1024,
    "max_event_bytes": MAX_EVENT_BYTES, "retention_days": 30,
    "cloud": {"enabled": False, "destinations": [], "timeout_seconds": 10,
              "batch_size": 100},
}
SEMANTIC_EVENTS = (
    "assessment", "decision", "question.asked", "question.closed", "user.response", "plan.changed",
    "agent.dispatch", "agent.result", "agent.feedback", "acceptance",
    "review.result", "test.result", "trace.export", "trace.failure",
)
HOOK_EVENT_TYPES = {
    "SessionStart": "session.start", "SessionEnd": "session.end",
    "SubagentStart": "agent.start", "SubagentStop": "agent.stop",
    "TaskCreated": "task.created", "TaskCompleted": "task.completed",
    "TeammateIdle": "agent.idle", "PreCompact": "context.compact",
    "PreToolUse": "tool.call", "PostToolUse": "tool.result",
    "PostToolUseFailure": "tool.failure", "Stop": "run.stop",
}
EVENT_TYPES = frozenset(SEMANTIC_EVENTS) | frozenset(HOOK_EVENT_TYPES.values())
_METADATA_KEYS = frozenset((
    "hook_event", "tool_name", "tool_use_id", "agent_type", "agent_identity",
    "source", "platform", "skill", "version", "check_name", "verdict",
    "status", "error_code", "exit_code", "duration_ms", "scope", "child_agent_id",
    "activity",
))
_RAW_CONTENT_KEYS = frozenset((
    "prompt", "raw_prompt", "transcript", "raw_transcript", "messages",
    "tool_input", "tool_output", "tool_response", "tool_arguments", "tool_args",
    "chain_of_thought", "hidden_reasoning", "reasoning_content", "thinking",
))
_CLOUD_ERROR_CODES = frozenset((
    "invalid_config", "unsupported_aws_partition", "duplicate_destination_id",
    "invalid_events", "event_too_large", "authentication_unavailable",
    "unexpected_response", "http_error", "transport_unconfirmed",
    "aws_cli_unavailable", "aws_cli_unconfirmed", "aws_cli_failed",
    "invalid_aws_response", "not_attempted", "aws_events_rejected",
    "aws_expired_index_ambiguous",
))
_SEGMENT = re.compile(r"^events-(\d{4}-\d{2}-\d{2})-(\d{6})\.jsonl$")
_SECRET_KEY = re.compile(
    r"(?i)(?:password|passwd|secret|credential|private.?key|api.?key|"
    r"access.?key|access.?token|refresh.?token|session.?token|authorization|"
    r"(?:^|[_-])token$|cookie)"
)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s<>\"']+")
_TOKENS = re.compile(
    r"(?:\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bgh[pousr]_[A-Za-z0-9]{16,}|"
    r"\bgithub_pat_[A-Za-z0-9_]{16,}|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|"
    r"\bya29\.[A-Za-z0-9._-]{16,}|\bxox[baprs]-[A-Za-z0-9-]{10,}|"
    r"\bAIza[0-9A-Za-z_-]{30,}|\bnpm_[A-Za-z0-9]{16,}|"
    r"\b(?:sk|rk)_(?:test|live)_[A-Za-z0-9]{16,}|\beyJ[A-Za-z0-9_-]+\."
    r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_ASSIGNMENT = re.compile(
    r"(?i)\b([\w.-]{0,64}(?:password|passwd|secret|credential|api[_-]?key|"
    r"access[_-]?key|access[_-]?token|refresh[_-]?token|session[_-]?token|"
    r"authorization|token)[\w.-]{0,64})\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|$)",
    re.DOTALL,
)


class TraceError(ValueError):
    """A controlled trace validation/safety failure (no raw payload in messages)."""


class TraceBusy(TraceError):
    """The bounded local mutex could not be acquired."""


def _safe_url(match: re.Match[str]) -> str:
    try:
        value = urlsplit(match.group(0))
        host = value.netloc.rsplit("@", 1)[-1]
        fragment = value.fragment if re.fullmatch(r"L\d+(?:-L\d+)?", value.fragment) else ""
        return urlunsplit((value.scheme, host, value.path, "[REDACTED]" if value.query else "", fragment))
    except ValueError:
        return "[REDACTED_URL]"


def redact(value: Any, _depth: int = 0) -> Any:
    """Defense-in-depth sanitizer, shared with the explicit cloud exporter.

    It does not promise to identify every possible secret. Only deliberately
    selected operational text belongs here; full sensitive artifacts stay local
    and are referenced, not copied into this trace.
    """
    if _depth > 8:
        return "[DEPTH_LIMIT]"
    if isinstance(value, dict):
        return {str(k): "[OMITTED_RAW_CONTENT]" if str(k).lower().replace("-", "_") in _RAW_CONTENT_KEYS
                else "[REDACTED]" if _SECRET_KEY.search(str(k)) else redact(v, _depth + 1)
                for k, v in list(value.items())[:100]}
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth + 1) for item in value[:100]]
    if isinstance(value, str):
        value = _PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", value)
        value = _URL.sub(_safe_url, value)
        value = re.sub(r"(?im)\b(?:proxy-)?(?:authorization|cookie|set-cookie)\s*[:=][^\r\n]*",
                       "[REDACTED_HEADER]", value)
        value = re.sub(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", "[REDACTED_AUTH]", value)
        value = _TOKENS.sub("[REDACTED]", value)
        return _ASSIGNMENT.sub(lambda m: m.group(1) + "=[REDACTED]", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[UNSUPPORTED_VALUE]"


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def _utc(value: str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    raw = value
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        raise TraceError("timestamp must include a timezone") from None


def _text(value: Any, limit: int, field: str, truncated: set[str]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise TraceError("text fields must contain text or identifiers")
    text = str(value).strip()
    if len(text) > MAX_INPUT_BYTES:
        text = text[:MAX_INPUT_BYTES]
        truncated.add(field)
    text = redact(text)
    if len(text) > limit:
        text = text[:limit]
        truncated.add(field)
    return text or None


def make_event(*, event_type: str, summary: str, rationale: str = "",
               content_excerpt: str = "", evidence_refs: Any = (), outcome: str = "unknown",
               run_id: Any = None, session_id: Any = None, agent_id: Any = None,
               parent_agent_id: Any = None, task_id: Any = None, decision_id: Any = None,
               correlation_id: Any = None, related_event_ids: Any = (), metadata: Any = None,
               timestamp: str | None = None, max_event_bytes: int = MAX_EVENT_BYTES) -> dict[str, Any]:
    """Normalize an explicitly selected operational event, with honest truncation."""
    if event_type not in EVENT_TYPES:
        raise TraceError("unsupported event_type")
    if not isinstance(summary, str) or not summary.strip():
        raise TraceError("summary is required")
    if not 2048 <= max_event_bytes <= MAX_EVENT_BYTES:
        raise TraceError("max_event_bytes is outside the supported range")
    cut: set[str] = set()
    if event_type == "agent.dispatch" and isinstance(metadata, dict) and metadata.get("child_agent_id"):
        if parent_agent_id:
            raise TraceError("specify a single dispatch parent")
        agent_id, parent_agent_id = metadata["child_agent_id"], agent_id
    rec: dict[str, Any] = {
        "schema": SCHEMA, "event_id": str(uuid.uuid4()),
        "timestamp": _utc(timestamp).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "event_type": event_type,
    }
    fields = {
        "summary": (summary, 768), "rationale": (rationale, 2048),
        "content_excerpt": (content_excerpt, 2048), "outcome": (outcome, 80),
        "run_id": (run_id, 128), "session_id": (session_id, 128),
        "agent_id": (agent_id, 128), "parent_agent_id": (parent_agent_id, 128),
        "task_id": (task_id, 128), "decision_id": (decision_id, 128),
        "correlation_id": (correlation_id, 128),
    }
    for name, (value, limit) in fields.items():
        rec[name] = _text(value, limit, name, cut)
    rec["outcome"] = rec["outcome"] or "unknown"
    for name, values, count, limit in (
        ("evidence_refs", evidence_refs, 16, 384),
        ("related_event_ids", related_event_ids, 32, 80),
    ):
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            raise TraceError("reference fields must contain a list")
        if len(values) > count:
            cut.add(name)
        rec[name] = [v for item in values[:count]
                     if (v := _text(item, limit, name, cut)) is not None]
    if metadata is not None and not isinstance(metadata, dict):
        raise TraceError("metadata must be an object")
    rec["metadata"] = {}
    for key, value in (metadata or {}).items():
        if key not in _METADATA_KEYS:
            cut.add("metadata")
            continue
        rec["metadata"][key] = _text(value, 256, "metadata", cut)
    rec["truncated"] = bool(cut)
    rec["truncated_fields"] = sorted(cut)
    while len(_json_bytes(rec)) > max_event_bytes:
        candidates = [(len(str(rec[name])), name) for name in (
            "content_excerpt", "rationale", "summary", "metadata", "evidence_refs", "related_event_ids")]
        _, name = max(candidates)
        value = rec[name]
        if isinstance(value, str) and len(value) > 32:
            rec[name] = value[:len(value) // 2]
        elif isinstance(value, (list, dict)) and value:
            if isinstance(value, list):
                rec[name] = value[:len(value) // 2]
            else:
                rec[name] = {}
        else:
            raise TraceError("event identity fields exceed payload budget")
        cut.add(name)
        rec["truncated"] = True
        rec["truncated_fields"] = sorted(cut)
    if cut.intersection(("agent_id", "parent_agent_id", "task_id", "run_id", "decision_id")) and event_type in (
        "agent.dispatch", "agent.result", "acceptance", "agent.feedback"
    ):
        raise TraceError("use shorter, unambiguous relationship identifiers")
    _check_record(rec)
    return rec


def _check_record(row: dict[str, Any]) -> None:
    """Enforce the minimum facts necessary to audit explicit semantic events."""
    kind = row["event_type"]
    if kind == "agent.result" and row["metadata"].get("source") == "convergence-history":
        if row["content_excerpt"] and row["evidence_refs"]:
            return  # Historical fixer observation, never an acceptance.
    required = {
        "question.asked": ("agent_id", "decision_id", "rationale"),
        "question.closed": ("agent_id", "decision_id", "related_event_ids", "rationale"),
        "user.response": ("agent_id", "decision_id", "content_excerpt"),
        "agent.dispatch": ("agent_id", "parent_agent_id", "task_id", "rationale"),
        "agent.result": ("agent_id", "parent_agent_id", "related_event_ids", "evidence_refs"),
        "agent.feedback": ("agent_id", "related_event_ids", "rationale"),
        "acceptance": ("agent_id", "related_event_ids", "evidence_refs"),
        "test.result": ("agent_id", "evidence_refs"),
    }
    if kind == "agent.feedback" and row["metadata"].get("source") == "convergence-history":
        if row["content_excerpt"] and row["evidence_refs"]:
            return
    missing = [key for key in required.get(kind, ()) if not row.get(key)]
    if kind == "user.response" and not row["related_event_ids"] and row["outcome"] != "volunteered":
        missing.append("related_event_ids")
    if kind in ("agent.dispatch", "agent.result") and row["agent_id"] == row["parent_agent_id"]:
        missing.append("distinct parent")
    if kind == "acceptance" and row["outcome"] not in {"accepted", "rejected", "unverified", "cancelled"}:
        missing.append("acceptance outcome")
    if kind == "question.closed" and row["outcome"] not in {"withdrawn", "cancelled", "superseded"}:
        missing.append("closure disposition")
    if kind == "test.result":
        if not row["metadata"].get("check_name"):
            missing.append("check_name")
        code = row["metadata"].get("exit_code")
        outcome = row["outcome"]
        if outcome in {"skipped", "unavailable", "not-applicable"}:
            if not row["rationale"] or code is not None:
                missing.append("nonexecution reason without exit code")
        elif (not code or not re.fullmatch(r"-?[0-9]{1,10}", code)
              or outcome != ("passed" if int(code) == 0 else "failed")):
            missing.append("test outcome matching exit_code")
    if missing:
        raise TraceError(kind + " requires " + ", ".join(missing))


# Directory descriptors anchor all POSIX IO below a checked workspace. Windows
# uses lstat/reparse checks plus opened-file identity checks; ACLs are inherited.
class _Directory:
    def __init__(self, path: Path, fd: int | None = None):
        self.path = path
        self.fd = fd

    @classmethod
    def root(cls, path: Path | str) -> "_Directory":
        resolved = Path(path).expanduser().resolve(strict=True)
        if not resolved.is_dir():
            raise TraceError("workspace must be a directory")
        fd = None
        if os.name != "nt" and os.open in os.supports_dir_fd:
            fd = os.open(str(resolved), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        return cls(resolved, fd)

    def __enter__(self) -> "_Directory":
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _name(self, name: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in (".", ".."):
            raise TraceError("invalid trace filename")
        return name

    def _stat(self, name: str) -> os.stat_result | None:
        self._name(name)
        try:
            if self.fd is not None:
                result = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            else:
                if self.path.resolve() != self.path:
                    raise TraceError("redirected trace directory")
                result = (self.path / name).lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(result.st_mode) or getattr(result, "st_file_attributes", 0) & 0x400:
            raise TraceError("symlink or reparse point in trace storage")
        return result

    def child(self, name: str, create: bool = False) -> "_Directory":
        previous = self._stat(name)
        if previous is None and create:
            try:
                if self.fd is not None:
                    os.mkdir(name, 0o700, dir_fd=self.fd)
                else:
                    (self.path / name).mkdir(mode=0o700)
            except FileExistsError:
                pass
            previous = self._stat(name)
        if previous is None:
            raise FileNotFoundError(name)
        if not stat.S_ISDIR(previous.st_mode):
            raise TraceError("trace directory is not a directory")
        if self.fd is not None:
            child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
            try:
                opened = os.fstat(child_fd)
                if (opened.st_dev, opened.st_ino) != (previous.st_dev, previous.st_ino):
                    raise TraceError("trace directory changed while opening")
                if create:
                    os.fchmod(child_fd, 0o700)
            except BaseException:
                os.close(child_fd)
                raise
            return _Directory(self.path / name, child_fd)
        if create:
            (self.path / name).chmod(0o700)
        return _Directory(self.path / name)

    def open(self, name: str, flags: int, mode: int = 0o600) -> int:
        previous = self._stat(name)
        if previous and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
            raise TraceError("trace file must be regular and not hard-linked")
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        if self.fd is not None:
            fd = os.open(name, flags, mode, dir_fd=self.fd)
        else:
            fd = os.open(str(self.path / name), flags, mode)
        try:
            opened = os.fstat(fd)
            current = self._stat(name)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or current is None
                    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
                raise TraceError("trace file changed while opening")
            if flags & (os.O_WRONLY | os.O_RDWR):
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read(self, name: str, limit: int = MAX_STATE_BYTES) -> bytes:
        with os.fdopen(self.open(name, os.O_RDONLY), "rb") as handle:
            value = handle.read(limit + 1)
        if len(value) > limit:
            raise TraceError("trace file exceeds read limit")
        return value

    def names(self) -> list[str]:
        return os.listdir(self.fd if self.fd is not None else self.path)

    def unlink(self, name: str) -> None:
        self._stat(name)
        if self.fd is not None:
            os.unlink(name, dir_fd=self.fd)
        else:
            (self.path / name).unlink()

    def replace(self, source: str, destination: str) -> None:
        self._stat(source)
        self._stat(destination)
        if self.fd is not None:
            os.replace(source, destination, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        else:
            os.replace(self.path / source, self.path / destination)

    def atomic(self, name: str, data: bytes) -> None:
        tmp = "." + name + "." + uuid.uuid4().hex + ".tmp"
        try:
            with os.fdopen(self.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self.replace(tmp, name)
        finally:
            if self._stat(tmp) is not None:
                self.unlink(tmp)


@contextlib.contextmanager
def _store(workspace: Path | str, create: bool = False) -> Iterator[tuple[_Directory, _Directory]]:
    with _Directory.root(workspace) as root:
        with root.child(".architect-team", create=create) as state:
            with state.child("traces", create=create) as traces:
                yield state, traces


@contextlib.contextmanager
def _mutex(directory: _Directory, name: str = ".trace.lock") -> Iterator[None]:
    fd = directory.open(name, os.O_RDWR | os.O_CREAT)
    acquired = False
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
        else:
            import fcntl
        while not acquired:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TraceBusy("trace lock timed out") from None
                time.sleep(0.02)
        yield
    finally:
        try:
            if acquired:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def validate_config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise TraceError("trace config must be an object")
    if redact(config) != config:
        raise TraceError("trace config must not contain credentials or signed URLs")
    out = copy.deepcopy(DEFAULT_CONFIG)
    allowed = set(DEFAULT_CONFIG)
    if set(config) - allowed:
        raise TraceError("unknown trace config field")
    out.update(copy.deepcopy(config))
    if out["schema"] != CONFIG_SCHEMA or not isinstance(out["enabled"], bool):
        raise TraceError("invalid trace config schema or enabled flag")
    for field, lower, upper in (("max_file_bytes", 2048, 128 * 1024 * 1024),
                                ("max_event_bytes", 2048, MAX_EVENT_BYTES),
                                ("retention_days", 0, 3650)):
        value = out[field]
        if not isinstance(value, int) or isinstance(value, bool) or not lower <= value <= upper:
            raise TraceError("invalid trace rotation/retention setting")
    if out["max_file_bytes"] < out["max_event_bytes"]:
        raise TraceError("max_file_bytes must cover max_event_bytes")
    cloud = out["cloud"]
    if not isinstance(cloud, dict) or not isinstance(cloud.get("enabled", False), bool):
        raise TraceError("invalid cloud config")
    if not isinstance(cloud.get("destinations", []), list):
        raise TraceError("cloud destinations must be a list")
    ids = []
    for destination in cloud.get("destinations", []):
        if not isinstance(destination, dict):
            raise TraceError("cloud destination must be an object")
        ident = destination.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", ident):
            raise TraceError("cloud destination requires a stable id")
        ids.append(ident)
    if len(ids) != len(set(ids)):
        raise TraceError("cloud destination ids must be unique")
    if len(_json_bytes(out)) > MAX_INPUT_BYTES:
        raise TraceError("trace config exceeds the supported size")
    return out


def _local_config(state: _Directory) -> dict[str, Any] | None:
    try:
        raw = json.loads(state.read("trace-config.json", MAX_INPUT_BYTES))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        raise TraceError("trace config is malformed") from None
    if not isinstance(raw, dict):
        raise TraceError("trace config must be an object")
    return raw


def _project_policy(workspace: Path) -> dict[str, Any] | None:
    """Read only the verified primary checkout's private, untracked policy.

    A normal checkout has a .git directory. A Git file can indicate either
    a linked checkout or a separate gitdir, so compare actual Git metadata.
    Do not copy a default config into a child, which would mask future opt-outs.
    """
    if not (workspace / ".git").is_file():
        return None
    metadata = _git(workspace, "rev-parse", "--absolute-git-dir", "--git-common-dir")
    parts = metadata.stdout.splitlines()
    if metadata.returncode or len(parts) != 2:
        raise TraceError("cannot determine project tracing policy")
    if Path(parts[0]).resolve() == (workspace / parts[1]).resolve():
        return None
    try:
        if __package__:
            from .trace_preservation import _primary_checkout
        else:
            from trace_preservation import _primary_checkout
        main = _primary_checkout(workspace, None)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise TraceError("cannot verify primary checkout for tracing") from exc
    tracked = _git(main, "ls-files", "--", CONFIG_RELATIVE_PATH)
    if tracked.returncode or tracked.stdout.strip():
        raise TraceError("project trace config is tracked or cannot be checked")
    with _Directory.root(main) as root:
        if not root._stat(".architect-team"):
            return copy.deepcopy(DEFAULT_CONFIG)
        with root.child(".architect-team") as state:
            return validate_config(_local_config(state) or {})


def _effective_config(local: dict[str, Any] | None, project: dict[str, Any] | None,
                      *, configuring: bool = False) -> dict[str, Any]:
    if project is None:
        return validate_config(local or {})
    # Local storage/retention overrides are explicit. A linked checkout may
    # narrow cloud scope or opt out, never re-enable or redirect a project sink.
    merged = {**project, **(local or {})}
    if local is not None and isinstance(local.get("cloud"), dict):
        merged["cloud"] = {**project["cloud"], **local["cloud"]}
    value = validate_config(merged)
    value["enabled"] = project["enabled"] and value["enabled"]
    cloud = value["cloud"]
    cloud["enabled"] = project["cloud"].get("enabled", False) and cloud.get("enabled", False)
    allowed = {item["id"]: item for item in project["cloud"].get("destinations", [])}
    for item in cloud.get("destinations", []):
        approved = allowed.get(item["id"])
        if not approved or _destination_key(item) != _destination_key(approved):
            if configuring:
                raise TraceError("worktree destination requires primary checkout configuration")
            # A primary policy change may invalidate an old local selection.
            # Keep recording locally without sending to either target.
            cloud.update(enabled=False, destinations=[])
            break
        # Reuse the primary credentials selectors even where a selector does
        # not affect destination identity, e.g. GCP account and Azure subscription.
        enabled = item.get("enabled", True) is True and approved.get("enabled", True) is True
        item.clear()
        item.update(approved)
        if not enabled:
            item["enabled"] = False
    return value


def _config(state: _Directory, create: bool = False) -> dict[str, Any]:
    project = _project_policy(state.path.parent)
    local = _local_config(state)
    value = _effective_config(local, project)
    if create and local is None and project is None:
        state.atomic("trace-config.json", _json_bytes(value))
    return value


def _git(workspace: Path | str, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    # A parent Git hook may set its own worktree and index. They must not
    # override the explicit checkout when checking policy or tracked paths.
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        env.pop(key, None)
    return subprocess.run(["git", "-C", str(workspace), *args], input=input_text,
                          text=True, encoding="utf-8", errors="replace", capture_output=True,
                          timeout=3, check=False, env=env)


def _ensure_git_excluded(workspace: Path | str) -> None:
    """Keep local trace/config out of Git without touching tracked .gitignore."""
    paths = [TRACE_RELATIVE_PATH + "/", CONFIG_RELATIVE_PATH]
    try:
        top = _git(workspace, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        if any((parent / ".git").exists() for parent in (Path(workspace), *Path(workspace).parents)):
            raise TraceError("cannot verify local Git exclusion") from None
        return
    if top.returncode != 0:
        if any((parent / ".git").exists() for parent in (Path(workspace), *Path(workspace).parents)):
            raise TraceError("cannot verify local Git exclusion")
        return
    root = Path(top.stdout.strip()).resolve()
    if root != Path(workspace).resolve():
        raise TraceError("trace workspace must be the Git worktree root")
    tracked = _git(root, "ls-files", "--", TRACE_RELATIVE_PATH, CONFIG_RELATIVE_PATH)
    if tracked.returncode != 0 or tracked.stdout.strip():
        raise TraceError("trace/config path is tracked or cannot be checked")
    ignored = _git(root, "check-ignore", "--stdin", input_text="\n".join(paths) + "\n")
    if set(ignored.stdout.splitlines()) == set(paths):
        return
    gitdir = _git(root, "rev-parse", "--git-common-dir")
    if gitdir.returncode != 0 or not gitdir.stdout.strip():
        raise TraceError("cannot locate local Git exclusion")
    common = Path(gitdir.stdout.strip())
    if not common.is_absolute():
        common = root / common
    with _Directory.root(common) as directory:
        with directory.child("info", create=True) as info:
            existing = info.read("exclude", MAX_INPUT_BYTES) if info._stat("exclude") else b""
            additions = ["/" + path for path in paths if ("/" + path) not in existing.decode("utf-8", "replace").splitlines()]
            if additions:
                data = ("\n# CT6 local operational trace (never stage credentials or logs)\n" + "\n".join(additions) + "\n").encode("utf-8")
                with os.fdopen(info.open("exclude", os.O_WRONLY | os.O_CREAT | os.O_APPEND), "ab") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
    verified = _git(root, "check-ignore", "--stdin", input_text="\n".join(paths) + "\n")
    if set(verified.stdout.splitlines()) != set(paths):
        raise TraceError("local trace paths are not excluded from Git")


def configure(workspace: Path | str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create default config or replace it with explicitly supplied credential-free config."""
    with _store(workspace, create=True) as (state, traces), _mutex(traces):
        _ensure_git_excluded(workspace)
        if config is None:
            return _config(state, create=True)
        if not isinstance(config, dict):
            raise TraceError("trace config must be an object")
        project = _project_policy(state.path.parent)
        value = _effective_config(config, project, configuring=True)
        state.atomic("trace-config.json", _json_bytes(config if project is not None else value))
        return value


def _context(state: _Directory) -> dict[str, Any]:
    sources: dict[str, dict[str, Any]] = {}
    for name in ("active-run.json", "intake-state.json"):
        try:
            value = json.loads(state.read(name, MAX_INPUT_BYTES))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        sources[name] = value if isinstance(value, dict) else {}
    marker, intake = sources.get("active-run.json", {}), sources.get("intake-state.json", {})
    result = {key: marker[key] for key in ("run_id", "session_id", "phase")
              if isinstance(marker.get(key), str) and marker[key].strip()}
    incompatible = any(marker.get(key) and intake.get(key) and marker[key] != intake[key]
                       for key in ("session_id", "run_id"))
    if marker.get("status") == "active":
        completed = str(intake.get("status", "")).lower() in (
            "complete", "completed", "done", "cancelled", "canceled", "stood-down", "aborted")
        incompatible = incompatible or completed or bool(intake.get("completed_at"))
        try:
            marker_start = marker.get("started_at") or marker.get("run_started_at")
            intake_start = intake.get("started_at") or intake.get("run_started_at")
            same_run = bool(marker.get("run_id")) and marker.get("run_id") == intake.get("run_id")
            if marker_start and intake_start and not same_run and _utc(intake_start) < _utc(marker_start):
                incompatible = True
        except TraceError:
            pass  # An unparseable date is not evidence of a previous run.
    if not incompatible:
        for field in ("run_id", "session_id", "phase"):
            if isinstance(intake.get(field), str) and intake[field].strip():
                result.setdefault(field, intake[field])
    return result


def _segments(traces: _Directory) -> list[str]:
    return sorted(name for name in traces.names() if _SEGMENT.fullmatch(name))


def _archive_locked(traces: _Directory, cutoff: str, include_today: bool = False) -> dict[str, Any]:
    archived = []
    issues = []
    with traces.child("archives", create=True) as archive_dir:
        for name in _segments(traces):
            day = _SEGMENT.fullmatch(name).group(1)
            if day > cutoff or (day == cutoff and not include_today):
                continue
            raw = traces.read(name, 128 * 1024 * 1024)
            target = name + ".gz"
            if archive_dir._stat(target):
                try:
                    compressed = archive_dir.read(target, 128 * 1024 * 1024)
                    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
                        old = stream.read(len(raw) + 1)
                except (OSError, EOFError):
                    issues.append({"segment": name, "archive": target, "code": "archive_unreadable",
                                   "action": "Preserve both files and inspect the archive."})
                    continue
                if old != raw:
                    issues.append({"segment": name, "archive": target, "code": "archive_content_conflict",
                                   "action": "Preserve both files and compare before removing either copy."})
                    continue
            else:
                try:
                    archive_dir.atomic(target, gzip.compress(raw, mtime=0))
                except OSError:
                    issues.append({"segment": name, "archive": target, "code": "archive_write_failed",
                                   "action": "Raw evidence is retained; check storage and retry archive."})
                    continue
            try:
                traces.unlink(name)
            except OSError:
                issues.append({"segment": name, "archive": target, "code": "archive_cleanup_pending",
                               "action": "Both verified copies are retained; retry archive to finish cleanup."})
                continue
            archived.append(target)
    if issues or traces._stat("archive-status.json"):
        traces.atomic("archive-status.json", _json_bytes({
            "schema": "decision-trace-archive/v1", "checked_at": _utc_now_iso(),
            "issue_count": len(issues), "issues": issues[:1000],
        }))
    return {"archived": archived, "archive_issues": issues, "deleted_events": 0,
            "retention_policy": "compress locally; preserve all events"}


def record(workspace: Path | str, **fields: Any) -> dict[str, Any] | None:
    """Append one sanitized semantic event; return it, or None when disabled."""
    if os.environ.get("CT6_TRACE_DISABLED") == "1":
        return None
    with _store(workspace, create=True) as (state, traces), _mutex(traces):
        _ensure_git_excluded(workspace)
        config = _config(state, create=True)
        if not config["enabled"]:
            return None
        context = _context(state)
        if fields.get("session_id") is None:
            fields["session_id"] = os.environ.get("CT6_TRACE_SESSION_ID") or context.get("session_id")
        compatible_session = not (fields.get("session_id") and context.get("session_id")
                                  and fields["session_id"] != context["session_id"])
        if fields.get("run_id") is None:
            fields["run_id"] = os.environ.get("CT6_TRACE_RUN_ID") or (
                context.get("run_id") if compatible_session else None)
        for field in ("agent_id", "parent_agent_id", "task_id"):
            if fields.get(field) is None:
                fields[field] = os.environ.get("CT6_TRACE_" + field.upper())
        event = make_event(max_event_bytes=config["max_event_bytes"], **fields)
        now = _utc(event["timestamp"])
        cutoff = (now - timedelta(days=config["retention_days"])).date().isoformat()
        _archive_locked(traces, cutoff)
        day = now.date().isoformat()
        names = [name for name in _segments(traces) if name.startswith("events-" + day)]
        name = names[-1] if names else f"events-{day}-000000.jsonl"
        data = _json_bytes(event)
        existing = traces._stat(name)
        partial = False
        if existing is not None and existing.st_size:
            with os.fdopen(traces.open(name, os.O_RDONLY), "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                partial = handle.read(1) != b"\n"
        with traces.child("archives", create=True) as archives:
            already_archived = archives._stat(name + ".gz") is not None
            rotate = existing is not None and (partial or existing.st_size + len(data) > config["max_file_bytes"])
            if not names or already_archived or rotate:
                old = [archived[:-3] for archived in archives.names()
                       if archived.endswith(".gz") and _SEGMENT.fullmatch(archived[:-3])
                       and archived.startswith("events-" + day)]
                sequences = [int(_SEGMENT.fullmatch(item).group(2)) for item in names + old]
                sequence = max(sequences) + 1 if sequences else 0
                if sequence > 999999:
                    raise TraceError("daily segment count exhausted")
                name = f"events-{day}-{sequence:06d}.jsonl"
        with os.fdopen(traces.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND), "ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return event


def _snapshot_segments(traces: _Directory) -> list[tuple[str, bool, int]]:
    """Name/size snapshot only; never parse historical data under one mutex."""
    found: list[tuple[str, bool, int]] = []
    if traces._stat("archives"):
        with traces.child("archives") as archives:
            for name in archives.names():
                if name.endswith(".gz") and _SEGMENT.fullmatch(name[:-3]):
                    found.append((name[:-3], True, -1))
    for name in _segments(traces):
        info = traces._stat(name)
        if info is not None:
            found.append((name, False, info.st_size))
    return sorted(found, key=lambda row: (row[0], not row[1]))


def _segment_bytes(traces: _Directory, name: str, compressed: bool, size: int) -> bytes:
    """Copy one segment under a short lock, then allow parsing without a lock.

    If archival moved a snapshotted raw file, read its completed archive. Bound
    a live segment to its snapshotted size so later appends are a future scan.
    """
    with _mutex(traces):
        if not compressed and traces._stat(name) is not None:
            if size > 128 * 1024 * 1024:
                raise TraceError("trace segment exceeds supported size")
            with os.fdopen(traces.open(name, os.O_RDONLY), "rb") as handle:
                data = handle.read(size)
            if len(data) != size:
                raise TraceError("trace segment was truncated during review")
            return data
        with traces.child("archives") as archives:
            with os.fdopen(archives.open(name + ".gz", os.O_RDONLY), "rb") as handle:
                with gzip.GzipFile(fileobj=handle) as stream:
                    limit = size if size >= 0 else 128 * 1024 * 1024
                    data = stream.read(limit + (1 if size < 0 else 0))
            if len(data) > limit or (size >= 0 and len(data) != size):
                raise TraceError("trace archive exceeds supported size or changed")
            return data


def scan_events(workspace: Path | str, *, limit: int = 1000, reverse: bool = False,
                skip_ids: set[str] | None = None, max_scan_bytes: int | None = 32 * 1024 * 1024,
                filters: dict[str, str] | None = None) -> dict[str, Any]:
    """Bound result memory; report incomplete scans instead of claiming totals.

    Recent review defaults to at most 1,000 events and a 32 MiB scan budget
    checked between segments (one configured segment may exceed it). Export
    can traverse older confirmed records without retaining them, collecting at
    most one pending batch. Each segment gets a separate short IO lock; all
    parsing/redaction and cloud IO occur without the append mutex.
    """
    if not 1 <= limit <= 10000:
        raise TraceError("scan limit must be between 1 and 10000")
    with contextlib.ExitStack() as stack:
        try:
            _, traces = stack.enter_context(_store(workspace))
        except FileNotFoundError:
            return {"events": [], "invalid_records": 0, "scan_complete": True, "scanned_bytes": 0}
        with _mutex(traces):
            segments = _snapshot_segments(traces)
        if reverse:
            segments.reverse()
        def chunks():
            scanned = 0
            for segment in segments:
                if max_scan_bytes is not None and scanned >= max_scan_bytes:
                    yield None  # Signal a partial scan without opening the next segment.
                    return
                data = _segment_bytes(traces, *segment)
                scanned += len(data)
                yield data

        return _scan_chunks(chunks(), limit=limit, reverse=reverse, skip_ids=skip_ids, filters=filters)


_TRACE_TEXT = frozenset({
    "schema", "event_id", "timestamp", "event_type", "summary", "rationale", "content_excerpt",
    "outcome", "run_id", "session_id", "agent_id", "parent_agent_id", "task_id", "decision_id",
    "correlation_id",
})
_TRACE_LISTS = frozenset({"related_event_ids", "evidence_refs", "truncated_fields"})
_TRACE_FIELDS = _TRACE_TEXT | _TRACE_LISTS | {"metadata", "truncated"}


def _stored_event(value: Any) -> bool:
    """Treat journals as untrusted input, including those restored from a snapshot.

    Keep the read contract compatible with older v1 semantics while enforcing
    the writer's field allowlist. Arbitrary nested payloads must never reach
    the exporter even when the envelope looks valid.
    """
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA or value.keys() - _TRACE_FIELDS
            or not isinstance(value.get("event_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value["event_id"])
            or not isinstance(value.get("timestamp"), str)
            or not isinstance(value.get("summary"), str) or not value["summary"].strip()
            or not isinstance(value.get("event_type"), str) or value["event_type"] not in EVENT_TYPES
            or not isinstance(value.get("truncated", False), bool)):
        return False
    try:
        _utc(value["timestamp"])
    except (TraceError, OverflowError):
        return False
    metadata = value.get("metadata", {})
    if (not isinstance(metadata, dict) or metadata.keys() - _METADATA_KEYS
            or any(v is not None and not isinstance(v, str) for v in metadata.values())):
        return False
    for field in _TRACE_LISTS:
        items = value.get(field, [])
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
            return False
    return all(value.get(k) is None or isinstance(value[k], str) for k in _TRACE_TEXT)


def _scan_chunks(chunks: Iterator[bytes | None], *, limit: int, reverse: bool = False,
                 skip_ids: set[str] | None = None, filters: dict[str, str] | None = None) -> dict[str, Any]:
    """Use the same validation, redaction and bounded selection for archived and live events."""
    events: list[dict[str, Any]] = []
    invalid, scanned_bytes = 0, 0
    incomplete = False
    seen: set[str] = set()
    for data in chunks:
        if data is None:
            incomplete = True
            break
        scanned_bytes += len(data)
        lines = data.splitlines(keepends=True)
        iterator = reversed(lines) if reverse else iter(lines)
        for line in iterator:
            if len(line) > MAX_EVENT_BYTES or not line.endswith(b"\n"):
                invalid += 1
                continue
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                invalid += 1
                continue
            if not _stored_event(value):
                invalid += 1
                continue
            ident = value["event_id"]
            if ident in seen or ident in (skip_ids or ()):
                continue
            if any(value.get(key) != expected for key, expected in (filters or {}).items()):
                continue
            if len(events) >= limit:
                incomplete = True
                break
            seen.add(ident)
            events.append(redact(value))
        if incomplete:
            break
    events.sort(key=lambda event: event.get("timestamp") or "")
    return {"events": events, "invalid_records": invalid, "scan_complete": not incomplete,
            "scanned_bytes": scanned_bytes}


def read_events(workspace: Path | str, *, limit: int = 1000, reverse: bool = False) -> list[dict[str, Any]]:
    """Read a bounded snapshot; use scan_events for explicit completeness metadata."""
    return scan_events(workspace, limit=limit, reverse=reverse)["events"]


def archive(workspace: Path | str, *, now: str | None = None, all_segments: bool = False) -> dict[str, Any]:
    with _store(workspace, create=True) as (_, traces), _mutex(traces):
        _ensure_git_excluded(workspace)
        return _archive_locked(traces, _utc(now).date().isoformat(), include_today=all_segments)


def _load_export_state(traces: _Directory) -> dict[str, Any]:
    try:
        state = json.loads(traces.read("export-state.json"))
    except FileNotFoundError:
        return {"schema": EXPORT_SCHEMA, "destinations": {}}
    except json.JSONDecodeError:
        raise TraceError("export checkpoint is malformed; refusing a duplicate-prone retry") from None
    return _validate_export_state(state)


def _validate_export_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or state.get("schema") != EXPORT_SCHEMA or not isinstance(state.get("destinations"), dict):
        raise TraceError("export checkpoint has an unsupported schema")
    for receipt in state["destinations"].values():
        if not isinstance(receipt, dict):
            raise TraceError("invalid export checkpoint")
        for key in ("confirmed_event_ids", "failed_event_ids", "unknown_event_ids"):
            if not isinstance(receipt.get(key), list) or not all(isinstance(item, str) for item in receipt[key]):
                raise TraceError("invalid export checkpoint identifiers")
    return state


def _destination_key(destination: dict[str, Any]) -> str:
    ignored = {"enabled"}
    if destination.get("provider") == "azure":
        ignored.add("subscription")
    elif destination.get("provider") == "gcp":
        ignored.update(("account", "quota_project"))
    # AWS group/stream names are account-scoped and no verified account ID is
    # bound here. A profile change may select a different physical destination.
    identity = {key: value for key, value in destination.items() if key not in ignored}
    digest = hashlib.sha256(_json_bytes(identity)).hexdigest()[:16]
    return destination["id"] + ":" + digest


def _save_export_state(traces: _Directory, checkpoint: dict[str, Any]) -> None:
    data = _json_bytes(checkpoint)
    if len(data) > MAX_STATE_BYTES:
        raise TraceError("export checkpoint reached capacity; preserve it for operator review")
    traces.atomic("export-state.json", data)


def _cloud_error_codes(response: dict[str, Any], row: dict[str, Any]) -> list[str]:
    """Preserve fixed machine codes, never free-form provider/credential output."""
    codes = []
    for source in (response, row, *row.get("batches", [])):
        if not isinstance(source, dict) or not source.get("error_code"):
            continue
        code = source["error_code"]
        if isinstance(code, str) and (code in _CLOUD_ERROR_CODES or re.fullmatch(r"http_[1-5]\d\d", code)):
            codes.append(code)
        else:
            codes.append("unrecognized_export_error")
    return sorted(set(codes))


def export(workspace: Path | str, *, destination_id: str | None = None,
           retry_unknown: bool = False, retry_failed: bool = False) -> dict[str, Any]:
    """Explicit export only; known failures and unknown delivery need explicit retries.

    Destinations are independent. Checkpoints bind to destination configuration.
    All logs remain local after confirmation. No exactly-once guarantee is made.
    """
    with _store(workspace, create=True) as (state_dir, traces), _mutex(traces, ".export.lock"):
        with _mutex(traces):
            _ensure_git_excluded(workspace)
            config = _config(state_dir, create=True)
            if os.getenv("CT6_TRACE_DISABLED") == "1" or not config["enabled"] or not config["cloud"].get("enabled"):
                return {"status": "disabled", "destinations": [], "export_invoked": False,
                        "submission_attempted": False, "local_data_preserved": True}
            destinations = config["cloud"].get("destinations", [])
            if destination_id:
                destinations = [item for item in destinations if item["id"] == destination_id]
                if not destinations:
                    raise TraceError("unknown cloud destination id")
            checkpoint = _load_export_state(traces)
        # Lazy import: recording, status, archive, tail and hook use never load it.
        try:
            from hooks.trace_cloud import export_events
        except ImportError:
            from trace_cloud import export_events
        results = []
        attempted = False
        submitted: bool | None = False
        invalid_by_journal: dict[str, int] = {}
        if __package__:
            from . import trace_delivery
        else:
            import trace_delivery

        def deliver(destination: dict[str, Any], budget: int, queue=None, ticket=None):
            nonlocal attempted, submitted
            source = ticket["checkpoint"] if ticket is not None else checkpoint
            key = _destination_key(destination)

            def save_checkpoint():
                with _mutex(traces):
                    if ticket is not None:
                        trace_delivery.save(queue, ticket)
                    else:
                        _save_export_state(traces, checkpoint)

            receipt = source["destinations"].setdefault(key, {
                "id": destination["id"], "confirmed_event_ids": [],
                "failed_event_ids": [], "unknown_event_ids": [],
            })
            confirmed = set(receipt["confirmed_event_ids"])
            unknown = set(receipt["unknown_event_ids"])
            prior_failed = set(receipt["failed_event_ids"])
            skip = confirmed | (set() if retry_unknown else unknown) | (set() if retry_failed else prior_failed)
            scan = (trace_delivery.scan(traces, ticket, budget, skip) if ticket is not None
                    else scan_events(workspace, limit=budget, max_scan_bytes=None, skip_ids=skip))
            pending = scan["events"]
            journal = ticket["archive"] if ticket else "live"
            invalid_by_journal[journal] = max(invalid_by_journal.get(journal, 0), scan["invalid_records"])
            if not pending:
                return {"id": destination["id"], "status": "no_pending_events",
                        "invalid_records": scan["invalid_records"],
                        "unknown_event_count": len(unknown), "failed_event_count": len(prior_failed)}, 0
            ids = {event["event_id"] for event in pending}
            receipt["unknown_event_ids"] = sorted(unknown | ids)
            receipt["last_attempt_at"] = _utc_now_iso()
            save_checkpoint()
            single = copy.deepcopy(config)
            single["cloud"]["destinations"] = [destination]
            attempted = True
            try:
                response = export_events(pending, single)
                did_submit = response.get("submission_attempted")
                if did_submit is True:
                    submitted = True
                elif did_submit is not False and submitted is not True:
                    submitted = None
                row = next((item for item in response.get("destinations", [])
                            if item.get("id") == destination["id"]), None)
                if row is None and did_submit is False and response.get("status") == "failed":
                    row = {"confirmed_event_ids": [], "failed_event_ids": sorted(ids)}
                if row is None:
                    raise TraceError("export adapter returned no receipt")
                delivered = set(row.get("confirmed_event_ids", [])) & ids
                failed = (set(row.get("failed_event_ids", [])) & ids) - delivered
                uncertain = ids - delivered - failed
                result = {"id": destination["id"], "provider": destination.get("provider"),
                          "status": "unknown" if uncertain else ("failed" if failed else "confirmed"),
                          "confirmed_count": len(delivered), "failed_count": len(failed),
                          "unknown_count": len(uncertain), "more_pending": not scan["scan_complete"]}
                codes = _cloud_error_codes(response, row)
                if codes:
                    result["error_codes"] = codes
            except Exception:
                if submitted is not True:
                    submitted = None
                delivered, failed, uncertain = set(), set(), ids
                result = {"id": destination["id"], "status": "unknown",
                          "confirmed_count": 0, "failed_count": 0,
                          "unknown_count": len(ids), "error_code": "export_adapter_failure",
                          "more_pending": not scan["scan_complete"]}
            receipt["confirmed_event_ids"] = sorted(confirmed | delivered)
            receipt["failed_event_ids"] = sorted((set(receipt["failed_event_ids"]) - ids) | failed)
            receipt["unknown_event_ids"] = sorted((unknown - ids) | uncertain)
            result["failed_event_count"] = len(receipt["failed_event_ids"])
            result["unknown_event_count"] = len(receipt["unknown_event_ids"])
            receipt["last_result"] = result
            save_checkpoint()
            result["invalid_records"] = scan["invalid_records"]
            return result, len(pending)

        enabled = {_destination_key(item) for item in destinations if item.get("enabled", True) is True}
        queued = trace_delivery.count(traces)
        blocked = set()
        unreadable = set()
        for destination in destinations:
            if destination.get("enabled", True) is not True:
                results.append({"id": destination["id"], "status": "disabled"})
                continue
            key = _destination_key(destination)
            # Reserve capacity for the live journal even if archived runs are
            # backlogged. An old rejected event must never starve a newer run.
            remaining = 1000
            if queued:
                for queue, ticket in trace_delivery.tickets(traces, unreadable):
                    # Never redirect a removed checkout to a changed target.
                    # For a scoped request only warn about the selected id.
                    blocked.update(item for item in ticket["keys"] if item not in enabled
                                   and (not destination_id or item.startswith(destination_id + ":")))
                    if key not in ticket["keys"]:
                        continue
                    if remaining <= 500:
                        results.append({"id": destination["id"], "status": "pending", "more_pending": True})
                        break
                    try:
                        row, sent = deliver(destination, remaining - 500, queue, ticket)
                    except trace_delivery.SnapshotError:
                        results.append({"id": destination["id"], "status": "incomplete",
                                        "archive": ticket["archive"], "error_code": "invalid_worktree_snapshot"})
                        continue
                    remaining -= sent
                    row["archive"] = ticket["archive"]
                    results.append(row)
                    if not any(row.get(field) for field in ("unknown_event_count", "failed_event_count",
                                                            "more_pending", "invalid_records")):
                        with _mutex(traces):
                            trace_delivery.finish(queue, ticket, key)
            live, _ = deliver(destination, remaining)
            results.append(live)
        for row in results:
            if row.get("invalid_records"):
                row["status"] = "incomplete"
        invalid = sum(invalid_by_journal.values())
        unfinished = bool(invalid or not enabled or blocked or unreadable or any(
            row.get("status") == "incomplete" or row.get("more_pending") or row.get("unknown_event_count") or row.get("failed_event_count")
            for row in results))
        return {"status": "incomplete" if unfinished else "review_results", "destinations": results,
                "worktree_delivery_tickets": trace_delivery.count(traces),
                "unavailable_worktree_destinations": len(blocked),
                "invalid_worktree_tickets": len(unreadable),
                "invalid_local_records": invalid, "export_invoked": attempted,
                "submission_attempted": submitted,
                "pending_batch_limit": 1000,
                "local_data_preserved": True}


def status(workspace: Path | str) -> dict[str, Any]:
    if __package__:
        from . import trace_delivery
    else:
        import trace_delivery
    scan = scan_events(workspace, limit=1000, reverse=True)
    with contextlib.ExitStack() as stack:
        try:
            state, traces = stack.enter_context(_store(workspace))
        except FileNotFoundError:
            stored_config = _project_policy(Path(workspace).resolve()) or copy.deepcopy(DEFAULT_CONFIG)
            with _Directory.root(workspace) as root:
                if root._stat(".architect-team"):
                    with root.child(".architect-team") as state:
                        stored_config = _config(state)
            return {"schema": SCHEMA, "event_count": 0, "invalid_records": 0,
                    "active_segments": [], "archived_segments": [],
                    "config": stored_config, "delivery": [], "event_count_is_exact": True,
                    "worktree_delivery_tickets": 0, "scan_complete": True}
        with _mutex(traces):
            export_state = _load_export_state(traces)
            try:
                archive_status = json.loads(traces.read("archive-status.json"))
                if not isinstance(archive_status, dict):
                    raise ValueError
            except FileNotFoundError:
                archive_status = {"issue_count": 0, "issues": []}
            except (ValueError, UnicodeDecodeError):
                archive_status = {"issue_count": None, "issues": [{"code": "archive_status_unreadable"}]}
            archives = []
            if traces._stat("archives"):
                with traces.child("archives") as directory:
                    archives = [name for name in directory.names() if name.endswith(".jsonl.gz")]
            return {"schema": SCHEMA, "event_count": len(scan["events"]),
                    "event_count_is_exact": scan["scan_complete"],
                    "invalid_records": scan["invalid_records"],
                    "scan_complete": scan["scan_complete"], "review_event_limit": 1000,
                    "archive_status": redact(archive_status),
                    "active_segments": _segments(traces), "archived_segments": sorted(archives),
                    "worktree_delivery_tickets": trace_delivery.count(traces),
                    "config": _config(state), "delivery": [
                        {"id": receipt.get("id"), **{key.replace("_event_ids", "_count"): len(receipt.get(key, []))
                         for key in ("confirmed_event_ids", "failed_event_ids", "unknown_event_ids")}}
                        for receipt in export_state["destinations"].values()],
                    "retention_policy": "compress locally; preserve all events"}


def resolve_workspace(payload: dict[str, Any], cwd: Path | None = None) -> Path:
    raw = payload.get("cwd")
    start = Path(raw) if isinstance(raw, str) and Path(raw).is_dir() else (cwd or Path.cwd())
    try:
        result = _git(start, "rev-parse", "--show-toplevel")
        if result.returncode == 0 and Path(result.stdout.strip()).is_dir():
            return Path(result.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return start.resolve()


def _identifier(payload: dict[str, Any], *paths: str) -> str | None:
    for path in paths:
        value: Any = payload
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value)
    return None


_TEST_RUNNER = re.compile(
    r"(?:^|[;&|]\s*)(?:\S+=\S+\s+)*(?:(?:\S*/)?python[\d.]*\s+-m\s+)?"
    r"(?:(?:\S*/)?(?:pytest|py\.test|unittest|vitest|jest)|go\s+test|cargo\s+test|"
    r"dotnet\s+test|(?:npm|pnpm|yarn)\s+(?:run\s+)?test|(?:npx\s+)?playwright\s+test)(?:\s|$)"
)


def _host_identity() -> dict[str, str]:
    """Identify the code which observed an event, never a claim in its payload."""
    root = Path(__file__).resolve().parents[1]
    for host in ("codex", "claude"):
        manifest = root / f".{host}-plugin/plugin.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("name") == "architect-team"
                    and re.fullmatch(r"\d+\.\d+\.\d+", str(data.get("version", "")))):
                # Both the Codex bridge and Claude export this root. A
                # checkout-only invocation cannot attest to plugin activity.
                configured = os.environ.get("CLAUDE_PLUGIN_ROOT")
                scope = "plugin" if configured and Path(configured).resolve() == root else "standalone"
                return {"platform": host, "version": data["version"], "scope": scope}
        except (OSError, ValueError):
            continue
    return {}


def handle_event(payload: dict[str, Any], workspace: Path | str | None = None) -> dict[str, Any]:
    """Keep only event metadata and activity categories, never raw tool inputs."""
    if not isinstance(payload, dict):
        raise TraceError("hook input must be an object")
    name = payload.get("hook_event_name")
    if name not in HOOK_EVENT_TYPES:
        return {"status": "ignored"}
    metadata = {"hook_event": name, "source": "automatic-hook", **_host_identity()}
    for key in ("tool_name", "tool_use_id", "agent_type"):
        if isinstance(payload.get(key), str):
            metadata[key] = payload[key]
    if name in {"PostToolUse", "PostToolUseFailure"}:
        tool = payload.get("tool_name")
        args = payload.get("tool_input")
        if tool in ("AskUserQuestion", "request_user_input", "request_user_input_async"):
            metadata["activity"] = "question"
        elif tool in ("Bash", "Shell", "shell", "exec_command") and isinstance(args, dict):
            command = args.get("command", args.get("cmd"))
            if isinstance(command, str) and _TEST_RUNNER.search(command.strip()[:8192]):
                metadata["activity"] = "test"
                response = payload.get("tool_response")
                if isinstance(response, dict) and type(response.get("exit_code")) is int:
                    metadata["exit_code"] = response["exit_code"]
    agent = _identifier(payload, "agent_id", "subagent_id", "subagent.id", "teammate.name")
    agent = agent or os.environ.get("CT6_TRACE_AGENT_ID")
    metadata["agent_identity"] = "provided" if agent else "unknown"
    # The event name records lifecycle observation, not a quality or success verdict.
    outcome = "failed" if name == "PostToolUseFailure" else "observed"
    if name == "PreToolUse":
        outcome = "attempted"
    event = record(workspace or resolve_workspace(payload), event_type=HOOK_EVENT_TYPES[name],
                   summary=f"Observed {name}", outcome=outcome, metadata=metadata,
                   run_id=_identifier(payload, "run_id"), session_id=_identifier(payload, "session_id"),
                   agent_id=agent, parent_agent_id=_identifier(payload, "parent_agent_id"),
                   task_id=_identifier(payload, "task_id", "taskId", "task.id", "task.taskId"))
    return {"status": "recorded", "event_id": event["event_id"]} if event else {"status": "disabled"}


def _warning(exc: Exception) -> dict[str, Any]:
    code = "lock_timeout" if isinstance(exc, TraceBusy) else "trace_unavailable"
    print(f"decision_trace: {code}; operational trace was not recorded; engineering gates remain active.",
          file=sys.stderr)
    return {"status": "error", "error_code": code}


def best_effort_event(payload: dict[str, Any], workspace: Path | str | None = None) -> dict[str, Any]:
    try:
        if workspace is not None:
            if not Path(workspace).is_dir():
                raise TraceError("trace workspace is unavailable")
            workspace = resolve_workspace({"cwd": str(workspace)})
        return handle_event(payload, workspace)
    except Exception as exc:
        return _warning(exc)


def best_effort_record(workspace: Path | str, **fields: Any) -> dict[str, Any]:
    try:
        if not Path(workspace).is_dir():
            raise TraceError("trace workspace is unavailable")
        workspace = resolve_workspace({"cwd": str(workspace)})
        result = record(workspace, **fields)
        return {"status": "recorded", "event_id": result["event_id"]} if result else {"status": "disabled"}
    except Exception as exc:
        return _warning(exc)


def _read_stdin() -> str:
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    value = stream.read(MAX_INPUT_BYTES + 1)
    if len(value) > MAX_INPUT_BYTES:
        raise TraceError("hook input exceeds limit")
    return value.decode("utf-8") if isinstance(value, bytes) else value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("record", "status", "tail", "archive", "export", "config", "hook", "audit"):
        sub = commands.add_parser(command)
        sub.add_argument("--workspace", default=None)
        if command == "record":
            sub.add_argument("--event-type", required=True, choices=sorted(SEMANTIC_EVENTS))
            sub.add_argument("--summary", required=True)
            sub.add_argument("--rationale", default="")
            sub.add_argument("--content-excerpt", default="")
            sub.add_argument("--outcome", default="unknown")
            for field in ("run-id", "session-id", "agent-id", "parent-agent-id", "task-id", "decision-id", "correlation-id"):
                sub.add_argument("--" + field)
            sub.add_argument("--ref", action="append", default=[])
            sub.add_argument("--related-event-id", action="append", default=[])
            sub.add_argument("--exit-code", type=int)
            sub.add_argument("--check-name")
            sub.add_argument("--tool-use-id")
            sub.add_argument("--child-agent-id")
        elif command == "audit":
            sub.add_argument("--run-id")
        elif command == "tail":
            sub.add_argument("--limit", type=int, default=25)
            sub.add_argument("--run-id")
            sub.add_argument("--agent-id")
            sub.add_argument("--event-type")
        elif command == "archive":
            sub.add_argument("--all", action="store_true", dest="all_segments")
        elif command == "export":
            sub.add_argument("--destination")
            sub.add_argument("--retry-unknown", action="store_true")
            sub.add_argument("--retry-failed", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        try:
            raw = _read_stdin()
            if raw.strip():
                best_effort_event(json.loads(raw))
        except Exception as exc:
            _warning(exc)
        return 0
    args = build_parser().parse_args(argv)
    workspace = Path(args.workspace) if args.workspace else resolve_workspace({})
    if args.command == "hook":
        try:
            best_effort_event(json.loads(_read_stdin()), workspace)
        except Exception as exc:
            _warning(exc)
        return 0
    try:
        if args.command == "record":
            fields = vars(args).copy()
            for key in ("command", "workspace"):
                fields.pop(key)
            fields["evidence_refs"] = fields.pop("ref")
            fields["related_event_ids"] = fields.pop("related_event_id")
            extra = {key: fields.pop(key) for key in ("exit_code", "check_name", "tool_use_id", "child_agent_id")}
            fields["metadata"] = {k: v for k, v in extra.items() if v is not None}
            result = record(workspace, **fields)
        elif args.command == "audit":
            try:
                from hooks.trace_audit import reconcile
            except ImportError:
                from trace_audit import reconcile
            result = reconcile(workspace, args.run_id)
            print(json.dumps(result, sort_keys=True, ensure_ascii=True))
            return 0 if result["complete"] else 1
        elif args.command == "status":
            result = status(workspace)
        elif args.command == "config":
            result = configure(workspace)
        elif args.command == "archive":
            result = archive(workspace, all_segments=args.all_segments)
        elif args.command == "export":
            result = export(workspace, destination_id=args.destination, retry_unknown=args.retry_unknown,
                            retry_failed=args.retry_failed)
        else:
            if not 1 <= args.limit <= 1000:
                raise TraceError("tail limit must be between 1 and 1000")
            filters = {key: getattr(args, key) for key in ("run_id", "agent_id", "event_type")
                       if getattr(args, key)}
            scan = scan_events(workspace, limit=args.limit, reverse=True, filters=filters)
            result = scan["events"]
        print(json.dumps(result, sort_keys=True, ensure_ascii=True))
        if args.command == "export" and (
            result.get("status") == "incomplete" or result.get("invalid_local_records")
            or (args.destination and result.get("status") == "disabled")
        ):
            return 1
        if args.command == "export" and any(
            row.get("failed_count", 0) or row.get("unknown_count", 0) or row.get("unknown_event_count", 0)
            or row.get("failed_event_count", 0)
            for row in result.get("destinations", [])
        ):
            return 1
        return 0
    except TraceError as exc:
        if args.command == "record":
            print(f"decision_trace: {exc}", file=sys.stderr)
        else:
            _warning(exc)
        return 2
    except Exception as exc:
        _warning(exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
