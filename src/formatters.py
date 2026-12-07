from __future__ import annotations

import html
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.agy_runner import QuotaEntry, SavedConversation
    from src.git_utils import GitFileChange, GitSummary


MODE_LABELS: dict[str, str] = {
    "plan": "📋 Plan (solo análisis)",
    "auto": "⚡ Auto (Sandbox)",
    "yolo": "🔓 Total (sin restricciones)",
}

MODE_SHORT_LABELS: dict[str, str] = {
    "plan": "📋 Plan",
    "auto": "⚡ Auto",
    "yolo": "🔓 Total",
}

GIT_STATUS_ICONS: dict[str, str] = {
    "M": "🟡",
    "A": "🟢",
    "?": "🆕",
    "D": "🔴",
    "R": "🔵",
}

_FENCE_OPEN_RE = re.compile(r"^\s*```([A-Za-z0-9_+#.-]*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UNORDERED_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")

_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_FILE_LINE_ANCHOR_RE = re.compile(r"#L(\d+)(?:-L(\d+))?", re.IGNORECASE)
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def strip_html_tags(text: str) -> str:
    """Convert Telegram HTML back into readable plain text for fallback delivery."""
    return html.unescape(_HTML_TAG_RE.sub("", text))


def split_telegram_text(text: str, limit: int = 4000) -> list[str]:
    """Split plain text into chunks of at most `limit` characters, preferring newline breaks."""
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at > 0:
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at + 1 :]
        else:
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]

    return chunks


def _format_inline_markdown(text: str) -> str:
    """Convert inline Markdown to Telegram-safe HTML while protecting code spans."""
    placeholders: list[str] = []

    def _stash(rendered_html: str) -> str:
        idx = len(placeholders)
        placeholders.append(rendered_html)
        return f"\x00PH{idx}\x00"

    # 1. Protect inline code spans first so symbols inside them are never parsed
    def _replace_code(match: re.Match[str]) -> str:
        content = match.group(2)
        return _stash(f"<code>{html.escape(content)}</code>")

    working = _INLINE_CODE_RE.sub(_replace_code, text)

    # 2. Convert Markdown links before escaping & parsing emphasis
    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        lower = url.lower()
        if lower.startswith(("http://", "https://", "tg://")):
            safe_url = html.escape(url, quote=True)
            safe_label = _restore_placeholders(
                _apply_inline_emphasis(html.escape(label)), placeholders
            )
            return _stash(f'<a href="{safe_url}">{safe_label}</a>')
        if lower.startswith("file://"):
            restored_label = strip_html_tags(_restore_placeholders(label, placeholders))
            anchor = _FILE_LINE_ANCHOR_RE.search(url)
            display = restored_label
            if anchor and ":" not in display and "#L" not in display:
                start_line = anchor.group(1)
                end_line = anchor.group(2)
                suffix = f":{start_line}-{end_line}" if end_line else f":{start_line}"
                display = f"{display}{suffix}"
            return _stash(f"<code>{html.escape(display)}</code>")
        return label

    working = _MD_LINK_RE.sub(_replace_link, working)

    # 3. Escape remaining HTML characters
    escaped = html.escape(working)

    # 4. Apply emphasis safely on escaped text
    formatted = _apply_inline_emphasis(escaped)

    # 5. Restore stashed HTML fragments
    return _restore_placeholders(formatted, placeholders)


def _apply_inline_emphasis(escaped_text: str) -> str:
    out = _BOLD_ITALIC_RE.sub(r"<b><i>\1</i></b>", escaped_text)
    out = _BOLD_STAR_RE.sub(r"<b>\1</b>", out)
    out = _BOLD_UNDER_RE.sub(r"<b>\1</b>", out)
    out = _STRIKE_RE.sub(r"<s>\1</s>", out)
    out = _ITALIC_STAR_RE.sub(r"<i>\1</i>", out)
    return out


