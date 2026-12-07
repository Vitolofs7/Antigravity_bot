from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Literal

ExecutionMode = Literal["plan", "auto", "yolo"]
VALID_MODES: set[str] = {"plan", "auto", "yolo"}


def _norm_key(path: Path) -> str:
    return str(path.resolve())


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.exists() and path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def _is_within_root(candidate: Path, allowed_root: Path | None) -> bool:
    """When `allowed_root` is set, `candidate` must be a strict subdirectory inside `allowed_root`."""
    if allowed_root is None:
        return True
    try:
        if candidate.is_symlink():
            return False
        cand = candidate.resolve()
        root = allowed_root.resolve()
        return cand != root and cand.is_relative_to(root)
    except (OSError, ValueError):
        return False


def _is_forbidden_dir(candidate: Path, forbidden_dirs: tuple[Path, ...]) -> bool:
    if not forbidden_dirs:
        return False
    try:
        cand = candidate.resolve()
        for fdir in forbidden_dirs:
            f_res = fdir.resolve()
            if cand == f_res or cand.is_relative_to(f_res):
                return True
    except (OSError, ValueError):
        return True
    return False


@dataclass
class BotState:
    state_file: Path
    active_project: Path | None = None
    mode: ExecutionMode = "auto"
    model: str | None = None
    conversations: dict[str, str] = field(default_factory=dict)
    recent_projects: list[str] = field(default_factory=list)
    last_plan_prompt: str | None = None
    chat_message_ids: list[int] = field(default_factory=list)
    allowed_root: Path | None = None
    forbidden_dirs: tuple[Path, ...] = ()
    _epochs: dict[str, int] = field(default_factory=dict, repr=False)

    @classmethod
    def load(
        cls,
        state_file: Path,
        default_project: Path | None = None,
        allowed_root: Path | None = None,
        forbidden_dirs: tuple[Path, ...] = (),
    ) -> "BotState":
        resolved_root = allowed_root.resolve() if allowed_root is not None else None
        resolved_forbidden = tuple(d.resolve() for d in forbidden_dirs)

        def _is_usable(p: Path) -> bool:
            return (
                _safe_is_dir(p)
                and _is_within_root(p, resolved_root)
                and not _is_forbidden_dir(p, resolved_forbidden)
            )

        fallback: Path | None = None
        if default_project is not None and _is_usable(default_project):
            fallback = default_project.resolve()

        if not state_file.exists():
            recents_init = [_norm_key(fallback)] if fallback is not None else []
            instance = cls(
                state_file=state_file,
                active_project=fallback,
                recent_projects=recents_init,
                allowed_root=resolved_root,
                forbidden_dirs=resolved_forbidden,
            )
            instance.save()
            return instance

        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}

        raw_active = raw.get("active_project")
        active_proj: Path | None = fallback
        if isinstance(raw_active, str) and raw_active.strip():
            saved_proj = Path(raw_active)
            if _is_usable(saved_proj):
                active_proj = saved_proj.resolve()

        saved_mode = raw.get("mode", "auto")
        if saved_mode == "yolo" or saved_mode not in VALID_MODES:
            mode: ExecutionMode = "auto"
        else:
            mode = saved_mode  # type: ignore[assignment]

        recents: list[str] = []
        for item in raw.get("recent_projects", []):
            if not isinstance(item, str) or not item.strip():
                continue
            p = Path(item)
            if _is_usable(p):
                norm = _norm_key(p)
                if norm not in recents:
                    recents.append(norm)
        if active_proj is not None and _norm_key(active_proj) not in recents:
            recents.insert(0, _norm_key(active_proj))

        instance = cls(
            state_file=state_file,
            active_project=active_proj,
            mode=mode,
            model=raw.get("model") or None,
            conversations=dict(raw.get("conversations", {})),
            recent_projects=recents[:15],
            last_plan_prompt=raw.get("last_plan_prompt") or None,
            chat_message_ids=[
                int(x) for x in raw.get("chat_message_ids", []) if isinstance(x, int)
            ][-300:],
            allowed_root=resolved_root,
            forbidden_dirs=resolved_forbidden,
        )
        instance.save()
        return instance

    def save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = self.state_file.with_suffix(".tmp")
        payload = {
            "active_project": _norm_key(self.active_project) if self.active_project is not None else None,
            "mode": self.mode,
            "model": self.model,
            "conversations": self.conversations,
            "recent_projects": self.recent_projects[:15],
            "last_plan_prompt": self.last_plan_prompt,
            "chat_message_ids": self.chat_message_ids[-300:],
        }
        tmp_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_file.replace(self.state_file)

    def set_active_project(self, project_dir: Path) -> None:
        try:
            if project_dir.is_symlink():
                raise ValueError("Acceso restringido: no se permiten enlaces simbólicos.")
            resolved = project_dir.resolve()
            is_valid = resolved.exists() and resolved.is_dir()
        except OSError as exc:
            raise ValueError(f"La ruta no es una carpeta válida: {project_dir}") from exc

        if not is_valid:
            raise ValueError(f"La ruta no es una carpeta válida: {project_dir}")

        if not _is_within_root(resolved, self.allowed_root):
            raise ValueError(
                f"Acceso restringido: debes elegir una subcarpeta dentro de {self.allowed_root}"
            )

        if _is_forbidden_dir(resolved, self.forbidden_dirs):
            raise ValueError(
                "Acceso restringido: la carpeta interna del bot está protegida por seguridad."
            )

        self.active_project = resolved
        key = _norm_key(resolved)
        if key in self.recent_projects:
            self.recent_projects.remove(key)
        self.recent_projects.insert(0, key)
        self.recent_projects = self.recent_projects[:15]
        self.last_plan_prompt = None
        self.save()

    def get_epoch(self, project: Path | None = None) -> int:
        target = project or self.active_project
        if target is None:
            return 0
        return self._epochs.get(_norm_key(target), 0)

    def get_conversation_id(self, project: Path | None = None) -> str | None:
        target = project or self.active_project
        if target is None:
            return None
        return self.conversations.get(_norm_key(target))

    def set_conversation_id(
        self,
        conversation_id: str,
        project: Path | None = None,
        expected_epoch: int | None = None,
    ) -> None:
        if not conversation_id:
            return
        target = project or self.active_project
        if target is None:
            return
        key = _norm_key(target)
        if expected_epoch is not None and self.get_epoch(target) != expected_epoch:
            return
        self.conversations[key] = conversation_id
        self.save()

    def clear_conversation(self, project: Path | None = None) -> None:
        target = project or self.active_project
        if target is not None:
            key = _norm_key(target)
            self._epochs[key] = self._epochs.get(key, 0) + 1
            self.conversations.pop(key, None)
            if self.active_project is not None and key == _norm_key(self.active_project):
                self.last_plan_prompt = None
        else:
            self.last_plan_prompt = None
        self.save()

    def set_mode(self, mode: ExecutionMode) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Modo inválido: {mode}")
        self.mode = mode
        self.save()

    def set_model(self, model_id: str | None) -> None:
        cleaned = model_id.strip() if isinstance(model_id, str) else ""
        self.model = cleaned or None
        self.save()

    def set_last_plan_prompt(self, prompt: str | None) -> None:
        self.last_plan_prompt = prompt
        self.save()

    def record_message_ids(self, ids: list[int]) -> None:
        changed = False
        existing = set(self.chat_message_ids)
        for mid in ids:
            if isinstance(mid, int) and mid > 0 and mid not in existing:
                self.chat_message_ids.append(mid)
                existing.add(mid)
                changed = True
        if changed:
            self.chat_message_ids = self.chat_message_ids[-300:]
            self.save()

    def pop_tracked_message_ids(self) -> list[int]:
        items = list(self.chat_message_ids)
        self.chat_message_ids.clear()
        self.save()
        return items

    def list_candidate_projects(self, projects_root: Path, limit: int = 12) -> list[Path]:
        seen: set[str] = set()
        result: list[Path] = []
        boundary = self.allowed_root
        resolved_projects_root = projects_root.resolve() if _safe_is_dir(projects_root) else None

        def add_dir(p: Path) -> None:
            if not _safe_is_dir(p):
                return
            resolved_p = p.resolve()
            # Never include the container folder `projects_root` itself as a project option
            if resolved_projects_root is not None and resolved_p == resolved_projects_root:
                return
            if not _is_within_root(resolved_p, boundary):
                return
            if _is_forbidden_dir(resolved_p, self.forbidden_dirs):
                return
            norm = _norm_key(resolved_p)
            if norm not in seen:
                seen.add(norm)
                result.append(resolved_p)

        if self.active_project is not None:
            add_dir(self.active_project)
        for rec in self.recent_projects:
            add_dir(Path(rec))

        if _safe_is_dir(projects_root):
            try:
                entries = list(projects_root.iterdir())
            except OSError:
                entries = []
            subdirs = sorted(
                (d for d in entries if _safe_is_dir(d) and not d.name.startswith(".")),
                key=lambda d: d.name.lower(),
            )
            for d in subdirs:
                add_dir(d)
                if len(result) >= limit:
                    break

        return result[:limit]
