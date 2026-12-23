"""Keep a traced worktree's private runtime evidence before Git removes it.

The public context manager yields only after a verified, durable local snapshot
exists in the primary checkout. It holds the source export/writer locks until
the caller finishes removal. No credentials, cloud adapter, or network is used.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterator

try:
    from . import decision_trace as trace
    from . import trace_delivery
except ImportError:  # Direct script/plugin imports.
    import decision_trace as trace  # type: ignore[no-redef]
    import trace_delivery


SCHEMA = "decision-trace-worktree-archive/v1"
ARCHIVE_DIRECTORY = "worktree-archives"


class PreservationError(RuntimeError):
    """The source must be retained because its audit snapshot is not verified."""


def _git_value(workspace: Path, *args: str) -> str:
    result = trace._git(workspace, *args)
    if result.returncode != 0 or not result.stdout.strip():
        raise PreservationError("cannot verify Git worktree ownership")
    return result.stdout


def _git_path(workspace: Path, value: str) -> Path:
    path = Path(value.rstrip("\r\n"))
    return (path if path.is_absolute() else workspace / path).resolve(strict=True)


def _primary_checkout(source: Path, requested: Path | str | None) -> Path:
    """Identify the non-bare primary checkout, never a caller's ambient cwd."""
    actual = _git_path(source, _git_value(source, "rev-parse", "--show-toplevel"))
    if actual != source:
        raise PreservationError("audit preservation requires the worktree root")
    common = _git_path(source, _git_value(source, "rev-parse", "--git-common-dir"))
    listed = _git_value(source, "worktree", "list", "--porcelain", "-z")
    registered: list[Path] = []
    for block in listed.split("\0\0"):
        fields = block.split("\0")
        if "bare" in fields:
            continue
        for field in fields:
            if field.startswith("worktree "):
                try:
                    candidate = Path(field[len("worktree "):]).resolve(strict=True)
                except OSError:
                    # A stale unrelated peer is not an archive destination.
                    # Source membership and the primary are still verified below.
                    continue
                registered.append(candidate)
    if source not in registered:
        raise PreservationError("source is not a registered Git worktree")
    # Git lists the primary checkout first. Verify its Git directory before
    # trusting it and avoid spawning a Git process per sibling on every append.
    main = registered[0]
    gitdir = _git_path(main, _git_value(main, "rev-parse", "--git-dir"))
    if gitdir != common or main == source:
        raise PreservationError("cannot preserve a worktree into itself or an unverified primary checkout")
    if requested is not None and Path(requested).resolve(strict=True) != main:
        raise PreservationError("requested archive destination is not the primary checkout")
    destination = main / trace.TRACE_RELATIVE_PATH / ARCHIVE_DIRECTORY
    source_state = source / ".architect-team"
    if destination.is_relative_to(source_state) or source_state.is_relative_to(destination):
        raise PreservationError("source and archive destination overlap")
    return main


def _assert_attached(*directories: trace._Directory) -> None:
    """An anchored descriptor must still describe the path Git will remove."""
    for directory in directories:
        current = directory.path.lstat()
        if (not stat.S_ISDIR(current.st_mode) or _is_reparse(current)
                or directory.path.resolve(strict=True) != directory.path):
            raise PreservationError("runtime evidence directory was redirected")
        if directory.fd is not None:
            opened = os.fstat(directory.fd)
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise PreservationError("runtime evidence directory was replaced")


def _fingerprint(value: os.stat_result) -> tuple[int, ...]:
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns, value.st_nlink)


def _is_reparse(value: os.stat_result) -> bool:
    return bool(getattr(value, "st_file_attributes", 0) & 0x400)


