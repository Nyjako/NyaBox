"""File sharing (SMB and/or FTP) selection, picked from the dashboard.

The web/worker containers can't bind-mount folders or run smbd/vsftpd themselves (no
CAP_SYS_ADMIN, own mount namespace) - same pattern as storage.py: write the selection into a file
bind-mounted from the host (see compose.yaml), and a host-side systemd path unit
(nyabox-share-watch.path) applies it for real (system/lib/nyabox/share.sh combines the selected
folders into one bind-mounted tree, exported over Samba and/or vsftpd - both serve the exact same
folders, `enabled`/`ftp_enabled` just turn each protocol on or off independently). FTP exists
alongside SMB for exactly one reason: SMB can't carry certain characters (a literal `:` especially
- it's the NTFS alternate-data-stream separator at the wire level) in a path component at all,
mangling or hiding a file with one; FTP has no such restriction.

share.conf is a real bash script, `source`d as root on the host, so every path here must be
validated as strictly as storage.py validates SERVER/SHARE - never just what makes a valid
folder - and is restricted to /srv and /mnt, same as the file browser.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

SHARE_CONF = Path(os.environ.get("NYABOX_SHARE_CONF", "/etc/nyabox/share.conf"))
SHARE_ROOTS = ("/srv", "/mnt")
UNSAFE_CHARS = re.compile(r'["$`\\\n\r]')
_PATH_LINE = re.compile(r'^"(.*)"$')


class ShareError(Exception):
    pass


def get_settings() -> dict:
    enabled, ftp_enabled, paths = False, False, []
    if SHARE_CONF.exists():
        in_paths = False
        for line in SHARE_CONF.read_text().splitlines():
            line = line.strip()
            if line.startswith("ENABLED="):
                enabled = line == 'ENABLED="yes"'
            elif line.startswith("FTP_ENABLED="):
                ftp_enabled = line == 'FTP_ENABLED="yes"'
            elif line.startswith("PATHS=("):
                in_paths = True
            elif in_paths:
                if line == ")":
                    in_paths = False
                    continue
                m = _PATH_LINE.match(line)
                if m:
                    paths.append(m.group(1))
    return {"enabled": enabled, "ftp_enabled": ftp_enabled, "paths": paths}


def set_settings(enabled: bool, paths: list[str], ftp_enabled: bool = False) -> dict:
    clean: list[str] = []
    names: set[str] = set()
    for raw in paths:
        raw = raw.strip()
        if not raw:
            continue
        p = os.path.normpath(raw)
        if UNSAFE_CHARS.search(p):
            raise ShareError(f'{raw}: can\'t contain " $ ` \\')
        if not p.startswith(SHARE_ROOTS):
            raise ShareError(f"{raw}: must be under /srv or /mnt")
        if not os.path.isdir(p):
            raise ShareError(f"{raw}: not a folder")
        name = os.path.basename(p)
        if name in names:
            raise ShareError(f"two selected folders are both named '{name}' - that would collide")
        names.add(name)
        clean.append(p)

    SHARE_CONF.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f'"{p}"\n' for p in clean)
    SHARE_CONF.write_text(
        f'ENABLED="{"yes" if enabled else "no"}"\n'
        f'FTP_ENABLED="{"yes" if ftp_enabled else "no"}"\n'
        f'PATHS=(\n{body})\n'
    )
    return {"enabled": enabled, "ftp_enabled": ftp_enabled, "paths": clean}