def _restore_placeholders(text: str, placeholders: list[str]) -> str:
    for idx, value in enumerate(placeholders):
        text = text.replace(f"\x00PH{idx}\x00", value)
    return text


def _split_table_row(line: str) -> list[str]:
    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|"):
        trimmed = trimmed[:-1]
    return [cell.strip() for cell in trimmed.split("|")]


def _strip_bold_tags(html_fragment: str) -> str:
    return html_fragment.replace("<b>", "").replace("</b>", "")


def _render_table_block(lines: list[str]) -> str:
    """Render a Markdown table as mobile-friendly bullet entries."""
    headers = _split_table_row(lines[0])
    rows = [_split_table_row(ln) for ln in lines[2:] if ln.strip()]
    if not rows:
        return " | ".join(f"<b>{_strip_bold_tags(_format_inline_markdown(h))}</b>" for h in headers if h)

    rendered_rows: list[str] = []
    for row in rows:
        padded = row + [""] * max(0, len(headers) - len(row))
        if len(headers) == 2:
            k = _strip_bold_tags(_format_inline_markdown(padded[0]))
            v = _format_inline_markdown(padded[1])
            rendered_rows.append(f"• <b>{k}</b>: {v}")
        else:
            lead = _strip_bold_tags(_format_inline_markdown(padded[0]))
            details = []
            for h, val in zip(headers[1:], padded[1:]):
                if val:
                    details.append(f"{html.escape(h)}: {_format_inline_markdown(val)}")
            if details:
                rendered_rows.append(f"• <b>{lead}</b>\n  {' · '.join(details)}")
            else:
                rendered_rows.append(f"• <b>{lead}</b>")
    return "\n".join(rendered_rows)


def _render_code_block(code: str, lang: str = "") -> str:
    safe_code = html.escape(code)
    clean_lang = re.sub(r"[^A-Za-z0-9_+#.-]+", "", lang)
    if clean_lang:
        return f'<pre><code class="language-{clean_lang}">{safe_code}</code></pre>'
    return f"<pre><code>{safe_code}</code></pre>"


def _render_text_line(line: str) -> str:
    if not line.strip():
        return ""

    if _HR_RE.match(line):
        return "──────────"

    heading = _HEADING_RE.match(line)
    if heading:
        level = len(heading.group(1))
        title = _strip_bold_tags(_format_inline_markdown(heading.group(2)))
        if level == 1:
            return f"<b>{title}</b>"
        if level == 2:
            return f"<b>▸ {title}</b>"
        return f"<b>• {title}</b>"

    ul = _UNORDERED_RE.match(line)
    if ul:
        indent = len(ul.group(1))
        bullet = "  ◦ " if indent >= 2 else "• "
        return f"{bullet}{_format_inline_markdown(ul.group(2))}"

    ol = _ORDERED_RE.match(line)
    if ol:
        indent = "  " if len(ol.group(1)) >= 2 else ""
        num = ol.group(2)
        return f"{indent}<b>{num}.</b> {_format_inline_markdown(ol.group(3))}"

    return _format_inline_markdown(line)


