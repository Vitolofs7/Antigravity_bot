from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from typing import Any

MAX_CAPTURED_TEXT_CHARS = 512_000
MAX_CAPTURED_STEPS = 200
MAX_DIAG_LINES = 50

_SAFE_TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_SENSITIVE_ENV_KEYS = {
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USER_ID",
}


class AgyBusyError(RuntimeError):
    """Raised when attempting to start a turn while another is already running."""


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str


@dataclass(frozen=True)
class SavedConversation:
    id: str
    size: str
    modified: str
    status: str
    title: str


@dataclass(frozen=True)
class QuotaEntry:
    group: str
    window: str
    remaining_pct: int
    reset_iso: str | None = None


DEFAULT_FALLBACK_MODELS: tuple[ModelOption, ...] = (
    ModelOption("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ModelOption("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    ModelOption("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    ModelOption("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    ModelOption("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    ModelOption("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ModelOption("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
)


def is_safe_cli_identifier(value: str) -> bool:
    return bool(_SAFE_TOKEN_ID_RE.match(value))


def build_sanitized_child_env(app_data_dir: Path | None) -> dict[str, str]:
    """Copy parent environment while stripping bot credentials."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _SENSITIVE_ENV_KEYS and not k.upper().startswith("TELEGRAM_")
    }
    env["PYTHONIOENCODING"] = "utf-8"
    if app_data_dir is not None:
        env["ANTIGRAVITY_APP_DATA_DIR"] = str(app_data_dir)
    return env


def parse_models_output(raw_output: str) -> list[ModelOption]:
    models: list[ModelOption] = []
    seen: set[str] = set()
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        if line.lower().startswith("fetching "):
            continue
        model_id, label = line.split("\t", 1)
        clean_id = model_id.strip()
        clean_label = label.strip() or clean_id
        if clean_id and is_safe_cli_identifier(clean_id) and clean_id not in seen:
            seen.add(clean_id)
            models.append(ModelOption(id=clean_id, label=clean_label))
    return models


_CONV_LINE_RE = re.compile(
    r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"\s+([0-9.]+\s+[A-Za-z]+)"
    r"\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})"
    r"\s+(\S+)"
    r"(?:\s+(.*))?$"
)


def parse_conversations_output(raw_output: str) -> list[SavedConversation]:
    items: list[SavedConversation] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _CONV_LINE_RE.match(line)
        if not match:
            continue
        conv_id, size, modified, status, title = match.groups()
        clean_title = (title or "").strip() or "(Sin título)"
        items.append(
            SavedConversation(
                id=conv_id,
                size=size.strip(),
                modified=modified.strip(),
                status=status.strip(),
                title=clean_title,
            )
        )
    items.sort(key=lambda c: c.modified, reverse=True)
    return items


def parse_usage_output(raw_output: str) -> list[QuotaEntry]:
    entries: list[QuotaEntry] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[2].endswith("%"):
            continue
        try:
            pct = int(parts[2].rstrip("%").strip())
        except ValueError:
            continue
        raw_reset = parts[3] if len(parts) >= 4 else ""
        reset_iso: str | None = None
        if raw_reset and not raw_reset.startswith("1970-"):
            reset_iso = raw_reset
        entries.append(
            QuotaEntry(
                group=parts[0],
                window=parts[1],
                remaining_pct=max(0, min(100, pct)),
                reset_iso=reset_iso,
            )
        )
    return entries


@dataclass
class ParsedEvent:
    text_delta: str = ""
    result_text: str = ""
    step_label: str | None = None
    conversation_id: str | None = None
    is_diagnostic: bool = False
    raw_line: str = ""


@dataclass
class AgyRunResult:
    text: str
    conversation_id: str | None
    steps: list[str] = field(default_factory=list)
    return_code: int = 0
    cancelled: bool = False
    timed_out: bool = False
    error_output: str = ""


ProgressCallback = Callable[[list[str], str], Awaitable[None]]


def build_agy_command(
    agy_bin: Path,
    prompt: str,
    mode: str = "auto",
    conversation_id: str | None = None,
    model: str | None = None,
) -> list[str]:
    safe_prompt = f" {prompt}" if prompt.startswith("-") else prompt
    cmd: list[str] = [str(agy_bin), "-p", safe_prompt, "--output-format", "stream-json"]

    if mode == "plan":
        cmd.extend(["--mode", "plan"])
    elif mode == "yolo":
        cmd.append("--dangerously-skip-permissions")
    else:
        cmd.extend(["--mode", "auto", "--sandbox"])

    if conversation_id:
        if not is_safe_cli_identifier(conversation_id):
            raise ValueError(f"ID de conversación inválido: {conversation_id!r}")
        cmd.extend(["--conversation", conversation_id])

    if model:
        if not is_safe_cli_identifier(model):
            raise ValueError(f"Identificador de modelo inválido: {model!r}")
        cmd.extend(["--model", model])

    return cmd


def _resolve_direct_exec_args(agy_bin: Path, cmd: list[str]) -> list[str]:
    suffix = agy_bin.suffix.lower()
    if suffix in {".cmd", ".bat", ".ps1", ".vbs"}:
        raise ValueError(
            f"Por seguridad no se permiten scripts de shell como binario AGY_BIN_PATH: {agy_bin}"
        )
    if suffix == ".py":
        return [sys.executable, *cmd]
    return cmd


def _format_tool_label(name: str, args: Any) -> str:
    icon = "🔧"
    lower = name.lower()
    if "read" in lower or "view" in lower:
        icon = "📖"
    elif "edit" in lower or "write" in lower or "replace" in lower:
        icon = "✏️"
    elif "command" in lower or "bash" in lower or "shell" in lower:
        icon = "💻"
    elif "search" in lower or "grep" in lower or "find" in lower:
        icon = "🔍"

    detail = ""
    if isinstance(args, dict):
        for key in ("Path", "path", "file_path", "TargetFile"):
            if key in args and args[key]:
                detail = Path(str(args[key])).name
                break
        if not detail:
            for key in ("toolSummary", "CommandLine", "command", "query", "focus"):
                if key in args and args[key]:
                    val = str(args[key]).strip().replace("\n", " ")
                    detail = val[:60] + ("…" if len(val) > 60 else "")
                    break

    return f"{icon} {name}: {detail}" if detail else f"{icon} {name}"


def _extract_conv_id(data: dict[str, Any]) -> str | None:
    conv_keys = ("conversation_id", "conversationId", "session_id", "sessionId")
    for key in conv_keys:
        val = data.get(key)
        if isinstance(val, str) and val.strip() and is_safe_cli_identifier(val.strip()):
            return val.strip()
    for nested_key in ("result", "metadata", "step_update", "session"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            keys_to_check = (*conv_keys, "id") if nested_key == "session" else conv_keys
            for key in keys_to_check:
                val = nested.get(key)
                if isinstance(val, str) and val.strip() and is_safe_cli_identifier(val.strip()):
                    return val.strip()
    return None


def _extract_tool_from_list(items: Any) -> str | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get("name"):
            return _format_tool_label(str(item["name"]), item.get("args") or item.get("input"))
    return None


def parse_stream_event(line: str) -> ParsedEvent:
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return ParsedEvent(is_diagnostic=True, raw_line=stripped)

    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return ParsedEvent(is_diagnostic=True, raw_line=stripped)

    if not isinstance(data, dict):
        return ParsedEvent(is_diagnostic=True, raw_line=stripped)

    conv_id = _extract_conv_id(data)
    event_type = str(data.get("event") or data.get("type") or "")

    text_delta = ""
    result_text = ""
    step_label: str | None = None

    step_upd = data.get("step_update")
    if isinstance(step_upd, dict):
        if isinstance(step_upd.get("text_delta"), str):
            text_delta = step_upd["text_delta"]
        if isinstance(step_upd.get("focus"), str) and step_upd["focus"].strip():
            step_label = f"🎯 {step_upd['focus'].strip()}"
        tc = step_upd.get("tool_call")
        if isinstance(tc, dict) and tc.get("name"):
            step_label = _format_tool_label(str(tc["name"]), tc.get("args"))
        if not step_label:
            step_label = _extract_tool_from_list(step_upd.get("tool_calls"))

    msg_obj = data.get("message")
    if isinstance(msg_obj, dict) and isinstance(msg_obj.get("content"), list):
        text_parts: list[str] = []
        for block in msg_obj["content"]:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
            elif btype in ("tool_use", "tool_call") and block.get("name") and not step_label:
                step_label = _format_tool_label(
                    str(block["name"]), block.get("input") or block.get("args")
                )
        if text_parts and not text_delta:
            text_delta = "".join(text_parts)

    if not text_delta and isinstance(data.get("text_delta"), str):
        text_delta = data["text_delta"]

    delta_obj = data.get("delta")
    if not text_delta and isinstance(delta_obj, dict) and isinstance(delta_obj.get("text"), str):
        text_delta = delta_obj["text"]

    if not step_label:
        tc_top = data.get("tool_call") or data.get("tool_use")
        if isinstance(tc_top, dict) and tc_top.get("name"):
            step_label = _format_tool_label(
                str(tc_top["name"]), tc_top.get("args") or tc_top.get("input")
            )
        elif event_type in ("tool_call", "tool_use") and data.get("name"):
            step_label = _format_tool_label(
                str(data["name"]), data.get("args") or data.get("input")
            )
        else:
            step_label = _extract_tool_from_list(data.get("tool_calls"))

    if event_type == "result" or "result" in data:
        res_obj = data.get("result")
        if isinstance(res_obj, str):
            result_text = res_obj
        elif isinstance(res_obj, dict):
            for k in ("text", "output", "response", "content"):
                if isinstance(res_obj.get(k), str) and res_obj[k].strip():
                    result_text = res_obj[k]
                    break

    return ParsedEvent(
        text_delta=text_delta,
        result_text=result_text,
        step_label=step_label,
        conversation_id=conv_id,
        is_diagnostic=False,
        raw_line=stripped,
    )


def _terminate_popen_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        pid = proc.pid
        if sys.platform == "win32" and pid:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


class AgyRunner:
    def __init__(
        self,
        agy_bin: Path,
        app_data_dir: Path | None = None,
        timeout_sec: int = 1800,
    ) -> None:
        self.agy_bin = agy_bin
        self.app_data_dir = app_data_dir
        self.timeout_sec = timeout_sec
        self._proc: subprocess.Popen[bytes] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._cancelled = False
        self._lock = asyncio.Lock()
        self._cached_models: list[ModelOption] = []

    def _run_subcommand_sync(self, sub_args: list[str], timeout: int = 15) -> str:
        raw_cmd = [str(self.agy_bin), *sub_args]
        cmd = _resolve_direct_exec_args(self.agy_bin, raw_cmd)
        env = build_sanitized_child_env(self.app_data_dir)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
        return res.stdout.decode("utf-8", errors="replace")

    async def list_models(self, force_refresh: bool = False) -> list[ModelOption]:
        if self._cached_models and not force_refresh:
            return list(self._cached_models)

        def _query() -> list[ModelOption]:
            try:
                parsed = parse_models_output(self._run_subcommand_sync(["models"]))
                if parsed:
                    return parsed
            except Exception:
                pass
            return list(DEFAULT_FALLBACK_MODELS)

        fetched = await asyncio.to_thread(_query)
        self._cached_models = fetched
        return list(fetched)

    async def list_conversations(self, limit: int = 24) -> list[SavedConversation]:
        def _query() -> list[SavedConversation]:
            try:
                out = self._run_subcommand_sync(
                    ["conversations", "list", "--sort", "age", "--limit", str(limit)]
                )
                return parse_conversations_output(out)
            except Exception:
                return []

        return await asyncio.to_thread(_query)

    async def get_usage(self) -> list[QuotaEntry]:
        def _query() -> list[QuotaEntry]:
            try:
                return parse_usage_output(self._run_subcommand_sync(["usage"]))
            except Exception:
                return []

        return await asyncio.to_thread(_query)

    @property
    def is_running(self) -> bool:
        return self._lock.locked()

    async def cancel(self) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        self._cancelled = True
        if self._cancel_event is not None:
            self._cancel_event.set()
        await asyncio.to_thread(_terminate_popen_tree, proc)
        return True

    async def run_turn(
        self,
        prompt: str,
        workspace: Path,
        mode: str = "auto",
        conversation_id: str | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AgyRunResult:
        if self._lock.locked():
            raise AgyBusyError("Ya hay una tarea de Antigravity en ejecución.")

        async with self._lock:
            self._cancelled = False
            cancel_ev = asyncio.Event()
            self._cancel_event = cancel_ev

            cmd = build_agy_command(
                agy_bin=self.agy_bin,
                prompt=prompt,
                mode=mode,
                conversation_id=conversation_id,
                model=model,
            )
            exec_args = _resolve_direct_exec_args(self.agy_bin, cmd)
            env = build_sanitized_child_env(self.app_data_dir)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

            proc = subprocess.Popen(
                exec_args,
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=creationflags,
            )
            self._proc = proc

            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()

            def _pump(pipe: Any, stream_name: str) -> None:
                try:
                    for raw_line in iter(pipe.readline, b""):
                        decoded = raw_line.decode("utf-8", errors="replace")
                        loop.call_soon_threadsafe(queue.put_nowait, (stream_name, decoded))
                except (ValueError, OSError):
                    pass
                finally:
                    try:
                        pipe.close()
                    except Exception:
                        pass
                    loop.call_soon_threadsafe(queue.put_nowait, (stream_name, None))

            t_out = threading.Thread(target=_pump, args=(proc.stdout, "stdout"), daemon=True)
            t_err = threading.Thread(target=_pump, args=(proc.stderr, "stderr"), daemon=True)
            t_out.start()
            t_err.start()

            steps: list[str] = []
            text_chunks: list[str] = []
            captured_chars = 0
            text_truncated = False
            final_result_text = ""
            detected_conv_id = conversation_id
            diag_lines: deque[str] = deque(maxlen=MAX_DIAG_LINES)
            stderr_lines: deque[str] = deque(maxlen=MAX_DIAG_LINES)

            async def _consume_streams() -> None:
                nonlocal final_result_text, detected_conv_id, captured_chars, text_truncated
                closed_streams = 0
                while closed_streams < 2:
                    if cancel_ev.is_set():
                        try:
                            stream_name, line = await asyncio.wait_for(queue.get(), timeout=0.3)
                        except asyncio.TimeoutError:
                            break
                    else:
                        get_task = asyncio.create_task(queue.get())
                        cancel_task = asyncio.create_task(cancel_ev.wait())
                        done, pending = await asyncio.wait(
                            {get_task, cancel_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if get_task not in done:
                            continue
                        stream_name, line = get_task.result()

                    if line is None:
                        closed_streams += 1
                        continue
                    if stream_name == "stderr":
                        clean_err = line.strip()
                        if clean_err:
                            stderr_lines.append(clean_err[:1000])
                        continue

                    ev = parse_stream_event(line)
                    if ev.is_diagnostic:
                        if ev.raw_line:
                            diag_lines.append(ev.raw_line[:1000])
                        continue

                    changed = False
                    if ev.conversation_id:
                        detected_conv_id = ev.conversation_id
                    if ev.step_label and (not steps or steps[-1] != ev.step_label):
                        if len(steps) < MAX_CAPTURED_STEPS:
                            steps.append(ev.step_label)
                        else:
                            steps[-1] = ev.step_label
                        changed = True
                    if ev.text_delta and not text_truncated:
                        remaining = MAX_CAPTURED_TEXT_CHARS - captured_chars
                        if remaining > 0:
                            piece = ev.text_delta[:remaining]
                            text_chunks.append(piece)
                            captured_chars += len(piece)
                            if len(ev.text_delta) > remaining:
                                text_chunks.append("\n\n[… salida truncada por límite de memoria …]")
                                text_truncated = True
                        else:
                            text_truncated = True
                        changed = True
                    if ev.result_text:
                        final_result_text = ev.result_text[:MAX_CAPTURED_TEXT_CHARS]
                        changed = True

                    if changed and on_progress is not None:
                        await on_progress(steps, "".join(text_chunks) or final_result_text)

            timed_out = False
            try:
                if self.timeout_sec > 0:
                    await asyncio.wait_for(_consume_streams(), timeout=float(self.timeout_sec))
                else:
                    await _consume_streams()
                rc = await asyncio.to_thread(proc.wait, 3)
            except (asyncio.TimeoutError, subprocess.TimeoutExpired):
                if not self._cancelled:
                    timed_out = True
                await asyncio.to_thread(_terminate_popen_tree, proc)
                try:
                    rc = await asyncio.to_thread(proc.wait, 2)
                except subprocess.TimeoutExpired:
                    rc = -1
            finally:
                await asyncio.to_thread(_terminate_popen_tree, proc)
                self._proc = None
                self._cancel_event = None

            assembled_text = "".join(text_chunks).strip() or final_result_text.strip()
            err_out = "\n".join(list(stderr_lines)[-20:] or list(diag_lines)[-20:]).strip()

            if not assembled_text and not self._cancelled and not timed_out and diag_lines:
                assembled_text = "\n".join(diag_lines).strip()

            return AgyRunResult(
                text=assembled_text,
                conversation_id=detected_conv_id,
                steps=steps,
                return_code=rc,
                cancelled=self._cancelled,
                timed_out=timed_out,
                error_output=err_out,
            )
