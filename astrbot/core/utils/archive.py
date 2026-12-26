"""Small, shared safety primitives for ZIP archives."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

_CHUNK_SIZE = 64 * 1024
_MAX_PATH_LEN = 1024
_MAX_PATH_DEPTH = 64
DEFAULT_MAX_ENTRIES = 50_000
DEFAULT_MAX_FILE_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
_ALLOWED_COMPRESS_TYPES = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WIN_INVALID_CHARS = frozenset('<>:"|?*')
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789¹²³"}
)
_LOGGER = logging.getLogger("astrbot")


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


@contextmanager
def path_lock(path: Path) -> Iterator[None]:
    """Serialize mutations targeting the same resolved filesystem path."""
    key = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.setdefault(key, threading.Lock())
    with lock:
        yield


class RollbackError(RuntimeError):
    """Raised when replacement fails and a previous directory cannot be restored."""


def is_safe_path_component(part: str) -> bool:
    return bool(
        part
        and part not in {".", ".."}
        and not any(ord(ch) < 32 or ch in _WIN_INVALID_CHARS for ch in part)
        and not part.endswith((" ", "."))
        and part.split(".", 1)[0].rstrip(" ").upper() not in _WIN_RESERVED_NAMES
    )


def normalize_zip_entry(member: zipfile.ZipInfo | str) -> str:
    """Validate a ZIP member and return a portable relative path."""
    if isinstance(member, zipfile.ZipInfo):
        raw_name = member.filename
        file_type = stat.S_IFMT(member.external_attr >> 16)
        if file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR):
            raise ValueError(f"Unsupported archive entry type: {raw_name}")
    else:
        raw_name = member

    if "\x00" in raw_name or len(raw_name) > _MAX_PATH_LEN:
        raise ValueError(f"Unsafe archive path: {raw_name!r}")
    portable = raw_name.replace("\\", "/")
    if portable.startswith("/") or _WIN_DRIVE_RE.match(portable):
        raise ValueError(f"Archive path escapes root directory: {raw_name}")

    parts: list[str] = []
    for part in portable.split("/"):
        if not part or part == ".":
            continue
        if part == ".." or not is_safe_path_component(part):
            raise ValueError(f"Unsafe archive path component: {raw_name}")
        parts.append(part)
        if len(parts) > _MAX_PATH_DEPTH:
            raise ValueError(f"Archive path exceeds maximum depth: {raw_name}")
    return "/".join(parts)


def _check_compression(member: zipfile.ZipInfo) -> None:
    if member.compress_type not in _ALLOWED_COMPRESS_TYPES:
        raise ValueError(
            f"Unsupported archive compression method ({member.compress_type}): "
            f"{member.filename}"
        )


def safe_extract_zip(
    zf: zipfile.ZipFile,
    dest_dir: Path,
    *,
    entry_filter: Callable[[str], bool] | None = None,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> list[str]:
    """Validate all selected members before extracting them safely."""
    members = zf.infolist()
    if len(members) > max_entries:
        raise ValueError(f"Archive contains too many entries ({len(members)}).")

    plan: list[tuple[zipfile.ZipInfo, str, bool]] = []
    seen_files: set[str] = set()
    seen_dirs: dict[str, str] = {}
    declared_total = 0

    for member in members:
        name = normalize_zip_entry(member)
        if not name or (entry_filter is not None and not entry_filter(name)):
            continue
        is_dir = member.is_dir() or member.filename.endswith(("/", "\\"))
        key = name.casefold()
        parent_parts = name.split("/")[:-1]
        for idx in range(1, len(parent_parts) + 1):
            parent_key = "/".join(parent_parts[:idx]).casefold()
            if parent_key in seen_files:
                raise ValueError(f"Archive file/directory conflict: {name}")
            previous = seen_dirs.get(parent_key)
            parent_name = "/".join(parent_parts[:idx])
            if previous is not None and previous != parent_name:
                raise ValueError(f"Case-conflicting archive directory: {name}")
            seen_dirs[parent_key] = parent_name
        if is_dir:
            if key in seen_files:
                raise ValueError(f"Archive file/directory conflict: {name}")
            previous = seen_dirs.get(key)
            if previous is not None and previous != name:
                raise ValueError(f"Case-conflicting archive directory: {name}")
            seen_dirs[key] = name
        else:
            _check_compression(member)
            if key in seen_files or key in seen_dirs:
                raise ValueError(f"Duplicate or conflicting archive entry: {name}")
            if member.file_size > max_file_bytes:
                raise ValueError(f"Archive entry exceeds size limit: {member.filename}")
            declared_total += member.file_size
            if declared_total > max_total_bytes:
                raise ValueError("Archive total uncompressed size exceeds limit.")
            seen_files.add(key)
        plan.append((member, name, is_dir))

    if dest_dir.is_symlink():
        raise ValueError(f"Refusing to extract into symlink: {dest_dir}")
    root = dest_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    total_read = 0
    for member, name, is_dir in plan:
        target = root.joinpath(*name.split("/"))
        current = root
        for part in name.split("/"):
            current /= part
            if current.is_symlink():
                raise ValueError(f"Refusing to write through symlink: {current}")
        if not target.resolve().is_relative_to(root):
            raise ValueError(f"Archive path escapes root directory: {member.filename}")
        if is_dir:
            target.mkdir(parents=True, exist_ok=True)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        file_read = 0
        with zf.open(member, "r") as src, target.open("wb") as dst:
            while chunk := src.read(_CHUNK_SIZE):
                file_read += len(chunk)
                total_read += len(chunk)
                if (
                    file_read > max_file_bytes
                    or total_read > max_total_bytes
                ):
                    raise ValueError(f"Archive entry exceeds size limit: {member.filename}")
                dst.write(chunk)
    return [name for _, name, is_dir in plan if not is_dir]


def _force_rmtree(root: Path) -> None:
    """Remove a directory tree after making read-only entries writable."""
    try:
        shutil.rmtree(root)
        return
    except PermissionError:
        pass

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            continue
        if stat.S_ISLNK(mode):
            continue

        is_dir = stat.S_ISDIR(mode)
        try:
            os.chmod(current, mode | (stat.S_IRWXU if is_dir else stat.S_IWUSR))
        except OSError:
            pass
        if is_dir:
            try:
                with os.scandir(current) as entries:
                    stack.extend(Path(entry.path) for entry in entries)
            except OSError:
                pass
    shutil.rmtree(root)


@contextmanager
def staging_dir(
    parent: Path,
    prefix: str,
    *,
    backup_name: str = "backup",
) -> Iterator[tuple[Path, Path]]:
    """Create a same-filesystem staging directory, preserving failed rollbacks."""
    parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=parent)).resolve()
    preserve = False
    try:
        yield root, root / backup_name
    except RollbackError:
        preserve = True
        raise
    finally:
        if not preserve and root.exists():
            try:
                _force_rmtree(root)
            except OSError as exc:
                _LOGGER.warning(
                    "Failed to clean up staging directory %s: %s", root, exc
                )


@contextmanager
def replace_dir_with_rollback(
    staged_dir: Path,
    target_dir: Path,
    *,
    backup_dir: Path | None,
    label: str = "Directory",
) -> Iterator[None]:
    """Replace a directory and restore its previous contents if the operation fails."""
    moved_existing = False
    installed = False
    if target_dir.exists() or target_dir.is_symlink():
        if backup_dir is None:
            raise FileExistsError(f"{target_dir} already exists.")
        if backup_dir.exists() or backup_dir.is_symlink():
            raise FileExistsError(f"Backup path already exists: {backup_dir}")
        backup_dir.parent.mkdir(parents=True, exist_ok=True)
        target_dir.replace(backup_dir)
        moved_existing = True

    try:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        staged_dir.replace(target_dir)
        installed = True
        yield
    except BaseException as apply_error:
        undo_error: BaseException | None = None
        if installed:
            try:
                target_dir.replace(staged_dir)
            except BaseException as exc:
                undo_error = exc
                _LOGGER.warning("Failed to undo %s at %s: %s", label, target_dir, exc)

        if moved_existing and backup_dir is not None:
            rollback_error: BaseException | str | None = None
            try:
                if target_dir.exists() or target_dir.is_symlink():
                    rollback_error = undo_error or "the target path still exists"
                else:
                    backup_dir.replace(target_dir)
                    moved_existing = False
            except BaseException as exc:
                rollback_error = exc
            if moved_existing:
                _LOGGER.critical(
                    "%s replacement and rollback both failed; previous %s remains at %s: %s",
                    label,
                    label,
                    backup_dir,
                    rollback_error,
                )
                raise RollbackError(
                    f"{label} replacement failed and the previous {label} "
                    f"must be restored from {backup_dir}"
                ) from apply_error
        elif undo_error is not None:
            raise RuntimeError(
                f"{label} rollback failed while removing newly installed path "
                f"{target_dir}: {undo_error}"
            ) from apply_error
        raise
