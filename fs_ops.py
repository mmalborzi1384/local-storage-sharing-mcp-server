import fnmatch
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import doc_reader

DEFAULT_IGNORED_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
    ".tox",
    ".eggs",
}
DEFAULT_IGNORED_FILES = {".DS_Store", "Thumbs.db"}

SAFE_ENV_TEMPLATES = {
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
}

SECRET_EXACT_NAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".htpasswd",
    "credentials.json",
    ".ngrok.yml",
    ".cf_token",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
}

SECRET_GLOB_PATTERNS = (
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.kdbx",
    "id_rsa.*",
    "id_ed25519.*",
    "id_ecdsa*",
    "id_dsa*",
    "service-account*.json",
)

MAX_BACKUP_BYTES = 2 * 1024 * 1024
MAX_HISTORY_ENTRIES = 50
MAX_GREP_FILE_BYTES = 1024 * 1024
MAX_GREP_DOC_BYTES = 5 * 1024 * 1024

is_extractable_document = doc_reader.is_extractable_document
is_fast_extractable_document = doc_reader.is_fast_extractable_document
is_image_file = doc_reader.is_image_file
is_visually_viewable = doc_reader.is_visually_viewable
get_pdf_page_count = doc_reader.get_pdf_page_count
view_file_visually = doc_reader.view_file_visually
get_document_format = doc_reader.get_document_format
supported_document_formats_str = doc_reader.supported_document_formats_str


def is_secret_path(rel_posix: str) -> bool:
    """Return True if any segment or filename matches sensitive secret patterns."""
    cleaned = rel_posix.strip("/")
    if not cleaned or cleaned == ".":
        return False

    parts = cleaned.split("/")
    filename = parts[-1].lower()
    if filename in SAFE_ENV_TEMPLATES:
        return False

    for part in parts:
        pl = part.lower()
        if pl in SECRET_EXACT_NAMES and pl not in SAFE_ENV_TEMPLATES:
            return True
        if any(fnmatch.fnmatch(pl, pat) for pat in SECRET_GLOB_PATTERNS):
            if pl not in SAFE_ENV_TEMPLATES:
                return True
    return False


