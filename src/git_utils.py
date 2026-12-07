from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys

_SAFE_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
_SENSITIVE_EXTS = {".pem", ".key", ".pfx", ".p12", ".kdbx", ".jks", ".ovpn"}
_SENSITIVE_NAMES = {
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}

REDACTED_DIFF_NOTICE = "@@ -0,0 +0,0 @@\n+[Contenido oculto por seguridad: posible archivo de credenciales o claves]"


def is_sensitive_path(rel_path: str) -> bool:
    """Return True if `rel_path` looks like a secret/key/env file that should not be uploaded to Telegram."""
    norm = rel_path.replace("\\", "/").strip("/")
    name = Path(norm).name.lower()
    if not name:
        return False
    if name.endswith(_SAFE_EXAMPLE_SUFFIXES):
        return False
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _SENSITIVE_EXTS:
        return True
    if any(tok in name for tok in ("secret", "credential", "client_secret", "service_account")):
        if not name.endswith((".py", ".ts", ".js", ".md", ".go", ".rs")):
            return True
    return False


@dataclass(frozen=True)
class GitFileChange:
    path: str
    status: str  # "M", "A", "D", "R", "?"
    added: int = 0
    deleted: int = 0
    is_binary: bool = False
    diff_text: str = ""


@dataclass(frozen=True)
class GitSummary:
    is_repo: bool
    has_changes: bool
    status_short: str = ""
    diff_stat: str = ""
    full_diff: str = ""
    files: tuple[GitFileChange, ...] = ()


def _run_git(workspace: Path, args: list[str]) -> tuple[int, str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
            creationflags=creationflags,
        )
        out = res.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
        return res.returncode, out
    except Exception:
        return 1, ""


def _unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return s


def _parse_status_short(status_short: str) -> list[tuple[str, str]]:
    """Return list of (normalized_status, relative_path) from `git status --short`."""
    entries: list[tuple[str, str]] = []
    for line in status_short.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        raw_path = line[3:].strip()
        if not raw_path:
            continue

        if xy == "??":
            status = "?"
            path = _unquote_git_path(raw_path)
        elif "R" in xy or "C" in xy:
            status = "R"
            if " -> " in raw_path:
                _, new_part = raw_path.split(" -> ", 1)
                path = _unquote_git_path(new_part)
            else:
                path = _unquote_git_path(raw_path)
        elif "D" in xy:
            status = "D"
            path = _unquote_git_path(raw_path)
        elif "A" in xy:
            status = "A"
            path = _unquote_git_path(raw_path)
        else:
            status = "M"
            path = _unquote_git_path(raw_path)

        entries.append((status, path))
    return entries


def _parse_numstat(numstat_out: str) -> dict[str, tuple[int, int, bool]]:
    stats: dict[str, tuple[int, int, bool]] = {}
    for line in numstat_out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s = parts[0], parts[1]
        raw_path = parts[-1].strip()
        if " => " in raw_path:
            if "{" in raw_path and "}" in raw_path:
                prefix, rest = raw_path.split("{", 1)
                inner, suffix = rest.split("}", 1)
                _, new_inner = inner.split(" => ", 1)
                path = _unquote_git_path(f"{prefix}{new_inner}{suffix}").replace("//", "/")
            else:
                _, new_part = raw_path.split(" => ", 1)
                path = _unquote_git_path(new_part)
        else:
            path = _unquote_git_path(raw_path)

        if add_s == "-" or del_s == "-":
            stats[path] = (0, 0, True)
        else:
            try:
                stats[path] = (int(add_s), int(del_s), False)
            except ValueError:
                stats[path] = (0, 0, False)
    return stats


def _split_diff_by_file(full_diff: str) -> dict[str, str]:
    """Split a unified git diff into a mapping of relative path -> file diff."""
    if not full_diff:
        return {}

    per_file: dict[str, str] = {}
    current_path: str | None = None
    current_lines: list[str] = []

    def _flush() -> None:
        if current_path and current_lines:
            per_file[current_path] = "\n".join(current_lines)

    for line in full_diff.splitlines():
        if line.startswith("diff --git "):
            _flush()
            current_lines = [line]
            current_path = None
            marker = " b/"
            idx = line.rfind(marker)
            if idx != -1:
                current_path = _unquote_git_path(line[idx + len(marker) :])
        else:
            if current_lines:
                current_lines.append(line)
                if line.startswith("+++ b/") and not current_path:
                    current_path = _unquote_git_path(line[6:])
                elif line.startswith("rename to "):
                    current_path = _unquote_git_path(line[10:])

    _flush()
    return per_file