def _parse_markdown_blocks(markdown_text: str) -> list[tuple[str, str, str]]:
    """Parse Markdown into blocks: (kind, payload, meta).

    Kinds: 'code', 'quote', 'table', 'text'
    """
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[tuple[str, str, str]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # Fenced code block
        fence = _FENCE_OPEN_RE.match(line)
        if fence:
            lang = fence.group(1)
            code_lines: list[str] = []
            i += 1
            while i < n and not _FENCE_CLOSE_RE.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            blocks.append(("code", "\n".join(code_lines), lang))
            continue

        # Blockquote
        if _QUOTE_RE.match(line):
            q_lines: list[str] = []
            while i < n:
                qm = _QUOTE_RE.match(lines[i])
                if not qm:
                    break
                q_lines.append(qm.group(1))
                i += 1
            blocks.append(("quote", "\n".join(q_lines), ""))
            continue

        # Markdown table (header + separator + >=1 row)
        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            t_lines = [line, lines[i + 1]]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                t_lines.append(lines[i])
                i += 1
            blocks.append(("table", "\n".join(t_lines), ""))
            continue

        # Blank line separator
        if not line.strip():
            i += 1
            continue

        # Paragraph / list / heading block (group contiguous non-blank lines)
        p_lines: list[str] = []
        while i < n:
            cur = lines[i]
            if not cur.strip():
                break
            if _FENCE_OPEN_RE.match(cur) or _QUOTE_RE.match(cur):
                break
            if "|" in cur and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
                break
            p_lines.append(cur)
            i += 1
        blocks.append(("text", "\n".join(p_lines), ""))

    return blocks


def _block_to_html_segments(kind: str, payload: str, meta: str, limit: int) -> list[str]:
    """Convert one parsed Markdown block into one or more valid HTML segments <= limit."""
    if kind == "code":
        full = _render_code_block(payload, meta)
        if len(full) <= limit:
            return [full]
        clean_lang = re.sub(r"[^A-Za-z0-9_+#.-]+", "", meta)
        open_tag = f'<pre><code class="language-{clean_lang}">' if clean_lang else "<pre><code>"
        close_tag = "</code></pre>"
        inner_budget = max(200, limit - len(open_tag) - len(close_tag))
        segments: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for raw_ln in payload.split("\n"):
            esc_ln = html.escape(raw_ln)
            # Handle extremely long single line
            while len(esc_ln) > inner_budget:
                if buf:
                    segments.append(open_tag + "\n".join(buf) + close_tag)
                    buf, buf_len = [], 0
                piece = esc_ln[:inner_budget]
                # Avoid splitting an HTML entity (&amp; / &lt; / &gt;)
                amp_pos = piece.rfind("&")
                if amp_pos != -1 and ";" not in piece[amp_pos:]:
                    piece = piece[:amp_pos]
                segments.append(open_tag + piece + close_tag)
                esc_ln = esc_ln[len(piece) :]
            add_len = len(esc_ln) + (1 if buf else 0)
            if buf and buf_len + add_len > inner_budget:
                segments.append(open_tag + "\n".join(buf) + close_tag)
                buf = [esc_ln]
                buf_len = len(esc_ln)
            else:
                buf.append(esc_ln)
                buf_len += add_len
        if buf:
            segments.append(open_tag + "\n".join(buf) + close_tag)
        return segments

    if kind == "quote":
        rendered_lines = [_render_text_line(ln) for ln in payload.split("\n")]
        full = f"<blockquote>{chr(10).join(rendered_lines)}</blockquote>"
        if len(full) <= limit:
            return [full]
        open_tag, close_tag = "<blockquote>", "</blockquote>"
        inner_budget = max(200, limit - len(open_tag) - len(close_tag))
        return _pack_lines_wrapped(rendered_lines, open_tag, close_tag, inner_budget)

    if kind == "table":
        rendered = _render_table_block(payload.split("\n"))
        if len(rendered) <= limit:
            return [rendered]
        return _pack_lines_wrapped(rendered.split("\n"), "", "", limit)

    # Regular text / headings / lists
    rendered_lines = [_render_text_line(ln) for ln in payload.split("\n")]
    joined = "\n".join(rendered_lines)
    if len(joined) <= limit:
        return [joined]
    return _pack_lines_wrapped(rendered_lines, "", "", limit)


def _pack_lines_wrapped(lines: list[str], open_tag: str, close_tag: str, inner_budget: int) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for ln in lines:
        if len(ln) > inner_budget:
            if buf:
                segments.append(open_tag + "\n".join(buf) + close_tag)
                buf, buf_len = [], 0
            # Fall back to safe plain-text split on this oversized line
            plain_parts = split_telegram_text(strip_html_tags(ln), limit=max(100, inner_budget - 32))
            for part in plain_parts:
                segments.append(open_tag + html.escape(part) + close_tag)
            continue

        add_len = len(ln) + (1 if buf else 0)
        if buf and buf_len + add_len > inner_budget:
            segments.append(open_tag + "\n".join(buf) + close_tag)
            buf = [ln]
            buf_len = len(ln)
        else:
            buf.append(ln)
            buf_len += add_len

    if buf:
        segments.append(open_tag + "\n".join(buf) + close_tag)
    return segments


def markdown_to_telegram_html(text: str) -> str:
    """Convert standard Markdown into clean, mobile-friendly Telegram HTML."""
    if not text or not text.strip():
        return ""
    blocks = _parse_markdown_blocks(text)
    rendered: list[str] = []
    for kind, payload, meta in blocks:
        if kind == "code":
            rendered.append(_render_code_block(payload, meta))
        elif kind == "quote":
            q_html = "\n".join(_render_text_line(ln) for ln in payload.split("\n"))
            rendered.append(f"<blockquote>{q_html}</blockquote>")
        elif kind == "table":
            rendered.append(_render_table_block(payload.split("\n")))
        else:
            rendered.append("\n".join(_render_text_line(ln) for ln in payload.split("\n")))
    return "\n\n".join(part for part in rendered if part)


def format_response_chunks(markdown_text: str, limit: int = 3800) -> list[str]:
    """Convert Markdown to a list of valid Telegram HTML chunks, each <= `limit` chars."""
    if not markdown_text or not markdown_text.strip():
        return [""]

    blocks = _parse_markdown_blocks(markdown_text)
    segments: list[str] = []
    for kind, payload, meta in blocks:
        segments.extend(_block_to_html_segments(kind, payload, meta, limit=limit))

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for seg in segments:
        if not seg:
            continue
        sep_len = 2 if current else 0
        if current and current_len + sep_len + len(seg) > limit:
            chunks.append("\n\n".join(current))
            current = [seg]
            current_len = len(seg)
        else:
            current.append(seg)
            current_len += sep_len + len(seg)

    if current:
        chunks.append("\n\n".join(current))

    return chunks or [""]


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    return f"{mins}m {secs:02d}s"


def _compact_path_for_mobile(path: Path, max_len: int = 44) -> str:
    raw = str(path)
    if len(raw) <= max_len:
        return raw
    parts = path.parts
    if len(parts) >= 3:
        tail = str(Path(*parts[-2:]))
        prefix = parts[0].rstrip("\\/")
        candidate = f"{prefix}\\…\\{tail}"
        if len(candidate) <= max_len:
            return candidate
    return "…" + raw[-(max_len - 1) :]


def format_panel_html(
    project_name: str | None,
    project_path: Path | None,
    mode: str,
    conv_id: str | None,
    is_busy: bool,
    model_label: str | None = None,
) -> str:
    mode_str = html.escape(MODE_LABELS.get(mode, mode))
    model_str = html.escape(model_label) if model_label else "Automático (por defecto)"
    run_str = "⏳ Trabajando…" if is_busy else "🟢 Libre"

    if project_path is None or not project_name:
        proj_block = (
            "📁 <b>Proyecto:</b> <i>Ninguno seleccionado</i>\n"
            "📍 <i>Pulsa «📁 Proyectos» para elegir carpeta</i>\n"
        )
        conv_str = "Sin proyecto"
    else:
        compact_path = html.escape(_compact_path_for_mobile(project_path))
        proj_block = (
            f"📁 <b>Proyecto:</b> <code>{html.escape(project_name)}</code>\n"
            f"📍 <code>{compact_path}</code>\n"
        )
        conv_str = f"Activo (<code>{html.escape(conv_id[:8])}</code>)" if conv_id else "Nuevo hilo"

    return (
        "<b>🤖 Panel Antigravity</b>\n\n"
        f"{proj_block}"
        f"⚙️ <b>Modo:</b> {mode_str}\n"
        f"🧠 <b>Modelo:</b> {model_str}\n"
        f"💬 <b>Hilo:</b> {conv_str}  •  {run_str}\n\n"
        "<i>Envía una instrucción o adjunta una foto/archivo para empezar.</i>"
    )


def format_mode_menu_html(current_mode: str) -> str:
    current = html.escape(MODE_LABELS.get(current_mode, current_mode))
    return (
        "<b>⚙️ Modo de ejecución</b>\n"
        f"Actual: <b>{current}</b>\n\n"
        "• <b>📋 Plan</b> — Propone el plan sin editar archivos\n"
        "• <b>⚡ Auto</b> — Edita y ejecuta en sandbox seguro\n"
        "• <b>🔓 Total</b> — Sin restricciones de permisos"
    )


def format_model_menu_html(
    current_label: str,
    current_id: str | None,
    page: int,
    total_pages: int,
) -> str:
    id_line = f" (<code>{html.escape(current_id)}</code>)" if current_id else ""
    page_info = f"  •  <i>Página {page + 1}/{total_pages}</i>" if total_pages > 1 else ""
    return (
        f"<b>🧠 Selector de Modelo</b>{page_info}\n"
        f"Actual: <b>{html.escape(current_label)}</b>{id_line}\n\n"
        "<i>Elige un modelo rápido (Low/Medium) para cambios ágiles o uno potente (High/XHigh/Opus) para tareas complejas:</i>"
    )


def format_projects_menu_html(active_project: Path | None, has_candidates: bool = True) -> str:
    current_str = (
        f"<code>{html.escape(active_project.name)}</code>"
        if active_project is not None
        else "<i>Ninguno seleccionado</i>"
    )
    if not has_candidates:
        return (
            "<b>📁 Seleccionar proyecto</b>\n"
            f"Actual: {current_str}\n\n"
            "<i>No hay subcarpetas dentro de tu carpeta Proyectos todavía. Crea una carpeta ahí para empezar.</i>"
        )
    return (
        "<b>📁 Seleccionar proyecto</b>\n"
        f"Actual: {current_str}\n\n"
        "Toca una carpeta de tus proyectos o envía <code>/project nombre_carpeta</code>:"
    )


def format_history_button_label(conv: SavedConversation, is_active: bool, max_len: int = 38) -> str:
    icon = "✅" if is_active else "💬"
    time_part = conv.modified[5:] if len(conv.modified) >= 16 else conv.modified
    clean_title = conv.title.replace("/plan ", "").strip()
    avail = max(12, max_len - len(time_part) - 5)
    short_title = clean_title if len(clean_title) <= avail else f"{clean_title[: avail - 1]}…"
    return f"{icon} {time_part} · {short_title}"


def format_history_menu_html(
    project_name: str,
    active_conv_id: str | None,
    conversations: list[SavedConversation],
    page: int,
    page_size: int,
) -> str:
    total = len(conversations)
    if total == 0:
        return (
            "<b>💬 Historial de Conversaciones</b>\n\n"
            "<i>No se encontraron conversaciones guardadas todavía.</i>"
        )

    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    page_info = f"  •  <i>Página {safe_page + 1}/{total_pages}</i>" if total_pages > 1 else ""
    active_str = f"<code>{html.escape(active_conv_id[:8])}</code>" if active_conv_id else "Ninguna (nuevo hilo)"

    lines = [
        f"<b>💬 Historial Guardado</b>{page_info}",
        f"Proyecto actual: <code>{html.escape(project_name)}</code>  •  Activa: {active_str}",
        "",
    ]

    start = safe_page * page_size
    for conv in conversations[start : start + page_size]:
        mark = "✅" if active_conv_id == conv.id else "▸"
        short_title = conv.title if len(conv.title) <= 58 else f"{conv.title[:57]}…"
        lines.append(
            f"{mark} <b>{html.escape(short_title)}</b>\n"
            f"    <code>{html.escape(conv.id[:8])}</code> · {html.escape(conv.modified)} · {html.escape(conv.size)}"
        )

    lines.append("\n<i>Toca una conversación abajo para retomarla en tu móvil:</i>")
    return "\n".join(lines)


_WINDOW_TRANSLATIONS: dict[str, str] = {
    "Weekly Limit Remaining": "Semanal restante",
    "Five Hour Limit Remaining": "Cada 5 horas",
    "Daily Limit Remaining": "Diario restante",
}


def _quota_bar(pct: int) -> str:
    clamped = max(0, min(100, pct))
    filled = round(clamped / 10)
    bar = "█" * filled + "░" * (10 - filled)
    if clamped >= 40:
        dot = "🟢"
    elif clamped >= 15:
        dot = "🟡"
    else:
        dot = "🔴"
    return f"{dot} <code>{bar}</code> <b>{clamped}%</b>"


def _short_reset_time(reset_iso: str | None) -> str:
    if not reset_iso:
        return ""
    # e.g. 2026-12-13T10:14:05Z -> 13/12 10:14 UTC
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})", reset_iso)
    if not m:
        return f" · <i>reinicia {html.escape(reset_iso)}</i>"
    _, month, day, hhmm = m.groups()
    return f" · <i>reinicia {day}/{month} {hhmm} UTC</i>"


