import asyncio
from pathlib import Path
import sys
import textwrap
import pytest

from src.agy_runner import (
    AgyBusyError,
    AgyRunner,
    ModelOption,
    QuotaEntry,
    SavedConversation,
    build_agy_command,
    parse_conversations_output,
    parse_models_output,
    parse_stream_event,
    parse_usage_output,
)


def test_build_agy_command_modes_and_optional_flags(tmp_path: Path):
    agy = tmp_path / "agy.exe"

    cmd_plan = build_agy_command(agy, "Analiza el repo", mode="plan")
    assert cmd_plan == [
        str(agy),
        "-p",
        "Analiza el repo",
        "--output-format",
        "stream-json",
        "--mode",
        "plan",
    ]

    cmd_auto = build_agy_command(
        agy,
        "Corrige el bug",
        mode="auto",
        conversation_id="conv-123",
        model="pro",
    )
    assert cmd_auto == [
        str(agy),
        "-p",
        "Corrige el bug",
        "--output-format",
        "stream-json",
        "--mode",
        "auto",
        "--sandbox",
        "--conversation",
        "conv-123",
        "--model",
        "pro",
    ]

    cmd_yolo = build_agy_command(agy, "Instala paquetes", mode="yolo")
    assert "--dangerously-skip-permissions" in cmd_yolo
    assert "--sandbox" not in cmd_yolo


def test_parse_stream_event_handles_deltas_tools_results_and_malformed_lines():
    # glog / non-json line does not crash
    ev_log = parse_stream_event("I1206 10:20:00.558803 server.go:2994] Starting language server")
    assert ev_log.is_diagnostic is True
    assert ev_log.text_delta == ""

    # step_update text_delta
    ev_delta = parse_stream_event('{"event":"step_update","step_update":{"text_delta":"Hola mundo"}}')
    assert ev_delta.text_delta == "Hola mundo"
    assert ev_delta.is_diagnostic is False

    # tool invocation event
    ev_tool = parse_stream_event(
        '{"event":"tool_call","tool_call":{"name":"edit_file","args":{"Path":"src/app.py"}}}'
    )
    assert ev_tool.step_label is not None
    assert "edit_file" in ev_tool.step_label
    assert "app.py" in ev_tool.step_label

    # result event with conversation_id
    ev_res = parse_stream_event(
        '{"event":"result","conversation_id":"uuid-999","result":{"text":"Hecho"}}'
    )
    assert ev_res.conversation_id == "uuid-999"
    assert ev_res.result_text == "Hecho"

    # step_update with internal step "id" must NOT be mistaken for conversation_id,
    # and plural tool_calls list must be parsed
    ev_plural = parse_stream_event(
        '{"event":"step_update","step_update":{"id":"step_42","tool_calls":[{"name":"run_command","args":{"CommandLine":"pytest -q"}}]}}'
    )
    assert ev_plural.conversation_id is None
    assert ev_plural.step_label is not None
    assert "run_command" in ev_plural.step_label

    # assistant content array schema
    ev_assistant = parse_stream_event(
        '{"type":"assistant","message":{"content":[{"type":"text","text":"Analizando"},{"type":"tool_use","name":"read_file","input":{"path":"a.py"}}]}}'
    )
    assert ev_assistant.text_delta == "Analizando"
    assert ev_assistant.step_label is not None
    assert "read_file" in ev_assistant.step_label


async def test_agy_runner_streams_real_subprocess_with_utf8_and_progress(tmp_path: Path):
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        textwrap.dedent(
            """\
            import json, sys, time
            sys.stdout.reconfigure(encoding="utf-8")
            print("I1206 10:00:00 server.go:1] Booting", flush=True)
            print(json.dumps({"event": "tool_call", "tool_call": {"name": "read_file", "args": {"Path": "README.md"}}}), flush=True)
            time.sleep(0.05)
            print(json.dumps({"event": "step_update", "step_update": {"text_delta": "¡Tarea completada con éxito! "}}), flush=True)
            print(json.dumps({"event": "step_update", "step_update": {"text_delta": "Ñandú 🚀"}}), flush=True)
            print(json.dumps({"event": "result", "conversation_id": "conv-utf8-42", "result": {"usage": {"tokens": 10}}}), flush=True)
            """
        ),
        encoding="utf-8",
    )

    progress_snapshots: list[tuple[list[str], str]] = []

    async def on_progress(steps: list[str], partial_text: str) -> None:
        progress_snapshots.append((list(steps), partial_text))

    runner = AgyRunner(agy_bin=fake_agy, app_data_dir=None, timeout_sec=15)
    res = await runner.run_turn(
        prompt="Prueba UTF-8",
        workspace=tmp_path,
        mode="auto",
        on_progress=on_progress,
    )

    assert res.cancelled is False
    assert res.return_code == 0
    assert res.conversation_id == "conv-utf8-42"
    assert res.text == "¡Tarea completada con éxito! Ñandú 🚀"
    assert any("read_file" in s for s in res.steps)
    assert len(progress_snapshots) >= 1