class GitIgnoreMatcher:
    """Lightweight mtime-cached .gitignore matcher for a shared root folder."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cached_root: Path | None = None
        self._cached_mtime: float | None = None
        self._rules: list[tuple[bool, bool, bool, str]] = []

    def _load_rules(self, root: Path) -> list[tuple[bool, bool, bool, str]]:
        gi_path = root / ".gitignore"
        try:
            st = gi_path.stat()
            mtime = st.st_mtime
        except OSError:
            with self._lock:
                self._cached_root = root
                self._cached_mtime = None
                self._rules = []
            return []

        with self._lock:
            if self._cached_root == root and self._cached_mtime == mtime:
                return self._rules

        parsed: list[tuple[bool, bool, bool, str]] = []
        try:
            for raw in gi_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                negated = False
                if line.startswith("!"):
                    negated = True
                    line = line[1:].strip()
                if not line:
                    continue
                dir_only = line.endswith("/")
                if dir_only:
                    line = line.rstrip("/")
                anchored = line.startswith("/")
                if anchored:
                    line = line.lstrip("/")
                if line:
                    parsed.append((negated, dir_only, anchored, line))
        except OSError:
            parsed = []

        with self._lock:
            self._cached_root = root
            self._cached_mtime = mtime
            self._rules = parsed
        return parsed

    @staticmethod
    def _match_rule(rel_posix: str, is_dir: bool, dir_only: bool, anchored: bool, pattern: str) -> bool:
        if dir_only and not is_dir:
            parts = rel_posix.split("/")[:-1]
            if not anchored and "/" not in pattern:
                return any(fnmatch.fnmatch(p, pattern) for p in parts)
            prefix = pattern.rstrip("/") + "/"
            return rel_posix.startswith(prefix)

        if anchored or "/" in pattern:
            clean_pat = pattern.lstrip("/")
            if fnmatch.fnmatch(rel_posix, clean_pat):
                return True
            if is_dir and rel_posix.startswith(clean_pat + "/"):
                return True
            return False

        parts = rel_posix.split("/")
        if is_dir:
            return any(fnmatch.fnmatch(p, pattern) for p in parts)
        return fnmatch.fnmatch(parts[-1], pattern) or any(fnmatch.fnmatch(p, pattern) for p in parts[:-1])

    def is_ignored(self, root: Path, rel_posix: str, is_dir: bool, respect_gitignore: bool = True) -> bool:
        cleaned = rel_posix.strip("/")
        if not cleaned or cleaned == ".":
            return False

        parts = cleaned.split("/")
        if any(p in DEFAULT_IGNORED_DIRS for p in (parts if is_dir else parts[:-1])):
            return True
        if not is_dir and parts[-1] in DEFAULT_IGNORED_FILES:
            return True

        if not respect_gitignore:
            return False

        rules = self._load_rules(root)
        ignored = False
        for negated, dir_only, anchored, pattern in rules:
            if self._match_rule(cleaned, is_dir, dir_only, anchored, pattern):
                ignored = not negated
        return ignored


gitignore_matcher = GitIgnoreMatcher()


def resolve_safe(root: Path | None, rel_path: str = ".", *, block_secrets: bool = True) -> Path:
    if root is None:
        raise ValueError("No folder is currently shared.")

    resolved_root = root.resolve()
    cleaned = (rel_path or ".").strip().replace("\\", "/")
    if cleaned in ("", ".", "/"):
        return resolved_root

    if cleaned.startswith("/"):
        abs_candidate = Path(cleaned).resolve()
        if abs_candidate.is_relative_to(resolved_root):
            target = abs_candidate
        else:
            stripped = cleaned.lstrip("/")
            if not stripped:
                return resolved_root
            target = (resolved_root / stripped).resolve()
            cleaned = stripped
    else:
        target = (resolved_root / cleaned).resolve()

    if not target.is_relative_to(resolved_root):
        raise PermissionError("Access outside the shared folder is not allowed.")

    if not target.exists():
        parts = cleaned.split("/", 1)
        if len(parts) == 2 and parts[0] == resolved_root.name:
            alt = (resolved_root / parts[1]).resolve()
            if alt.is_relative_to(resolved_root) and alt.exists():
                target = alt

    if block_secrets and target != resolved_root:
        rel_posix = target.relative_to(resolved_root).as_posix()
        if is_secret_path(rel_posix):
            raise PermissionError(
                f"Access to sensitive file '{rel_posix}' is blocked by Secret Shield "
                "(run 'secrets off' in CLI to allow)."
            )

    return target


@dataclass
class MountEntry:
    alias: str
    path: Path
    kind: str  # "dir" or "file"
    mode: str = "ro"  # "ro" or "rw"
    excluded: list[str] = field(default_factory=list)


def rel_is_excluded(rel: str, excluded) -> bool:
    """True if a mount-relative POSIX path equals or lives inside an excluded subpath."""
    clean = (rel or "").replace("\\", "/").strip("/")
    if not clean or clean == ".":
        return False
    for item in excluded or ():
        ex = str(item).replace("\\", "/").strip("/")
        if ex and (clean == ex or clean.startswith(ex + "/")):
            return True
    return False


class MountManager:
    """Thread-safe manager for multiple directory and single-file mounts."""

    def __init__(self):
        self._lock = threading.RLock()
        self._mounts: list[MountEntry] = []

    @staticmethod
    def _sanitize_alias(raw_name: str) -> str:
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name.strip()).strip("_")
        return name or "mount"

    def _unique_alias(self, base: str, exclude_path: Path | None = None) -> str:
        taken = {
            m.alias
            for m in self._mounts
            if exclude_path is None or m.path != exclude_path
        }
        if base not in taken:
            return base
        idx = 2
        while f"{base}-{idx}" in taken:
            idx += 1
        return f"{base}-{idx}"

    def clear(self) -> None:
        with self._lock:
            self._mounts.clear()

    def list_mounts(self) -> list[MountEntry]:
        with self._lock:
            return [MountEntry(m.alias, m.path, m.kind, m.mode, list(m.excluded)) for m in self._mounts]

    def primary(self) -> MountEntry | None:
        with self._lock:
            for m in self._mounts:
                if m.kind == "dir":
                    return MountEntry(m.alias, m.path, m.kind, m.mode, list(m.excluded))
            if self._mounts:
                m = self._mounts[0]
                return MountEntry(m.alias, m.path, m.kind, m.mode, list(m.excluded))
            return None

    def add(self, raw_path: Path, alias: str | None = None, mode: str = "ro") -> MountEntry:
        resolved = raw_path.expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Path '{resolved}' does not exist.")
        kind = "dir" if resolved.is_dir() else "file"
        norm_mode = "rw" if str(mode).lower() == "rw" else "ro"

        with self._lock:
            for m in self._mounts:
                if m.path == resolved:
                    m.mode = norm_mode
                    if alias:
                        m.alias = self._unique_alias(self._sanitize_alias(alias), exclude_path=resolved)
                    return MountEntry(m.alias, m.path, m.kind, m.mode, list(m.excluded))

            base_alias = self._sanitize_alias(alias or resolved.name)
            unique = self._unique_alias(base_alias)
            entry = MountEntry(alias=unique, path=resolved, kind=kind, mode=norm_mode)
            self._mounts.append(entry)
            return MountEntry(entry.alias, entry.path, entry.kind, entry.mode, list(entry.excluded))

    def set_primary(self, raw_path: Path, mode: str = "ro") -> MountEntry:
        resolved = raw_path.expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Path '{resolved}' does not exist.")
        kind = "dir" if resolved.is_dir() else "file"
        norm_mode = "rw" if str(mode).lower() == "rw" else "ro"

        with self._lock:
            if not self._mounts:
                return self.add(resolved, mode=norm_mode)
            kept_excluded: list[str] = []
            for m in self._mounts:
                if m.path == resolved:
                    kept_excluded = list(m.excluded)
            # Replace first mount while keeping other mounts intact
            self._mounts = [m for i, m in enumerate(self._mounts) if i != 0 and m.path != resolved]
            unique = self._unique_alias(self._sanitize_alias(resolved.name))
            entry = MountEntry(alias=unique, path=resolved, kind=kind, mode=norm_mode, excluded=kept_excluded)
            self._mounts.insert(0, entry)
            return MountEntry(entry.alias, entry.path, entry.kind, entry.mode, list(entry.excluded))

    def remove(self, alias_or_idx: str) -> tuple[bool, str]:
        target = (alias_or_idx or "").strip()
        with self._lock:
            if not self._mounts:
                return False, "هیچ پوشه یا فایلی متصل نیست."
            if target.isdigit():
                idx = int(target) - 1
                if 0 <= idx < len(self._mounts):
                    removed = self._mounts.pop(idx)
                    return True, f"دسترسی '{removed.alias}' ({removed.path}) حذف شد."
                return False, f"شماره {target} در لیست mountها وجود ندارد."
            for idx, m in enumerate(self._mounts):
                if m.alias == target:
                    removed = self._mounts.pop(idx)
                    return True, f"دسترسی '{removed.alias}' ({removed.path}) حذف شد."
            return False, f"mount با نام '{target}' پیدا نشد."

    def set_mode(self, alias: str | None, mode: str) -> tuple[bool, str]:
        norm_mode = "rw" if str(mode).lower() == "rw" else "ro"
        with self._lock:
            if not self._mounts:
                return False, "هیچ پوشه یا فایلی متصل نیست."
            if alias == "all":
                for m in self._mounts:
                    m.mode = norm_mode
                return True, f"حالت همه mountها ({len(self._mounts)} مورد) روی {norm_mode.upper()} تنظیم شد."
            if alias is None:
                if norm_mode == "ro":
                    for m in self._mounts:
                        m.mode = "ro"
                    return True, "همه mountها به حالت امن READ-ONLY تغییر کردند."
                self._mounts[0].mode = "rw"
                return True, f"حالت '{self._mounts[0].alias}' روی READ-WRITE تنظیم شد."
            if alias.isdigit():
                idx = int(alias) - 1
                if 0 <= idx < len(self._mounts):
                    self._mounts[idx].mode = norm_mode
                    return True, f"حالت '{self._mounts[idx].alias}' روی {norm_mode.upper()} تنظیم شد."
            for m in self._mounts:
                if m.alias == alias:
                    m.mode = norm_mode
                    return True, f"حالت '{m.alias}' روی {norm_mode.upper()} تنظیم شد."
            return False, f"mount با نام '{alias}' پیدا نشد."

    def _find(self, alias_or_idx: str) -> MountEntry | None:
        target = (alias_or_idx or "").strip()
        if target.isdigit():
            idx = int(target) - 1
            if 0 <= idx < len(self._mounts):
                return self._mounts[idx]
            return None
        for m in self._mounts:
            if m.alias == target:
                return m
        return None

    @staticmethod
    def _clean_rel(raw: str) -> str:
        rel = str(raw or "").strip().replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("مسیر نسبی نمی‌تواند شامل '..' باشد.")
        return "/".join(parts)

    def exclude(self, alias_or_idx: str, rel_path: str) -> tuple[bool, str]:
        """Unmount (hide + deny) a subfolder/file inside an existing directory mount."""
        with self._lock:
            mount = self._find(alias_or_idx)
            if mount is None:
                return False, f"mount با نام '{alias_or_idx}' پیدا نشد."
            if mount.kind == "file":
                return False, f"'{mount.alias}' یک فایل تکی است و زیرمسیر ندارد."
            try:
                rel = self._clean_rel(rel_path)
            except ValueError as exc:
                return False, str(exc)
            if not rel:
                return False, "برای جداکردن کل mount از دستور unmount <alias|n> بدون زیرمسیر استفاده کنید."
            try:
                target = resolve_safe(mount.path, rel, block_secrets=False)
            except (ValueError, PermissionError, OSError) as exc:
                return False, str(exc)
            if target == mount.path:
                return False, "ریشه mount قابل exclude نیست."
            if not target.exists():
                return False, f"مسیر '{rel}' داخل '{mount.alias}' وجود ندارد."
            rel_posix = target.relative_to(mount.path).as_posix()
            if rel_is_excluded(rel_posix, mount.excluded):
                return False, f"'{rel_posix}' از قبل در '{mount.alias}' unmount شده است."
            mount.excluded.append(rel_posix)
            mount.excluded.sort()
            return True, f"مسیر '{rel_posix}' از mount '{mount.alias}' جدا (unmount) شد."

    def include(self, alias_or_idx: str, rel_path: str) -> tuple[bool, str]:
        """Restore access to a previously excluded subfolder/file inside a directory mount."""
        with self._lock:
            mount = self._find(alias_or_idx)
            if mount is None:
                return False, f"mount با نام '{alias_or_idx}' پیدا نشد."
            if mount.kind == "file":
                return False, f"'{mount.alias}' یک فایل تکی است و زیرمسیر ندارد."
            try:
                rel = self._clean_rel(rel_path)
            except ValueError as exc:
                return False, str(exc)
            if not rel:
                return False, "استفاده: include <alias|n> <subpath>"
            try:
                rel_posix = resolve_safe(mount.path, rel, block_secrets=False).relative_to(mount.path).as_posix()
            except (ValueError, PermissionError, OSError) as exc:
                return False, str(exc)
            removed = [e for e in mount.excluded if e == rel_posix or e.startswith(rel_posix + "/")]
            if not removed:
                return False, f"'{rel_posix}' در لیست unmount شده‌های '{mount.alias}' نیست."
            mount.excluded = [e for e in mount.excluded if e not in removed]
            return True, f"دسترسی به '{rel_posix}' در mount '{mount.alias}' برگردانده شد."

    def _assert_visible(self, mount: MountEntry, target: Path) -> None:
        if not mount.excluded or target is None or target == mount.path:
            return
        try:
            rel = target.relative_to(mount.path).as_posix()
        except ValueError:
            return
        if rel_is_excluded(rel, mount.excluded):
            raise PermissionError(
                f"'{rel}' is unmounted (excluded) from '{mount.alias}'. "
                f"Run 'include {mount.alias} {rel}' in CLI to restore access."
            )

    def to_profile_dicts(self) -> list[dict]:
        with self._lock:
            return [
                {"alias": m.alias, "path": str(m.path), "mode": m.mode, "excluded": list(m.excluded)}
                for m in self._mounts
            ]

    def load_profile_dicts(self, items: list[dict]) -> list[str]:
        warnings: list[str] = []
        with self._lock:
            self._mounts.clear()
            for item in items:
                raw_path = Path(str(item.get("path", "")))
                alias = item.get("alias")
                mode = item.get("mode", "ro")
                try:
                    self.add(raw_path, alias=alias, mode=mode)
                except OSError as exc:
                    warnings.append(f"{raw_path}: {exc}")
                    continue
                stored = None
                for m in self._mounts:
                    if m.path == raw_path.expanduser().resolve():
                        stored = m
                        break
                if stored is None:
                    continue
                excluded_raw = item.get("excluded")
                if isinstance(excluded_raw, list):
                    for raw in excluded_raw:
                        try:
                            rel = self._clean_rel(str(raw))
                        except ValueError:
                            continue
                        if rel and not rel_is_excluded(rel, stored.excluded):
                            stored.excluded.append(rel)
                    stored.excluded.sort()
        return warnings

    def resolve(self, rel_path: str = ".", *, block_secrets: bool = True) -> tuple[MountEntry | None, Path | None]:
        with self._lock:
            mounts = list(self._mounts)

        if not mounts:
            raise ValueError("No folder or file is currently shared.")

        cleaned = (rel_path or ".").strip().replace("\\", "/")
        if cleaned in ("", ".", "/"):
            if len(mounts) == 1 and mounts[0].kind == "dir":
                return mounts[0], mounts[0].path
            return None, None

        # Check absolute path inside a mounted directory or matching a mounted file
        if cleaned.startswith("/"):
            abs_candidate = Path(cleaned).resolve()
            for m in mounts:
                if m.kind == "file" and abs_candidate == m.path:
                    return m, m.path
                if m.kind == "dir" and abs_candidate.is_relative_to(m.path):
                    rel_sub = abs_candidate.relative_to(m.path).as_posix()
                    target = resolve_safe(m.path, rel_sub, block_secrets=block_secrets)
                    self._assert_visible(m, target)
                    return m, target

        stripped = cleaned.lstrip("/")
        if not stripped:
            if len(mounts) == 1 and mounts[0].kind == "dir":
                return mounts[0], mounts[0].path
            return None, None

        first, _, rest = stripped.partition("/")
        for m in mounts:
            if first == m.alias:
                if m.kind == "file":
                    if rest and rest not in (".", ""):
                        raise ValueError(f"'{m.alias}' is a single-file mount, not a directory.")
                    # Explicitly mounted single files bypass Secret Shield because user explicitly shared them
                    return m, m.path
                target = resolve_safe(m.path, rest or ".", block_secrets=block_secrets)
                self._assert_visible(m, target)
                return m, target

        # Single-mount or default fallback to first directory mount
        for m in mounts:
            if m.kind == "dir":
                target = resolve_safe(m.path, stripped, block_secrets=block_secrets)
                self._assert_visible(m, target)
                return m, target

        # If only single-file mounts exist, check if stripped matches filename
        if len(mounts) == 1 and mounts[0].kind == "file":
            if stripped == mounts[0].path.name:
                return mounts[0], mounts[0].path
            raise PermissionError("Access outside the shared file is not allowed.")

        raise ValueError(f"Path '{rel_path}' did not match any mounted folder or file.")


def is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample[:8192]


def is_binary_file(path: Path) -> bool:
    with path.open("rb") as f:
        return is_binary_bytes(f.read(8192))


def stream_read_file(
    target: Path,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = 200_000,
) -> tuple[str, dict]:
    """Stream a UTF-8 text file line-by-line without loading huge files into RAM."""
    if start_line is not None and int(start_line) < 1:
        start_line = 1
    s = int(start_line) if start_line is not None else 1
    e = int(end_line) if end_line is not None else None
    if e is not None and e < s:
        return f"Error: Invalid line range {s}-{e}.", {"error": True}

    collected: list[str] = []
    char_count = 0
    truncated = False
    total_lines = 0

    with target.open("r", encoding="utf-8", errors="replace") as f:
        for line_no, line in enumerate(f, 1):
            total_lines = line_no
            if line_no < s:
                continue
            if e is not None and line_no > e:
                continue
            if not truncated:
                remaining = max_chars - char_count
                if remaining <= 0:
                    truncated = True
                elif len(line) > remaining:
                    collected.append(line[:remaining])
                    char_count += remaining
                    truncated = True
                else:
                    collected.append(line)
                    char_count += len(line)

    if total_lines == 0:
        return "", {"total_lines": 0, "truncated": False}

    if s > total_lines:
        return f"Error: Line range {s}-{e or total_lines} is out of bounds (file has {total_lines} lines).", {
            "error": True,
            "total_lines": total_lines,
        }

    text = "".join(collected)
    if truncated:
        text += (
            f"\n\n... [truncated at {max_chars} chars; total lines: {total_lines}. "
            "Use start_line and end_line to read further.]"
        )
    return text, {"total_lines": total_lines, "truncated": truncated}


def read_file_content(
    target: Path,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = 200_000,
) -> tuple[str, dict]:
    """Read a UTF-8 text file or extract readable text from supported documents."""
    if doc_reader.is_extractable_document(target):
        try:
            return doc_reader.read_document(
                target, start_line=start_line, end_line=end_line, max_chars=max_chars
            )
        except Exception as exc:
            return f"Error: Failed to read document '{target.name}': {exc}", {"error": True}

    if doc_reader.is_image_file(target):
        return (
            f"Error: '{target.name}' is an image file ({target.suffix.lower()}). "
            f"Call view_file(path='{target.name}') to inspect it visually.",
            {"error": True, "binary": True},
        )

    if is_binary_file(target):
        ext_label = target.suffix.lower() or "unknown"
        return (
            f"Error: '{target.name}' appears to be a binary file ({ext_label}) and cannot be read as text. "
            f"Supported document formats: {doc_reader.supported_document_formats_str()} (plus all UTF-8 text/code files).",
            {"error": True, "binary": True},
        )

    return stream_read_file(target, start_line=start_line, end_line=end_line, max_chars=max_chars)


def atomic_write_text(target: Path, content: str) -> None:
    """Write text atomically using a temp file in the same directory + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = None
    if target.exists():
        try:
            existing_mode = target.stat().st_mode
        except OSError:
            pass

    fd, tmp_path_str = tempfile.mkstemp(prefix=".lss_tmp_", dir=str(target.parent))
    tmp_path = Path(tmp_path_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class BackupEntry:
    id: int
    timestamp: str
    op: str
    rel_path: str
    existed_before: bool
    old_bytes: bytes | None
    abs_root: Path | None = None
    dst_rel_path: str | None = None
    dst_existed_before: bool = False
    dst_old_bytes: bytes | None = None
    was_dir: bool = False


class ChangeHistory:
    """Thread-safe in-memory undo stack for AI file mutations across all mounts."""

    def __init__(self, max_entries: int = MAX_HISTORY_ENTRIES):
        self._lock = threading.Lock()
        self._entries: deque[BackupEntry] = deque(maxlen=max_entries)
        self._next_id = 1

    @staticmethod
    def _read_backup_bytes(path: Path) -> tuple[bool, bytes | None, bool]:
        if not path.exists():
            return False, None, False
        if path.is_dir():
            return True, None, True
        try:
            if path.stat().st_size <= MAX_BACKUP_BYTES:
                return True, path.read_bytes(), False
            return True, None, False
        except OSError:
            return True, None, False

    def record_write(self, root: Path, target: Path, op: str = "write") -> None:
        resolved_root = root.resolve()
        rel = target.name if target.resolve() == resolved_root else target.resolve().relative_to(resolved_root).as_posix()
        base_dir = resolved_root.parent if target.resolve() == resolved_root else resolved_root
        existed, old_bytes, was_dir = self._read_backup_bytes(target)
        with self._lock:
            self._entries.append(
                BackupEntry(
                    id=self._next_id,
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                    op=op,
                    rel_path=rel,
                    existed_before=existed,
                    old_bytes=old_bytes,
                    abs_root=base_dir,
                    was_dir=was_dir,
                )
            )
            self._next_id += 1

    def record_delete(self, root: Path, target: Path) -> None:
        self.record_write(root, target, op="delete")

    def record_mkdir(self, root: Path, target: Path) -> None:
        resolved_root = root.resolve()
        rel = target.resolve().relative_to(resolved_root).as_posix()
        existed, _, was_dir = self._read_backup_bytes(target)
        with self._lock:
            self._entries.append(
                BackupEntry(
                    id=self._next_id,
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                    op="mkdir",
                    rel_path=rel,
                    existed_before=existed,
                    old_bytes=None,
                    abs_root=resolved_root,
                    was_dir=was_dir,
                )
            )
            self._next_id += 1

    def record_move(self, root: Path, src: Path, dst: Path) -> None:
        resolved_root = root.resolve()
        rel_src = src.resolve().relative_to(resolved_root).as_posix()
        rel_dst = dst.resolve().relative_to(resolved_root).as_posix()
        dst_existed, dst_bytes, _ = self._read_backup_bytes(dst)
        with self._lock:
            self._entries.append(
                BackupEntry(
                    id=self._next_id,
                    timestamp=datetime.now().strftime("%H:%M:%S"),
                    op="move",
                    rel_path=rel_src,
                    existed_before=True,
                    old_bytes=None,
                    abs_root=resolved_root,
                    dst_rel_path=rel_dst,
                    dst_existed_before=dst_existed,
                    dst_old_bytes=dst_bytes,
                )
            )
            self._next_id += 1

    def list_entries(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "id": e.id,
                    "timestamp": e.timestamp,
                    "op": e.op,
                    "rel_path": e.rel_path,
                    "dst_rel_path": e.dst_rel_path,
                }
                for e in self._entries
            ]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def undo_last(self, root: Path | None = None) -> tuple[bool, str]:
        with self._lock:
            if not self._entries:
                return False, "تاریخچه تغییرات خالی است؛ موردی برای بازگردانی وجود ندارد."
            entry = self._entries.pop()

        base = entry.abs_root or root
        if base is None:
            return False, "هیچ پوشه‌ای فعال نیست."
        resolved_root = base.resolve()

        target = (resolved_root / entry.rel_path).resolve()
        if not target.is_relative_to(resolved_root):
            return False, "مسیر نامعتبر در تاریخچه."

        try:
            if entry.op in ("write", "edit"):
                if not entry.existed_before:
                    if target.is_file():
                        target.unlink()
                    return True, f"فایل جدید '{entry.rel_path}' حذف شد (Undo {entry.op})."
                if entry.old_bytes is None:
                    return False, f"بکاپ '{entry.rel_path}' به دلیل حجم بالای ۲ مگابایت ذخیره نشده بود."
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(entry.old_bytes)
                return True, f"محتوای قبلی '{entry.rel_path}' بازگردانی شد (Undo {entry.op})."

            if entry.op == "delete":
                if entry.was_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    return True, f"پوشه '{entry.rel_path}' دوباره ساخته شد."
                if entry.old_bytes is None:
                    return False, f"بکاپ '{entry.rel_path}' موجود نیست (فایل بزرگ‌تر از ۲ مگابایت بوده است)."
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(entry.old_bytes)
                return True, f"فایل حذف‌شده '{entry.rel_path}' بازگردانی شد."

            if entry.op == "mkdir":
                if not entry.existed_before and target.is_dir():
                    try:
                        target.rmdir()
                        return True, f"پوشه ساخته‌شده '{entry.rel_path}' حذف شد."
                    except OSError:
                        return False, f"پوشه '{entry.rel_path}' خالی نیست و حذف نشد."
                return True, f"تغییری روی '{entry.rel_path}' نیاز نبود."

            if entry.op == "move" and entry.dst_rel_path:
                dst = (resolved_root / entry.dst_rel_path).resolve()
                if not dst.is_relative_to(resolved_root):
                    return False, "مسیر مقصد نامعتبر است."
                if dst.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(target))
                if entry.dst_existed_before and entry.dst_old_bytes is not None:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(entry.dst_old_bytes)
                return True, f"جابه‌جایی '{entry.rel_path} -> {entry.dst_rel_path}' برگردانده شد."

            return False, f"عملیات '{entry.op}' قابل بازگردانی نیست."
        except OSError as exc:
            return False, f"خطا در بازگردانی: {exc}"