def format_usage_html(
    quotas: list[QuotaEntry],
    ram_used_gb: float | None = None,
    ram_total_gb: float | None = None,
    disk_free_gb: float | None = None,
) -> str:
    lines: list[str] = ["<b>📊 Cuota Antigravity y Estado del PC</b>", ""]

    if quotas:
        grouped: dict[str, list[QuotaEntry]] = {}
        for q in quotas:
            grouped.setdefault(q.group, []).append(q)

        for group_name, entries in grouped.items():
            lines.append(f"<b>🧠 {html.escape(group_name)}</b>")
            for entry in entries:
                win_label = _WINDOW_TRANSLATIONS.get(entry.window, entry.window)
                reset_part = _short_reset_time(entry.reset_iso)
                lines.append(
                    f"  • {html.escape(win_label)}: {_quota_bar(entry.remaining_pct)}{reset_part}"
                )
            lines.append("")
    else:
        lines.append("<i>ℹ️ No se pudo obtener el detalle de cuota en este momento.</i>\n")

    pc_lines: list[str] = []
    if ram_used_gb is not None and ram_total_gb and ram_total_gb > 0:
        ram_pct = int(round((ram_used_gb / ram_total_gb) * 100))
        pc_lines.append(
            f"  • RAM usada: <b>{ram_used_gb:.1f} / {ram_total_gb:.1f} GB</b> ({ram_pct}%)"
        )
    if disk_free_gb is not None:
        pc_lines.append(f"  • Disco libre: <b>{disk_free_gb:.1f} GB</b> disponibles")

    if pc_lines:
        lines.append("<b>🖥 Salud de tu PC</b>")
        lines.extend(pc_lines)

    return "\n".join(lines).strip()