async def test_agy_runner_prevents_concurrent_runs_and_cancels_cleanly(tmp_path: Path):
    slow_script = tmp_path / "slow_agy.py"
    slow_script.write_text(
        textwrap.dedent(
            """\
            import json, sys, time
            sys.stdout.reconfigure(encoding="utf-8")
            print(json.dumps({"event": "tool_call", "tool_call": {"name": "run_command", "args": {"CommandLine": "sleep 60"}}}), flush=True)
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )
    started = asyncio.Event()

    async def on_progress(steps: list[str], partial_text: str) -> None:
        if steps:
            started.set()

    runner = AgyRunner(agy_bin=slow_script, app_data_dir=None, timeout_sec=15)
    task = asyncio.create_task(
        runner.run_turn(prompt="Tarea larga", workspace=tmp_path, mode="auto", on_progress=on_progress)
    )

    await asyncio.wait_for(started.wait(), timeout=5.0)
    assert runner.is_running is True

    # Second concurrent call must raise AgyBusyError
    with pytest.raises(AgyBusyError):
        await runner.run_turn(prompt="Otra tarea", workspace=tmp_path, mode="auto")

    # Cancel running task
    cancelled_ok = await runner.cancel()
    assert cancelled_ok is True

    res = await asyncio.wait_for(task, timeout=8.0)
    assert res.cancelled is True
    assert runner.is_running is False


def test_parse_models_output_extracts_tab_separated_models_and_skips_noise():
    sample = (
        "I1207 10:00:00 server.go:1] Diagnostic log\n"
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    models = parse_models_output(sample)
    assert models == [
        ModelOption(id="gemini-4-neon-high", label="Gemini 4 Neon (High)"),
        ModelOption(id="gemini-4-carbon-medium", label="Gemini 4 Carbon (Medium)"),
        ModelOption(id="claude-opus-5-5-high", label="Claude Opus 5.5 (High)"),
    ]


def test_parse_conversations_output_parses_table_and_sorts_newest_first():
    sample = (
        "Saved conversations: 3 (total 3.1 MB)\n\n"
        "ID                                    SIZE      MODIFIED          STATUS  TITLE\n"
        "bb3e5c97-d933-4c87-a723-ade14e926364  480.0 KB  2026-12-06 12:54  idle    /plan Responde CONECTADO\n"
        "a1a29419-94c6-4c4b-81ea-2335390c47bc  2.2 MB    2026-12-07 10:16  idle    Mejora la interfaz móvil\n"
    )
    convs = parse_conversations_output(sample)
    assert len(convs) == 2
    # Newest modified timestamp first
    assert convs[0] == SavedConversation(
        id="a1a29419-94c6-4c4b-81ea-2335390c47bc",
        size="2.2 MB",
        modified="2026-12-07 10:16",
        status="idle",
        title="Mejora la interfaz móvil",
    )
    assert convs[1].id == "bb3e5c97-d933-4c87-a723-ade14e926364"


def test_parse_usage_output_parses_quotas_and_ignores_1970_epoch_reset():
    sample = (
        "Gemini Models\tWeekly Limit Remaining\t67%\t2026-12-13T10:14:05Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t67%\t2026-12-07T14:55:51Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
    )
    entries = parse_usage_output(sample)
    assert entries == [
        QuotaEntry(
            group="Gemini Models",
            window="Weekly Limit Remaining",
            remaining_pct=67,
            reset_iso="2026-12-13T10:14:05Z",
        ),
        QuotaEntry(
            group="Gemini Models",
            window="Five Hour Limit Remaining",
            remaining_pct=67,
            reset_iso="2026-12-07T14:55:51Z",
        ),
        QuotaEntry(
            group="Claude and GPT models",
            window="Weekly Limit Remaining",
            remaining_pct=100,
            reset_iso=None,
        ),
    ]