class AgentBridge:
    """Pure In-Memory AI-to-AI review bridge with live Condition wakeup (zero files on disk)."""

    VALID_VERDICTS = {"approved", "changes_requested", "comment"}

    def __init__(self, *_args, **_kwargs):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._messages: list[dict] = []
        self._next_id = 1
        self._attached_chat: Path | None = None
        self.enabled = True

    def attach_chat(self, raw_path: Path) -> Path:
        resolved = raw_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Chat transcript '{resolved}' does not exist or is not a file.")
        with self._lock:
            self._attached_chat = resolved
        return resolved

    def detach_chat(self) -> None:
        with self._lock:
            self._attached_chat = None

    def get_attached_chat(self) -> Path | None:
        with self._lock:
            return self._attached_chat

    def post(
        self,
        message: str,
        *,
        sender: str = "web-reviewer",
        topic: str = "review",
        verdict: str | None = None,
        reply_to: int | None = None,
        git_context: str | None = None,
    ) -> dict:
        clean_msg = (message or "").strip()
        if not clean_msg:
            raise ValueError("Message cannot be empty.")

        norm_verdict = None
        if verdict is not None:
            v = str(verdict).strip().lower()
            if v in self.VALID_VERDICTS:
                norm_verdict = v

        with self._cond:
            entry = {
                "id": self._next_id,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "sender": (sender or "web-reviewer").strip()[:64],
                "topic": (topic or "review").strip()[:64],
                "verdict": norm_verdict,
                "reply_to": int(reply_to) if reply_to is not None else None,
                "message": clean_msg,
                "git_context": git_context,
            }
            self._next_id += 1
            self._messages.append(entry)
            self._cond.notify_all()
            return dict(entry)

    def read(self, *, since_id: int = 0, limit: int = 20) -> dict:
        with self._lock:
            filtered = [dict(m) for m in self._messages if int(m.get("id", 0)) > int(since_id)]
            cap = max(1, min(int(limit), 100))
            sliced = filtered[-cap:]
            return {
                "storage": "RAM (in-memory)",
                "attached_chat": str(self._attached_chat) if self._attached_chat else None,
                "total_messages": len(self._messages),
                "returned": len(sliced),
                "messages": sliced,
            }

    def wait_for_reply(
        self,
        *,
        since_id: int = 0,
        timeout_seconds: int = 180,
        ignore_sender: str | None = "local-agent",
    ) -> dict:
        timeout = max(1, min(int(timeout_seconds), 300))
        deadline = time.monotonic() + timeout

        def _matching_locked() -> list[dict]:
            return [
                dict(m)
                for m in self._messages
                if int(m.get("id", 0)) > int(since_id)
                and (ignore_sender is None or m.get("sender") != ignore_sender)
            ]

        with self._cond:
            matched = _matching_locked()
            while not matched:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                matched = _matching_locked()

            return {
                "received": bool(matched),
                "timed_out": not bool(matched),
                "total_messages": len(self._messages),
                "messages": matched,
            }

    def clear(self) -> None:
        with self._cond:
            self._messages.clear()
            self._next_id = 1
            self._cond.notify_all()

    def export_markdown(self, dest_path: Path) -> Path:
        resolved = dest_path.expanduser().resolve()
        with self._lock:
            msgs = [dict(m) for m in self._messages]
            chat_path = self._attached_chat

        lines = [
            "# AI Agent Communication Bridge (Exported)",
            "",
            f"> Attached Agent Chat: `{chat_path}`" if chat_path else "> Attached Agent Chat: *(none)*",
            "",
        ]
        if not msgs:
            lines.append("*(No messages recorded.)*")
        else:
            for m in msgs:
                mid = m.get("id", "?")
                ts = m.get("timestamp", "")
                sender = m.get("sender", "unknown")
                topic = m.get("topic", "review")
                verdict = m.get("verdict")
                reply_to = m.get("reply_to")
                verdict_note = f" | verdict: {verdict}" if verdict else ""
                reply_note = f" (reply to #{reply_to})" if reply_to else ""
                lines.append(f"## #{mid} [{sender}] — {topic}{verdict_note}{reply_note}")
                lines.append(f"*{ts}*")
                lines.append("")
                lines.append(str(m.get("message", "")))
                if m.get("git_context"):
                    lines.append("")
                    lines.append("<details><summary>Git Context</summary>")
                    lines.append("")
                    lines.append("```diff")
                    lines.append(str(m["git_context"]))
                    lines.append("```")
                    lines.append("</details>")
                lines.append("")
                lines.append("---")
                lines.append("")

        atomic_write_text(resolved, "\n".join(lines))
        return resolved

    def info(self) -> dict:
        with self._lock:
            return {
                "enabled": self.enabled,
                "storage": "RAM (in-memory)",
                "attached_chat": str(self._attached_chat) if self._attached_chat else None,
                "count": len(self._messages),
                "last_message": dict(self._messages[-1]) if self._messages else None,
            }