def format_progress_message(
    project_name: str,
    mode: str,
    steps: list[str],
    elapsed_sec: float,
    partial_text: str = "",
    model_label: str | None = None,
) -> str:
    mode_badge = html.escape(MODE_SHORT_LABELS.get(mode, mode))
    model_part = f"  •  🧠 {html.escape(model_label)}" if model_label else ""
    elapsed = format_elapsed(elapsed_sec)
    lines: list[str] = [
        f"⏳ <b>Trabajando en</b> <code>{html.escape(project_name)}</code>",
        f"{mode_badge}{model_part}  •  ⏱ {elapsed}",
    ]

    if steps:
        recent = steps[-5:]
        omitted = len(steps) - len(recent)
        lines.append(f"\n<b>Actividad ({len(steps)}):</b>")
        if omitted > 0:
            lines.append(f"<i>… +{omitted} pasos previos</i>")
        for step in recent:
            lines.append(f"▸ {html.escape(step)}")
    else:
        lines.append("\n<i>Iniciando agente…</i>")

    preview = partial_text.strip()
    if preview:
        tail = preview[-450:]
        prefix = "…" if len(preview) > 450 else ""
        # Strip noisy markdown markers from live preview so mobile looks tidy
        clean_tail = re.sub(r"```[A-Za-z0-9_+#.-]*", "", tail).strip()
        if clean_tail:
            lines.append(f"\n<b>Avance:</b>\n<blockquote>{html.escape(prefix + clean_tail)}</blockquote>")

    assembled = "\n".join(lines)
    if len(assembled) > 3800:
        # Trim safely without leaving open HTML tags
        lines_without_preview = lines[:-1] if preview else lines
        assembled = "\n".join(lines_without_preview)[:3800]
    return assembled