def _inspect_untracked_file(workspace: Path, rel_path: str) -> tuple[int, bool, str]:
    """Return (line_count, is_binary, synthetic_diff) for an untracked file safely."""
    if is_sensitive_path(rel_path):
        return 0, False, REDACTED_DIFF_NOTICE

    try:
        ws_resolved = workspace.resolve()
        target = workspace / rel_path
        if target.is_symlink():
            return 0, False, "@@ -0,0 +0,0 @@\n+[Enlace simbólico omitido por seguridad]"
        target_resolved = target.resolve()
        if not target_resolved.is_relative_to(ws_resolved) or not target_resolved.is_file():
            return 0, False, ""
        raw = target_resolved.read_bytes()
    except (OSError, ValueError):
        return 0, False, ""

    if b"\x00" in raw[:4096]:
        return 0, True, ""

    try:
        text = raw[:120_000].decode("utf-8", errors="replace")
    except Exception:
        return 0, True, ""

    lines = text.splitlines()
    preview_lines = lines[:120]
    diff_lines = [f"@@ -0,0 +1,{len(lines)} @@", *(f"+{ln}" for ln in preview_lines)]
    if len(lines) > len(preview_lines):
        diff_lines.append(f"… (+{len(lines) - len(preview_lines)} líneas más)")
    return len(lines), False, "\n".join(diff_lines)


def inspect_git_changes(workspace: Path) -> GitSummary:
    if not workspace.is_dir():
        return GitSummary(is_repo=False, has_changes=False)

    rc, inside = _run_git(workspace, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside.strip().lower() != "true":
        return GitSummary(is_repo=False, has_changes=False)

    _, status_short = _run_git(workspace, ["status", "--short"])
    if not status_short.strip():
        return GitSummary(is_repo=True, has_changes=False)

    rc_head, _ = _run_git(workspace, ["rev-parse", "--verify", "HEAD"])
    has_head = rc_head == 0

    if has_head:
        _, diff_stat = _run_git(workspace, ["diff", "--stat", "HEAD"])
        _, full_diff = _run_git(workspace, ["diff", "HEAD"])
        _, numstat_out = _run_git(workspace, ["diff", "--numstat", "HEAD"])
    else:
        _, diff_stat = _run_git(workspace, ["diff", "--stat"])
        _, full_diff = _run_git(workspace, ["diff"])
        _, numstat_out = _run_git(workspace, ["diff", "--numstat"])
        if not full_diff:
            _, diff_stat = _run_git(workspace, ["diff", "--cached", "--stat"])
            _, full_diff = _run_git(workspace, ["diff", "--cached"])
            _, numstat_out = _run_git(workspace, ["diff", "--cached", "--numstat"])

    numstats = _parse_numstat(numstat_out)
    diff_by_file = _split_diff_by_file(full_diff)

    safe_diff_blocks: list[str] = []
    for fpath, fdiff in diff_by_file.items():
        if is_sensitive_path(fpath):
            safe_diff_blocks.append(f"diff --git a/{fpath} b/{fpath}\n{REDACTED_DIFF_NOTICE}")
        else:
            safe_diff_blocks.append(fdiff)
    sanitized_full_diff = "\n".join(safe_diff_blocks) if diff_by_file else full_diff

    files: list[GitFileChange] = []
    for status, path in _parse_status_short(status_short):
        if status == "?":
            added, is_bin, synth_diff = _inspect_untracked_file(workspace, path)
            files.append(
                GitFileChange(
                    path=path,
                    status=status,
                    added=added,
                    deleted=0,
                    is_binary=is_bin,
                    diff_text=synth_diff,
                )
            )
        else:
            added, deleted, is_bin = numstats.get(path, (0, 0, False))
            raw_fdiff = (
                REDACTED_DIFF_NOTICE if is_sensitive_path(path) else diff_by_file.get(path, "")
            )
            files.append(
                GitFileChange(
                    path=path,
                    status=status,
                    added=added,
                    deleted=deleted,
                    is_binary=is_bin,
                    diff_text=raw_fdiff,
                )
            )

    return GitSummary(
        is_repo=True,
        has_changes=True,
        status_short=status_short,
        diff_stat=diff_stat,
        full_diff=sanitized_full_diff,
        files=tuple(files),
    )