def _extract_text_from_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def parse_chat_transcript(
    target: Path,
    *,
    last_n: int = 25,
    include_tools: bool = True,
    include_tool_outputs: bool = False,
    max_chars_per_msg: int = 3000,
) -> str:
    """Parse Antigravity/Claude/OpenAI .jsonl, .json, or .md chat transcripts into readable turns."""
    limit_turns = max(1, min(int(last_n), 200))
    char_cap = max(200, min(int(max_chars_per_msg), 20_000))
    out_cap = min(1000, char_cap)
    suffix = target.suffix.lower()

    if suffix in (".md", ".txt", ".log"):
        text, _ = stream_read_file(target, max_chars=min(limit_turns * char_cap, 200_000))
        return text

    turns: list[str] = []

    def format_turn(
        idx: int,
        ts: str,
        role: str,
        text: str,
        tools: list[str] | None = None,
        tool_outputs: list[str] | None = None,
    ) -> str:
        ts_part = f" {ts[:19]}" if ts else ""
        tool_part = f" (tools: {', '.join(tools)})" if (include_tools and tools) else ""
        body = text.strip()
        if len(body) > char_cap:
            body = body[:char_cap] + "\n... [truncated]"
        out = f"[#{idx}{ts_part}] {role}{tool_part}:\n{body}"
        if include_tool_outputs and tool_outputs:
            for tout in tool_outputs:
                clipped = tout.strip()
                if len(clipped) > out_cap:
                    clipped = clipped[:out_cap] + "... [truncated]"
                if clipped:
                    out += f"\n  [tool_output]: {clipped}"
        return out

    raw_records: list[dict] = []
    if suffix == ".jsonl":
        with target.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        raw_records.append(obj)
                except json.JSONDecodeError:
                    continue
    elif suffix == ".json":
        try:
            loaded = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, list):
                raw_records = [x for x in loaded if isinstance(x, dict)]
            elif isinstance(loaded, dict) and isinstance(loaded.get("messages"), list):
                raw_records = [x for x in loaded["messages"] if isinstance(x, dict)]
        except json.JSONDecodeError as exc:
            return f"Error: Invalid JSON transcript: {exc}"
    else:
        text, _ = stream_read_file(target, max_chars=min(limit_turns * char_cap, 200_000))
        return text

    idx = 0
    for rec in raw_records:
        # Format A: Antigravity transcript.jsonl
        rec_type = rec.get("type")
        if rec_type in ("USER_INPUT", "PLANNER_RESPONSE"):
            role = "USER" if rec_type == "USER_INPUT" else "ASSISTANT"
            text = _extract_text_from_content(rec.get("content", ""))
            tools = []
            t_outputs = []
            for tc in rec.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name"):
                    tools.append(str(tc["name"]))
                    if include_tool_outputs:
                        res_val = tc.get("result") if tc.get("result") is not None else tc.get("output")
                        if res_val is not None:
                            t_outputs.append(f"{tc['name']}: {res_val}")
            if text or tools:
                idx += 1
                turns.append(
                    format_turn(
                        idx,
                        str(rec.get("created_at", "")),
                        role,
                        text or "(tool calls only)",
                        tools,
                        t_outputs,
                    )
                )
            continue

        if rec_type == "TOOL_RESULT":
            if include_tool_outputs:
                tname = rec.get("name") or rec.get("tool_name") or "tool"
                tcontent = _extract_text_from_content(rec.get("content") or rec.get("output") or "")
                if tcontent.strip():
                    idx += 1
                    turns.append(format_turn(idx, str(rec.get("created_at", "")), f"TOOL_RESULT ({tname})", tcontent))
            continue

        # Format B: OpenAI / Claude / generic chat JSONL
        role_val = rec.get("role")
        content_val = rec.get("content")
        if not role_val and isinstance(rec.get("message"), dict):
            role_val = rec["message"].get("role")
            content_val = rec["message"].get("content")

        if isinstance(role_val, str):
            rl = role_val.lower()
            if rl in ("user", "assistant", "model"):
                text = _extract_text_from_content(content_val)
                tools = []
                for tc in rec.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        fn = tc.get("function", {}) if isinstance(tc.get("function"), dict) else {}
                        tname = tc.get("name") or fn.get("name")
                        if tname:
                            tools.append(str(tname))
                if text.strip() or tools:
                    idx += 1
                    norm_role = "ASSISTANT" if rl in ("assistant", "model") else "USER"
                    ts = str(rec.get("timestamp") or rec.get("created_at") or "")
                    turns.append(format_turn(idx, ts, norm_role, text or "(tool calls only)", tools))
            elif rl == "tool" and include_tool_outputs:
                text = _extract_text_from_content(content_val)
                if text.strip():
                    idx += 1
                    tname = rec.get("name") or "tool"
                    ts = str(rec.get("timestamp") or rec.get("created_at") or "")
                    turns.append(format_turn(idx, ts, f"TOOL_RESULT ({tname})", text))

    if not turns:
        return "No readable USER/ASSISTANT turns found in this transcript."

    sliced = turns[-limit_turns:]
    header = f"Transcript: {target.name} (showing last {len(sliced)} of {len(turns)} turns)\n\n"
    return header + "\n\n".join(sliced)