def format_completion_header_html(
    project_name: str,
    elapsed_sec: float,
    steps: list[str],
    status: str = "ok",
    detail: str = "",
) -> str:
    elapsed = format_elapsed(elapsed_sec)
    proj = html.escape(project_name)

    if status == "cancelled":
        head = f"⏹ <b>Cancelada</b>  •  <code>{proj}</code>  •  ⏱ {elapsed}"
    elif status == "timeout":
        head = f"⏰ <b>Tiempo agotado</b>  •  <code>{proj}</code>  •  ⏱ {elapsed}"
    elif status == "error":
        head = f"⚠️ <b>Error</b>  •  <code>{proj}</code>  •  ⏱ {elapsed}"
    else:
        step_part = f"  •  {len(steps)} pasos" if steps else ""
        head = f"✅ <b>Listo</b>  •  <code>{proj}</code>  •  ⏱ {elapsed}{step_part}"

    parts = [head]
    if detail:
        parts.append(f"<pre>{html.escape(detail[:1200])}</pre>")
    if steps:
        shown = steps[-12:]
        omitted = len(steps) - len(shown)
        step_lines = [f"• {html.escape(s)}" for s in shown]
        if omitted > 0:
            step_lines.insert(0, f"… +{omitted} pasos previos")
        parts.append(f"<blockquote expandable>{chr(10).join(step_lines)}</blockquote>")

    return "\n".join(parts)


