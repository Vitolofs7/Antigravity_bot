from pathlib import Path
import subprocess
from PIL import Image
import pytest

from src.formatters import (
    ProgressThrottler,
    compact_unified_diff,
    format_completion_header_html,
    format_file_button_label,
    format_file_diff_html,
    format_git_summary_html,
    format_progress_message,
    format_response_chunks,
    markdown_to_telegram_html,
    split_telegram_text,
)
from src.git_utils import inspect_git_changes
from src.screen_utils import capture_screen_png


def test_split_telegram_text_preserves_lines_and_respects_limit():
    short = "Hola desde Antigravity"
    assert split_telegram_text(short, limit=4000) == [short]

    para = "\n".join(f"Línea número {i:04d} con contenido de prueba." for i in range(150))
    chunks = split_telegram_text(para, limit=500)
    assert len(chunks) > 5
    assert all(len(c) <= 500 for c in chunks)
    assert "\n".join(chunks) == para

    huge_word = "A" * 1200
    word_chunks = split_telegram_text(huge_word, limit=500)
    assert word_chunks == ["A" * 500, "A" * 500, "A" * 200]


def test_format_progress_message_stays_compact():
    steps = [f"🔧 tool_{i}: file_{i}.py" for i in range(12)]
    partial = "Explicación parcial " * 300
    msg = format_progress_message(
        project_name="mi_app",
        mode="auto",
        steps=steps,
        elapsed_sec=14.2,
        partial_text=partial,
    )
    assert "mi_app" in msg
    assert "tool_11" in msg
    assert len(msg) <= 3800


def test_progress_throttler_debounces_and_deduplicates():
    throttler = ProgressThrottler(min_interval_sec=2.0)

    assert throttler.should_send("Paso 1", now=10.0) is True
    # Too soon
    assert throttler.should_send("Paso 2", now=11.0) is False
    # Enough time elapsed, but identical text to last sent
    assert throttler.should_send("Paso 1", now=12.5) is False
    # Enough time elapsed AND text changed
    assert throttler.should_send("Paso 2", now=12.5) is True


def test_inspect_git_changes_non_repo_and_dirty_repo(tmp_path: Path):
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    non_git = inspect_git_changes(plain_dir)
    assert non_git.is_repo is False
    assert non_git.has_changes is False

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)

    f = repo_dir / "hello.py"
    f.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    clean = inspect_git_changes(repo_dir)
    assert clean.is_repo is True
    assert clean.has_changes is False

    # Modify tracked file and add untracked file
    f.write_text("print('v2')\n", encoding="utf-8")
    (repo_dir / "nuevo.txt").write_text("hola\n", encoding="utf-8")

    dirty = inspect_git_changes(repo_dir)
    assert dirty.is_repo is True
    assert dirty.has_changes is True
    assert "hello.py" in dirty.status_short
    assert "nuevo.txt" in dirty.status_short
    assert "v2" in dirty.full_diff
    by_path = {fc.path: fc for fc in dirty.files}
    assert "hello.py" in by_path
    assert by_path["hello.py"].status == "M"
    assert by_path["hello.py"].added == 1
    assert by_path["hello.py"].deleted == 1
    assert "v2" in by_path["hello.py"].diff_text
    assert "nuevo.txt" in by_path
    assert by_path["nuevo.txt"].status == "?"
    assert by_path["nuevo.txt"].added == 1
    assert "+hola" in by_path["nuevo.txt"].diff_text