def build_directory_tree(
    root: Path,
    target: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 150,
    respect_gitignore: bool = True,
    block_secrets: bool = True,
    label_prefix: str = "",
    excluded: list[str] | None = None,
) -> str:
    resolved_root = root.resolve()
    depth_limit = max(1, min(int(max_depth), 8))
    entry_limit = max(10, min(int(max_entries), 500))

    header = label_prefix or ("." if target == resolved_root else target.relative_to(resolved_root).as_posix())
    lines = [f"{header.rstrip('/')}/"]
    count = 0
    truncated = False

    def walk(dir_path: Path, prefix: str, depth: int):
        nonlocal count, truncated
        if depth > depth_limit or truncated:
            return

        try:
            raw_entries = list(dir_path.iterdir())
        except OSError:
            return

        visible: list[Path] = []
        for entry in sorted(raw_entries, key=lambda p: (not p.is_dir(), p.name.lower())):
            try:
                resolved_entry = entry.resolve()
            except OSError:
                continue
            if not resolved_entry.is_relative_to(resolved_root):
                continue
            rel = resolved_entry.relative_to(resolved_root).as_posix()
            is_dir = resolved_entry.is_dir()
            if rel_is_excluded(rel, excluded):
                continue
            if gitignore_matcher.is_ignored(resolved_root, rel, is_dir, respect_gitignore):
                continue
            if block_secrets and is_secret_path(rel):
                continue
            visible.append(entry)

        for idx, entry in enumerate(visible):
            if count >= entry_limit:
                truncated = True
                return
            is_last = idx == len(visible) - 1
            connector = "└── " if is_last else "├── "
            is_dir = entry.is_dir()
            suffix = "/" if is_dir else ""
            lines.append(f"{prefix}{connector}{entry.name}{suffix}")
            count += 1
            if is_dir and depth < depth_limit:
                next_prefix = prefix + ("    " if is_last else "│   ")
                walk(entry, next_prefix, depth + 1)

    walk(target, "", 1)
    if truncated:
        lines.append(f"... (truncated at {entry_limit} entries)")
    return "\n".join(lines)


