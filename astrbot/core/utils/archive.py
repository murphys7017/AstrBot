"""Small, shared safety primitives for ZIP archives."""

from __future__ import annotations

import re
import stat
import zipfile
from collections.abc import Callable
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