def test_markdown_to_telegram_html_handles_code_links_tables_and_underscores():
    md = (
        "## **Resumen de cambios**\n\n"
        "Se actualizó `my_var_name` en [`handlers.py`](file:///C:/repo/src/handlers.py#L10-L20) "
        "y [guía](https://example.com/docs?a=1&b=2).\n"
        "No romper snake_case_identificador ni x < y > z.\n\n"
        "| Archivo | Estado |\n"
        "| --- | --- |\n"
        "| `app.py` | Listo |\n\n"
        "```python\n"
        "def check(a_b):\n"
        "    return a_b < 5\n"
        "```\n"
    )
    rendered = markdown_to_telegram_html(md)
    assert "<b>▸ Resumen de cambios</b>" in rendered
    assert "<b><b>" not in rendered
    assert "<code>my_var_name</code>" in rendered
    assert "<code>handlers.py:10-20</code>" in rendered
    assert "<code><code>" not in rendered
    assert "file:///" not in rendered
    assert '<a href="https://example.com/docs?a=1&amp;b=2">guía</a>' in rendered
    assert "snake_case_identificador" in rendered
    assert "x &lt; y &gt; z" in rendered
    assert "• <b><code>app.py</code></b>: Listo" in rendered
    assert '<pre><code class="language-python">def check(a_b):\n    return a_b &lt; 5</code></pre>' in rendered


def test_format_response_chunks_splits_large_code_blocks_validly():
    big_code = "```python\n" + "\n".join(f"x_{i} = {i} < 100" for i in range(250)) + "\n```"
    chunks = format_response_chunks(big_code, limit=600)
    assert len(chunks) > 3
    for chunk in chunks:
        assert len(chunk) <= 600
        assert chunk.startswith('<pre><code class="language-python">')
        assert chunk.endswith("</code></pre>")
        assert "&lt; 100" in chunk


def test_git_summary_and_file_diff_html_are_mobile_friendly(tmp_path: Path):
    repo_dir = tmp_path / "mobile_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True)
    target = repo_dir / "src_mod.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "src_mod.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    target.write_text("a = 1\nb = 99\nc = 3\n", encoding="utf-8")
    summary = inspect_git_changes(repo_dir)

    card = format_git_summary_html("mobile_repo", summary)
    assert "mobile_repo" in card
    assert "<code>src_mod.py</code>" in card
    assert "+2" in card and "-1" in card

    btn = format_file_button_label(summary.files[0])
    assert "src_mod.py" in btn
    assert "+2/-1" in btn

    diff_html = format_file_diff_html("mobile_repo", summary.files[0], index=0, total=1)
    assert '<pre><code class="language-diff">' in diff_html
    assert "diff --git" not in diff_html
    assert "+b = 99" in diff_html

    compact, truncated = compact_unified_diff(summary.files[0].diff_text)
    assert truncated is False
    assert "@@" in compact

    header = format_completion_header_html("mobile_repo", 12.4, ["📖 read_file: src_mod.py"])
    assert "<blockquote expandable>" in header
    assert "12s" in header


def test_capture_screen_png_saves_valid_image(tmp_path: Path):
    out = tmp_path / "shots" / "screen.jpg"
    saved = capture_screen_png(
        out,
        grabber=lambda: Image.new("RGBA", (6000, 5000), color=(30, 60, 90, 255)),
    )
    assert saved.exists()
    with Image.open(saved) as im:
        # Must downscale so width + height <= 9500 for Telegram sendPhoto compatibility
        assert im.size[0] + im.size[1] <= 9500
        assert im.mode == "RGB"


def test_format_usage_html_renders_bars_spanish_windows_and_pc_stats():
    from src.agy_runner import QuotaEntry
    from src.formatters import format_usage_html

    quotas = [
        QuotaEntry("Gemini Models", "Weekly Limit Remaining", 67, "2026-12-13T10:14:05Z"),
        QuotaEntry("Claude and GPT models", "Five Hour Limit Remaining", 100, None),
    ]
    rendered = format_usage_html(
        quotas=quotas,
        ram_used_gb=12.4,
        ram_total_gb=32.0,
        disk_free_gb=180.5,
    )
    assert "Gemini Models" in rendered
    assert "67%" in rendered
    assert "100%" in rendered
    assert "1970" not in rendered
    assert "12.4" in rendered
    assert "180.5" in rendered