def grep_in_workspace(
    root: Path,
    query: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "*",
    context_lines: int = 0,
    max_matches: int = 100,
    respect_gitignore: bool = True,
    block_secrets: bool = True,
    rel_prefix: str = "",
    excluded: list[str] | None = None,
) -> str:
    if not query:
        return "Error: Search query cannot be empty."

    resolved_root = root.resolve()
    flags = 0 if case_sensitive else re.IGNORECASE
    if regex:
        try:
            pattern = re.compile(query, flags)
        except re.error as exc:
            return f"Error: Invalid regular expression: {exc}"
    else:
        pattern = re.compile(re.escape(query), flags)

    ctx = max(0, min(int(context_lines), 5))
    limit = max(1, min(int(max_matches), 300))
    glob_clean = (file_glob or "*").strip().lstrip("/") or "*"

    matches: list[str] = []
    hit_count = 0

    def scan_file(rfp: Path, display_rel: str) -> bool:
        nonlocal hit_count
        if glob_clean != "*":
            if not (fnmatch.fnmatch(rfp.name, glob_clean) or fnmatch.fnmatch(display_rel, glob_clean)):
                return False
        try:
            if doc_reader.is_fast_extractable_document(rfp):
                if rfp.stat().st_size > MAX_GREP_DOC_BYTES:
                    return False
                lines = doc_reader.extract_document_text(rfp).splitlines()
            else:
                if rfp.stat().st_size > MAX_GREP_FILE_BYTES or is_binary_file(rfp):
                    return False
                lines = rfp.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return False

        for idx, line_text in enumerate(lines):
            if pattern.search(line_text):
                hit_count += 1
                if ctx == 0:
                    matches.append(f"{display_rel}:{idx + 1}: {line_text}")
                else:
                    start_i = max(0, idx - ctx)
                    end_i = min(len(lines), idx + ctx + 1)
                    for ci in range(start_i, end_i):
                        sep = ":" if ci == idx else "-"
                        matches.append(f"{display_rel}{sep}{ci + 1}{sep} {lines[ci]}")
                    matches.append("--")
                if hit_count >= limit:
                    matches.append(f"... (truncated at {limit} matches)")
                    return True
        return False

    if resolved_root.is_file():
        scan_file(resolved_root, rel_prefix or resolved_root.name)
        return "\n".join(matches) if matches else f"No matches found for '{query}'."

    for dirpath, dirnames, filenames in os.walk(resolved_root):
        cur = Path(dirpath)
        kept_dirs = []
        for d in sorted(dirnames):
            dp = cur / d
            try:
                rdp = dp.resolve()
            except OSError:
                continue
            if not rdp.is_relative_to(resolved_root):
                continue
            rel_d = rdp.relative_to(resolved_root).as_posix()
            if rel_is_excluded(rel_d, excluded):
                continue
            if gitignore_matcher.is_ignored(resolved_root, rel_d, True, respect_gitignore):
                continue
            if block_secrets and is_secret_path(rel_d):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fp = cur / fname
            try:
                rfp = fp.resolve()
            except OSError:
                continue
            if not rfp.is_relative_to(resolved_root):
                continue
            rel = rfp.relative_to(resolved_root).as_posix()
            if rel_is_excluded(rel, excluded):
                continue
            if gitignore_matcher.is_ignored(resolved_root, rel, False, respect_gitignore):
                continue
            if block_secrets and is_secret_path(rel):
                continue
            display_rel = f"{rel_prefix}/{rel}" if rel_prefix else rel
            if scan_file(rfp, display_rel):
                return "\n".join(matches)

    return "\n".join(matches) if matches else f"No matches found for '{query}'."