def format_file_button_label(file_change: GitFileChange, max_len: int = 34) -> str:
    icon = GIT_STATUS_ICONS.get(file_change.status, "📄")
    name = Path(file_change.path).name or file_change.path
    if file_change.is_binary:
        stat = "(bin)"
    elif file_change.status == "?":
        stat = f"(+{file_change.added})" if file_change.added else "(nuevo)"
    elif file_change.status == "D":
        stat = f"(-{file_change.deleted})" if file_change.deleted else "(borrado)"
    else:
        stat = f"(+{file_change.added}/-{file_change.deleted})"

    avail = max(10, max_len - len(icon) - len(stat) - 2)
    short_name = name if len(name) <= avail else f"…{name[-(avail - 1):]}"
    return f"{icon} {short_name} {stat}"


def format_git_summary_html(workspace_name: str, summary: GitSummary) -> str:
    files = summary.files
    total_added = sum(f.added for f in files)
    total_deleted = sum(f.deleted for f in files)
    count = len(files)

    header = f"<b>📝 Cambios en</b> <code>{html.escape(workspace_name)}</code>"
    if count > 0:
        file_word = "archivo" if count == 1 else "archivos"
        totals = f"{count} {file_word}  •  <b>+{total_added}</b> / <b>-{total_deleted}</b> líneas"
    else:
        totals = "Cambios detectados"

    lines = [header, totals, ""]

    if files:
        max_display = 12
        for fc in files[:max_display]:
            icon = GIT_STATUS_ICONS.get(fc.status, "📄")
            if fc.is_binary:
                meta = "<i>(binario)</i>"
            elif fc.status == "?":
                meta = f"<i>(nuevo · +{fc.added})</i>" if fc.added else "<i>(nuevo)</i>"
            elif fc.status == "D":
                meta = f"<i>(eliminado · -{fc.deleted})</i>" if fc.deleted else "<i>(eliminado)</i>"
            else:
                meta = f"<i>(+{fc.added} / -{fc.deleted})</i>"
            lines.append(f"{icon} <code>{html.escape(fc.path)}</code>  {meta}")

        if count > max_display:
            lines.append(f"<i>… y {count - max_display} archivos más</i>")
        lines.append("\n<i>Toca un archivo abajo para ver sus cambios aquí mismo.</i>")
    else:
        # Fallback if status_short had output but no structured files parsed
        lines.append(f"<pre>{html.escape(summary.status_short[:1500])}</pre>")

    return "\n".join(lines)


