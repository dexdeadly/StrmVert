"""Turn catalog rows into ``.strm`` / ``.nfo`` files in a Jellyfin/Emby layout.

This module only deals with paths and the filesystem. Building the actual stream
URL from a server's credentials lives in :mod:`app.xtream`; wiring it together
and recording :class:`app.models.Export` rows lives in the exports router.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app.config import Settings, get_settings

log = logging.getLogger(__name__)

_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_EMPTY_GROUP_RE = re.compile(r"\(\s*\)|\[\s*\]|\{\s*\}")
_MULTISPACE_RE = re.compile(r"\s{2,}")


def sanitize_component(name: str) -> str:
    """Make a single path segment safe on Linux/macOS/Windows filesystems."""
    cleaned = _ILLEGAL_RE.sub("", name or "").strip().rstrip(". ")
    cleaned = _MULTISPACE_RE.sub(" ", cleaned)
    return cleaned or "Unknown"


def _fmt(template: str, **values) -> str:
    safe = {key: ("" if value is None else value) for key, value in values.items()}
    try:
        out = template.format(**safe)
    except (KeyError, ValueError, IndexError):
        out = str(safe.get("title") or safe.get("show") or "Unknown")
    out = _EMPTY_GROUP_RE.sub("", out)
    out = _MULTISPACE_RE.sub(" ", out).strip(" -._")
    return out


@dataclass(frozen=True)
class MovieTargets:
    strm_rel: PurePosixPath
    nfo_rel: PurePosixPath


@dataclass(frozen=True)
class EpisodeTargets:
    strm_rel: PurePosixPath
    nfo_rel: PurePosixPath
    show_nfo_rel: PurePosixPath


def movie_targets(settings: Settings, *, title: str, year: int | None) -> MovieTargets:
    folder = sanitize_component(_fmt(settings.movie_folder_template, title=title, year=year))
    stem = sanitize_component(_fmt(settings.movie_file_template, title=title, year=year))
    strm_rel = PurePosixPath(settings.movies_dir) / folder / f"{stem}.strm"
    return MovieTargets(strm_rel=strm_rel, nfo_rel=strm_rel.with_suffix(".nfo"))


def episode_targets(
    settings: Settings, *, show: str, year: int | None, season: int, episode: int
) -> EpisodeTargets:
    show_folder = sanitize_component(
        _fmt(settings.tv_show_folder_template, show=show, year=year)
    )
    season_folder = sanitize_component(
        _fmt(settings.tv_season_template, show=show, year=year, season=season, episode=episode)
    )
    stem = sanitize_component(
        _fmt(settings.tv_episode_template, show=show, year=year, season=season, episode=episode)
    )
    show_root = PurePosixPath(settings.tv_dir) / show_folder
    strm_rel = show_root / season_folder / f"{stem}.strm"
    return EpisodeTargets(
        strm_rel=strm_rel,
        nfo_rel=strm_rel.with_suffix(".nfo"),
        show_nfo_rel=show_root / "tvshow.nfo",
    )


# ---------------------------------------------------------------------------
# Filesystem
# ---------------------------------------------------------------------------


def resolve_within(root: Path, rel: PurePosixPath | str) -> Path:
    """Resolve ``rel`` under ``root``, refusing anything that escapes it."""
    root = root.resolve()
    candidate = (root / Path(str(rel))).resolve()
    if candidate != root and not candidate.is_relative_to(root):
        raise ValueError(f"path escapes MEDIA_ROOT: {rel}")
    return candidate


def apply_permissions(path: Path, settings: Settings | None = None) -> bool:
    """Give ``path`` the configured mode (and PUID/PGID owner). True if changed."""
    settings = settings or get_settings()
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if path.is_symlink():
        return False
    is_dir = path.is_dir()
    mode = (0o777 if is_dir else 0o666) & ~settings.umask_bits
    changed = False
    if (st.st_mode & 0o777) != mode:
        os.chmod(path, mode)
        changed = True
    uid = settings.puid if settings.puid is not None else -1
    gid = settings.pgid if settings.pgid is not None else -1
    if (uid != -1 and st.st_uid != uid) or (gid != -1 and st.st_gid != gid):
        try:
            os.chown(path, uid, gid)
            changed = True
        except PermissionError:
            log.warning("can't chown %s to %s:%s (not running as root?)", path, uid, gid)
    return changed


def _make_dirs(root: Path, directory: Path, settings: Settings) -> None:
    """mkdir -p ``directory`` and apply permissions to every folder it creates."""
    missing: list[Path] = []
    current = directory
    while current != root and current.is_relative_to(root) and not current.exists():
        missing.append(current)
        current = current.parent
    directory.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        apply_permissions(created, settings)


def write_file(root: Path, rel: PurePosixPath | str, content: str) -> Path:
    settings = get_settings()
    dest = resolve_within(root, rel)
    _make_dirs(root.resolve(), dest.parent, settings)
    dest.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
    apply_permissions(dest, settings)
    return dest


def fix_permissions(root: Path, subdirs: Iterable[str], settings: Settings | None = None) -> int:
    """Re-apply permissions to everything under ``root/<subdir>``. Returns the change count.

    Repairs libraries written before PUID/PGID/UMASK existed (root:root 0755/0644).
    """
    settings = settings or get_settings()
    root = root.resolve()
    changed = 0
    for sub in subdirs:
        if not sub:
            continue
        try:
            base = resolve_within(root, sub)
        except ValueError:
            continue
        if not base.is_dir():
            continue
        changed += apply_permissions(base, settings)
        for dirpath, dirnames, filenames in os.walk(base):
            for name in (*dirnames, *filenames):
                try:
                    changed += apply_permissions(Path(dirpath) / name, settings)
                except OSError as exc:
                    log.warning("permission fix failed for %s: %s", Path(dirpath) / name, exc)
    return changed


def write_strm(root: Path, rel: PurePosixPath | str, url: str) -> Path:
    return write_file(root, rel, url.strip())


def delete_files(root: Path, rels: Iterable[PurePosixPath | str | None]) -> None:
    """Delete the given files then prune directories left empty, up to ``root``."""
    root = root.resolve()
    touched: set[Path] = set()
    for rel in rels:
        if not rel:
            continue
        dest = resolve_within(root, rel)
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        touched.add(dest.parent)
    for directory in sorted(touched, key=lambda p: len(p.parts), reverse=True):
        _prune_up(directory, root)


def _prune_up(start: Path, root: Path) -> None:
    current = start
    while current != root and current.is_relative_to(root) and current.is_dir():
        if any(current.iterdir()):
            return
        parent = current.parent
        current.rmdir()
        current = parent