def run_git_info(root: Path, action: str = "status", subpath: str = ".") -> str:
    if not shutil.which("git"):
        return "Error: 'git' is not installed on this system."

    resolved_root = root.resolve()
    target = resolve_safe(resolved_root, subpath, block_secrets=False)
    rel = "." if target == resolved_root else target.relative_to(resolved_root).as_posix()

    act = (action or "status").strip().lower()
    if act == "status":
        cmd = ["git", "status", "--short", "--branch"]
    elif act == "diff":
        cmd = ["git", "diff", "--stat", "--", rel]
    elif act == "diff_full":
        cmd = ["git", "diff", "--", rel]
    elif act == "log":
        cmd = ["git", "log", "-n", "20", "--oneline", "--decorate", "--", rel]
    elif act == "branch":
        cmd = ["git", "branch", "--all", "--verbose"]
    else:
        return "Error: Unsupported git_info action. Allowed: status, diff, diff_full, log, branch."

    try:
        res = subprocess.run(
            cmd,
            cwd=str(resolved_root),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return "Error: git command timed out."
    except OSError as exc:
        return f"Error: {exc}"

    output = (res.stdout or "") + (res.stderr or "")
    if res.returncode != 0 and "not a git repository" in output.lower():
        return "Error: The shared folder is not a git repository."
    if not output.strip():
        return "(clean / no output)"
    if len(output) > 40_000:
        return output[:40_000] + "\n... (truncated at 40KB)"
    return output.rstrip()


def build_compact_git_context(root: Path, max_chars: int = 12_000) -> str | None:
    """Return compact git status + diff for the given repo root, or None if clean / not git."""
    if not shutil.which("git"):
        return None
    resolved_root = root.resolve()
    if not (resolved_root / ".git").exists():
        return None

    try:
        st = subprocess.run(
            ["git", "status", "--short", "--branch"],
            cwd=str(resolved_root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        df = subprocess.run(
            ["git", "diff", "--no-color"],
            cwd=str(resolved_root),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    status_txt = (st.stdout or "").strip()
    diff_txt = (df.stdout or "").strip()
    if not diff_txt and len(status_txt.splitlines()) <= 1:
        return None

    parts = []
    if status_txt:
        parts.append(f"[git status]\n{status_txt}")
    if diff_txt:
        parts.append(f"[git diff]\n{diff_txt}")
    combined = "\n\n".join(parts)
    if len(combined) > max_chars:
        return combined[:max_chars] + "\n... (git diff truncated)"
    return combined