def compact_unified_diff(raw_diff: str, max_lines: int = 90, max_chars: int = 3100) -> tuple[str, bool]:
    """Strip noisy git headers so the diff is crisp and scrollable on mobile."""
    if not raw_diff or not raw_diff.strip():
        return "", False

    clean_lines: list[str] = []
    skip_prefixes = (
        "diff --git ",
        "index ",
        "--- ",
        "+++ ",
        "new file mode ",
        "deleted file mode ",
        "old mode ",
        "new mode ",
        "similarity index ",
        "rename from ",
        "rename to ",
    )
    for line in raw_diff.splitlines():
        if line.startswith(skip_prefixes):
            continue
        clean_lines.append(line)

    truncated = False
    if len(clean_lines) > max_lines:
        clean_lines = clean_lines[:max_lines]
        truncated = True

    out_lines: list[str] = []
    total_chars = 0
    for ln in clean_lines:
        add = len(ln) + (1 if out_lines else 0)
        if out_lines and total_chars + add > max_chars:
            truncated = True
            break
        out_lines.append(ln)
        total_chars += add

    return "\n".join(out_lines), truncated


def format_file_diff_html(
    workspace_name: str,
    file_change: GitFileChange,
    index: int | None = None,
    total: int | None = None,
) -> str:
    icon = GIT_STATUS_ICONS.get(file_change.status, "📄")
    pos = f"  <i>({index + 1}/{total})</i>" if index is not None and total else ""

    if file_change.is_binary:
        stat = "<i>(archivo binario)</i>"
    elif file_change.status == "?":
        stat = f"<i>(nuevo · +{file_change.added} líneas)</i>"
    elif file_change.status == "D":
        stat = f"<i>(eliminado · -{file_change.deleted} líneas)</i>"
    else:
        stat = f"<i>(+{file_change.added} / -{file_change.deleted})</i>"

    header = f"{icon} <code>{html.escape(file_change.path)}</code>{pos}\n{stat}"

    if file_change.is_binary:
        return f"{header}\n\n<i>Vista previa no disponible para archivos binarios.</i>"

    compact, truncated = compact_unified_diff(file_change.diff_text)
    if not compact:
        return f"{header}\n\n<i>Sin líneas de diff para mostrar (puede ser una carpeta o archivo vacío).</i>"

    body = f'<pre><code class="language-diff">{html.escape(compact)}</code></pre>'
    footer = "\n<i>… diff recortado para móvil. Usa «📄 .diff» para verlo entero.</i>" if truncated else ""
    return f"{header}\n{body}{footer}"


class ProgressThrottler:
    """Rate-limit live Telegram message edits to avoid HTTP 429 errors."""

    def __init__(self, min_interval_sec: float = 2.0) -> None:
        self.min_interval_sec = min_interval_sec
        self._last_sent_at: float | None = None
        self._last_text: str | None = None

    def should_send(self, text: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        if text == self._last_text:
            return False
        if self._last_sent_at is not None and (ts - self._last_sent_at) < self.min_interval_sec:
            return False
        self._last_sent_at = ts
        self._last_text = text
        return True
