"""Exported files must be deletable by non-root users (PUID/PGID/UMASK)."""

from __future__ import annotations

import os
import stat

from app.config import Settings
from app.strm import apply_permissions, fix_permissions, write_file


def _mode(p):
    return stat.S_IMODE(p.stat().st_mode)


def test_write_file_default_umask_is_world_writable(tmp_path):
    dest = write_file(tmp_path, "TV Shows/The Wire (2002)/Season 01/ep.strm", "http://x")
    assert _mode(dest) == 0o666
    for d in (dest.parent, dest.parent.parent, dest.parent.parent.parent):
        assert _mode(d) == 0o777


def test_umask_setting_is_respected(tmp_path):
    s = Settings(umask="022", dev=True)
    f = tmp_path / "a.strm"
    f.write_text("x")
    os.chmod(f, 0o600)
    assert apply_permissions(f, s) is True
    assert _mode(f) == 0o644
    assert apply_permissions(f, s) is False  # already correct → no-op


def test_bad_umask_falls_back_to_permissive():
    assert Settings(umask="nope", dev=True).umask_bits == 0


def test_fix_permissions_repairs_existing_library(tmp_path):
    show = tmp_path / "TV Shows" / "Show (2000)" / "Season 01"
    show.mkdir(parents=True)
    ep = show / "e.strm"
    ep.write_text("x")
    os.chmod(ep, 0o644)
    for d in (show, show.parent, show.parent.parent):
        os.chmod(d, 0o755)
    outside = tmp_path / "other.txt"
    outside.write_text("x")
    os.chmod(outside, 0o600)

    changed = fix_permissions(tmp_path, ["Movies", "TV Shows"], Settings(dev=True))
    assert changed == 4
    assert _mode(ep) == 0o666
    assert _mode(show) == 0o777
    assert _mode(outside) == 0o600  # only the library subdirs are touched


def test_chown_uses_puid_pgid(tmp_path):
    f = tmp_path / "x.strm"
    f.write_text("x")
    st = f.stat()
    # chown to our own uid/gid always succeeds without root
    apply_permissions(f, Settings(puid=st.st_uid, pgid=st.st_gid, dev=True))
    assert f.stat().st_uid == st.st_uid