class _RemovalLockDirectory(trace._Directory):
    """Windows lock handles must permit removal while still protecting writes."""

    def __init__(self, directory: trace._Directory):
        super().__init__(directory.path, directory.fd)
        self.borrowed_handles: dict[str, int] = {}

    def open(self, name: str, flags: int, mode: int = 0o600) -> int:
        if os.name != "nt":
            fd = super().open(name, flags, mode)
        else:
            # CRT os.open does not share delete access. Use an equivalent
            # no-reparse Windows handle so Git can unlink a held mutex safely.
            import ctypes
            import msvcrt
            from ctypes import wintypes

            previous = self._stat(name)
            if previous and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
                raise PreservationError("source trace mutex is not a private regular file")
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
            create.restype = wintypes.HANDLE
            handle = create(str(self.path / name), 0x80000000 | 0x40000000,
                            0x1 | 0x2 | 0x4, None, 4, 0x00200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            except BaseException:
                close = kernel.CloseHandle
                close.argtypes = (wintypes.HANDLE,)
                close.restype = wintypes.BOOL
                close(handle)
                raise
            try:
                opened = os.fstat(fd)
                current = self._stat(name)
                if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                        or _is_reparse(opened) or current is None
                        or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
                    raise PreservationError("source trace mutex changed while opening")
            except BaseException:
                os.close(fd)
                raise
        self.borrowed_handles["traces/" + name] = fd
        return fd


class _SourceDirectory:
    """Read arbitrary runtime filenames without following child links."""

    def __init__(self, path: Path, fd: int | None):
        self.path, self.fd = path, fd

    def names(self) -> list[str]:
        return sorted(os.listdir(self.fd if self.fd is not None else self.path))

    def lstat(self, name: str) -> os.stat_result:
        if name in ("", ".", "..") or "/" in name or "\0" in name:
            raise PreservationError("invalid runtime evidence filename")
        if self.fd is not None:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        if self.path.resolve() != self.path:
            raise PreservationError("runtime evidence directory was redirected")
        return (self.path / name).lstat()

    def readlink(self, name: str) -> str:
        if self.fd is not None:
            return os.readlink(name, dir_fd=self.fd)
        return os.readlink(self.path / name)

    @contextlib.contextmanager
    def child(self, name: str, before: os.stat_result) -> Iterator[_SourceDirectory]:
        fd = None
        try:
            if self.fd is not None:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
                after = os.fstat(fd)
            else:
                after = self.lstat(name)
            if _fingerprint(before) != _fingerprint(after) or _is_reparse(after):
                raise PreservationError("runtime evidence directory changed while opening")
            yield _SourceDirectory(self.path / name, fd)
        finally:
            if fd is not None:
                os.close(fd)

    @contextlib.contextmanager
    def regular(self, name: str, before: os.stat_result,
                borrowed_fd: int | None = None) -> Iterator[BinaryIO]:
        if borrowed_fd is not None and os.name == "nt":
            # Read a held Windows byte-lock through its own handle. It remains
            # owned by _mutex; closing this wrapper must not close that handle.
            fd, own = borrowed_fd, False
        else:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(name, flags, dir_fd=self.fd) if self.fd is not None else os.open(self.path / name, flags)
            own = True
        try:
            opened = os.fstat(fd)
            if (_fingerprint(opened) != _fingerprint(before)
                    or _fingerprint(self.lstat(name)) != _fingerprint(before)
                    or not stat.S_ISREG(opened.st_mode) or _is_reparse(opened)):
                raise PreservationError("runtime evidence file changed while opening")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                handle.seek(0)
                yield handle
                if (_fingerprint(os.fstat(fd)) != _fingerprint(before)
                        or _fingerprint(self.lstat(name)) != _fingerprint(before)):
                    raise PreservationError("runtime evidence changed during snapshot")
        finally:
            if own:
                os.close(fd)


class _HashingReader:
    def __init__(self, handle: BinaryIO):
        self.handle = handle
        self.digest = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self.handle.read(size)
        self.digest.update(data)
        self.count += len(data)
        return data


def _walk(directory: _SourceDirectory, relative: str, fingerprints: dict[str, tuple[Any, ...]],
          entries: list[dict[str, Any]] | None = None, archive: tarfile.TarFile | None = None,
          borrowed: dict[str, int] | None = None) -> None:
    for name in directory.names():
        before = directory.lstat(name)
        local = relative + "/" + name if relative else name
        member_name = ".architect-team/" + local
        info = tarfile.TarInfo(member_name)
        info.mtime = int(before.st_mtime)
        entry: dict[str, Any] = {"path": member_name, "mtime_ns": before.st_mtime_ns,
                                 "original_mode": stat.S_IMODE(before.st_mode)}
        if stat.S_ISLNK(before.st_mode):
            target = directory.readlink(name)
            if _fingerprint(directory.lstat(name)) != _fingerprint(before):
                raise PreservationError("runtime evidence link changed during snapshot")
            fingerprints[local] = (*_fingerprint(before), target)
            entry.update(type="symlink", link_target=target)
            info.type, info.linkname, info.mode = tarfile.SYMTYPE, target, 0o700
            if archive is not None:
                archive.addfile(info)
        elif _is_reparse(before):
            raise PreservationError("unsupported reparse point in runtime evidence")
        elif stat.S_ISDIR(before.st_mode):
            fingerprints[local] = _fingerprint(before)
            entry["type"] = "directory"
            info.type, info.mode = tarfile.DIRTYPE, 0o700
            if archive is not None:
                archive.addfile(info)
            with directory.child(name, before) as child:
                _walk(child, local, fingerprints, entries, archive, borrowed)
        elif stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
            fingerprints[local] = _fingerprint(before)
            entry.update(type="file", size=before.st_size)
            info.size, info.mode = before.st_size, 0o600
            if archive is not None:
                with directory.regular(name, before, (borrowed or {}).get(local)) as handle:
                    reader = _HashingReader(handle)
                    archive.addfile(info, reader)
                    if reader.count != before.st_size:
                        raise PreservationError("runtime evidence snapshot was incomplete")
                    entry["sha256"] = reader.digest.hexdigest()
        else:
            raise PreservationError("runtime evidence contains a special or hard-linked file")
        if entries is not None:
            entries.append(entry)


def _verify_archive(directory: trace._Directory, filename: str, manifest: dict[str, Any]) -> str:
    expected = {entry["path"]: entry for entry in manifest["entries"]}
    seen: set[str] = set()
    found_manifest = False
    with os.fdopen(directory.open(filename, os.O_RDONLY), "rb") as raw:
        with tarfile.open(fileobj=raw, mode="r|gz") as archive:
            for member in archive:
                if member.name == "MANIFEST.json":
                    if found_manifest or not member.isfile():
                        raise PreservationError("archive manifest is invalid")
                    extracted = archive.extractfile(member)
                    if extracted is None or json.load(extracted) != manifest:
                        raise PreservationError("archive manifest verification failed")
                    found_manifest = True
                    continue
                if member.name not in expected or member.name in seen:
                    raise PreservationError("archive evidence inventory verification failed")
                seen.add(member.name)
                entry = expected[member.name]
                if entry["type"] == "file":
                    extracted = archive.extractfile(member)
                    if not member.isfile() or extracted is None or member.size != entry["size"]:
                        raise PreservationError("archive evidence size verification failed")
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: extracted.read(1024 * 1024), b""):
                        digest.update(chunk)
                    if digest.hexdigest() != entry["sha256"]:
                        raise PreservationError("archive evidence checksum verification failed")
                elif entry["type"] == "symlink":
                    if not member.issym() or member.linkname != entry["link_target"]:
                        raise PreservationError("archive evidence link verification failed")
                elif not member.isdir():
                    raise PreservationError("archive evidence directory verification failed")
        if seen != set(expected) or not found_manifest:
            raise PreservationError("archive does not contain all runtime evidence")
        raw.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: raw.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_snapshot(state: trace._Directory, destination: trace._Directory,
                    source: Path, main: Path, locks: _RemovalLockDirectory,
                    main_traces: trace._Directory, source_root: trace._Directory) -> Path:
    now = datetime.now(timezone.utc)
    stem = "worktree-" + now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid.uuid4().hex
    filename, temp = stem + ".tar.gz", "." + stem + ".tar.gz.tmp"
    companion = stem + ".manifest.json"
    ticket = trace_delivery.prepare(state, locks)
    source_head = _git_value(source, "rev-parse", "--verify", "HEAD").strip()
    if len(source_head) not in (40, 64) or any(char not in "0123456789abcdef" for char in source_head):
        raise PreservationError("cannot verify source Git revision")
    manifest: dict[str, Any] = {
        "schema": SCHEMA, "created_at": now.isoformat().replace("+00:00", "Z"),
        "original_workspace": str(source), "main_workspace": str(main),
        "source_head": source_head,
        "state_directory": ".architect-team", "archive": filename,
        "local_only": True, "symlinks_followed": False, "entries": [],
    }
    source_directory = _SourceDirectory(state.path, state.fd)
    captured: dict[str, tuple[Any, ...]] = {}
    try:
        with os.fdopen(destination.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
                    _walk(source_directory, "", captured, manifest["entries"], archive, locks.borrowed_handles)
                    manifest["entry_count"] = len(manifest["entries"])
                    manifest["file_bytes"] = sum(item.get("size", 0) for item in manifest["entries"])
                    payload = trace._json_bytes(manifest)
                    info = tarfile.TarInfo("MANIFEST.json")
                    info.mode, info.size, info.mtime = 0o600, len(payload), int(now.timestamp())
                    archive.addfile(info, io.BytesIO(payload))
            raw.flush()
            os.fsync(raw.fileno())
        checksum = _verify_archive(destination, temp, manifest)
        current: dict[str, tuple[Any, ...]] = {}
        _walk(source_directory, "", current)
        if current != captured:
            raise PreservationError("runtime evidence changed during snapshot; retry after writers finish")
        _assert_attached(source_root, state, locks, main_traces, destination)
        # Compression and verification do not hold the main writer lock. Only
        # final publication competes with that checkout's ordinary appends.
        with trace._mutex(main_traces):
            destination.replace(temp, filename)
            companion_data = {**manifest, "archive_sha256": checksum}
            payload = trace._json_bytes(companion_data)
            destination.atomic(companion, payload)
            if json.loads(destination.read(companion, max(trace.MAX_STATE_BYTES, len(payload)))) != companion_data:
                raise PreservationError("archive receipt verification failed")
            trace_delivery.publish(main_traces, ticket, filename, checksum)
            # Persist newly-created ancestor entries as well as the two files.
            # Directory fsync is available on the same POSIX path as the logger.
            with trace._Directory.root(main) as parent:
                with parent.child(".architect-team") as main_state:
                    with main_state.child("traces") as checked_traces:
                        for directory in (checked_traces, main_state, parent):
                            if directory.fd is not None:
                                os.fsync(directory.fd)
        return destination.path / filename
    finally:
        # A published archive is deliberately retained even if its companion
        # receipt failed. The source is retained too; retry creates a new name.
        if destination._stat(temp) is not None:
            destination.unlink(temp)


def _prepare(stack: contextlib.ExitStack, workspace: Path | str,
             main_repo: Path | str | None) -> Path | None:
    try:
        root = stack.enter_context(trace._Directory.root(workspace))
        state = stack.enter_context(root.child(".architect-team"))
        traces = stack.enter_context(state.child("traces"))
    except FileNotFoundError:
        return None
    source = root.path
    main = _primary_checkout(source, main_repo)
    locks = _RemovalLockDirectory(traces)
    # Match export's lock order. A blocked exporter cannot be destroyed while
    # it might still publish a remote receipt absent from the local archive.
    stack.enter_context(trace._mutex(locks, ".export.lock"))
    stack.enter_context(trace._mutex(locks))
    trace._ensure_git_excluded(source)
    with trace._store(main, create=True) as (_, main_traces):
        with trace._mutex(main_traces):
            trace._ensure_git_excluded(main)
            if (os.stat(main_traces.path).st_dev, os.stat(main_traces.path).st_ino) == (
                    os.stat(traces.path).st_dev, os.stat(traces.path).st_ino):
                raise PreservationError("source and archive destination share trace storage")
            destination = main_traces.child(ARCHIVE_DIRECTORY, create=True)
        with destination:
            return _write_snapshot(state, destination, source, main, locks, main_traces, root)


@contextlib.contextmanager
def preserve_run_audit_state(worktree: Path | str,
                             main_repo: Path | str | None = None) -> Iterator[Path | None]:
    """Preserve traced runtime evidence and keep its writers locked during cleanup.

    ``None`` preserves historical cleanup behavior when no trace subtree exists.
    With traces, every runtime file below ``.architect-team`` must be captured;
    unsupported files, changed evidence, unsafe paths, failed locks, unverifiable
    Git ownership, or failed durable writes refuse entry into the removal block.
    This context does not remove the worktree itself. Its caller must perform
    removal while inside the block, and retain the worktree on any exception.
    """
    with contextlib.ExitStack() as stack:
        try:
            archived = _prepare(stack, worktree, main_repo)
        except PreservationError:
            raise
        except (trace.TraceError, OSError, ValueError, subprocess.SubprocessError,
                tarfile.TarError, EOFError) as exc:
            raise PreservationError(
                "audit preservation failed; worktree retained (" + type(exc).__name__ + ")"
            ) from exc
        yield archived
