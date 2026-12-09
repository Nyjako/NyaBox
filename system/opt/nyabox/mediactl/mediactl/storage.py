"""Network drives, added from the dashboard.

Mounting is a privileged, host-only operation this container can't do itself (no CAP_SYS_ADMIN,
own mount namespace). So this just writes the same /etc/nyabox/storage/<name>.conf + <name>.cred
files `nyabox storage add` writes on the host, into a directory bind-mounted read-write into this
container (see compose.yaml) - a host-side systemd path unit (nyabox-storage-watch.path) notices
the change and runs `nyabox storage apply` for real, same as the CLI does.

The .conf file gets `source`d as root by the host's storage_load() (system/lib/nyabox/storage.sh),
so SERVER/SHARE must never contain a character that could break out of its "..." quoting or
trigger bash expansion - validation here is deliberately strict about that, not just about what
SMB allows.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

STORAGE_DIR = Path(os.environ.get("NYABOX_STORAGE_DIR", "/etc/nyabox/storage"))
MOUNT_ROOT = Path(os.environ.get("NYABOX_MOUNT_ROOT", "/mnt"))

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,30}$")
# Anything except these four can't break out of the double-quoted value storage_load() sources.
UNSAFE_CHARS = re.compile(r'["$`\\\n\r]')
SMB_VERSIONS = ("3.0", "2.1", "2.0", "1.0")
# SMB_VERSIONS is the kernel cifs.ko `vers=` value (dotted - what storage.sh writes into the
# mount unit); smbclient's own `-m`/"client max protocol" takes its own dialect keywords, not
# that format - smbclient rejected "SMB2.1" outright, failing the preflight test for every share.
_SMBCLIENT_PROTOCOL = {"3.0": "SMB3", "2.1": "SMB2_10", "2.0": "SMB2_02", "1.0": "NT1"}


class StorageError(Exception):
    pass


def _safe(value: str, what: str) -> str:
    value = value.strip()
    if not value or UNSAFE_CHARS.search(value):
        raise StorageError(f'{what} can\'t be empty or contain " $ ` \\')
    return value


def _is_mounted(name: str) -> bool:
    return (MOUNT_ROOT / name).is_mount()


def list_shares() -> list[dict]:
    out = []
    if not STORAGE_DIR.is_dir():
        return out
    for conf in sorted(STORAGE_DIR.glob("*.conf")):
        name = conf.stem
        fields = {"TYPE": "", "SERVER": "", "SHARE": "", "SMB_VERSION": ""}
        for line in conf.read_text().splitlines():
            m = re.match(r'^([A-Z_]+)="(.*)"$', line)
            if m and m.group(1) in fields:
                fields[m.group(1)] = m.group(2)
        out.append({
            "name": name, "type": fields["TYPE"], "server": fields["SERVER"], "share": fields["SHARE"],
            "smb_version": fields["SMB_VERSION"], "mounted": _is_mounted(name),
        })
    return out


def _test_smb(server: str, share: str, username: str, password: str, smb_version: str) -> None:
    if not shutil.which("smbclient"):
        return  # no smbclient in this image build - skip the preflight rather than block adding
    # `share` may be "name/sub/folder" - the kernel cifs client happily mounts a subdirectory of a
    # share that way (what storage.sh's `what="//$SERVER/$SHARE"` relies on), but smbclient's own
    # tree-connect only ever takes the share's own name - treating the whole thing as one would try
    # to connect to a share literally named "name/sub/folder", which doesn't exist
    # (NT_STATUS_BAD_NETWORK_NAME). Connect to just the share, then `-D` into the subdirectory.
    top_share, _, subdir = share.partition("/")
    fd, authfile = tempfile.mkstemp()
    try:
        os.chmod(authfile, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"username={username or 'guest'}\npassword={password}\n")
        cmd = ["smbclient", f"//{server}/{top_share}", "-A", authfile,
               "-m", _SMBCLIENT_PROTOCOL.get(smb_version, "SMB3")]
        if subdir:
            cmd += ["-D", subdir]
        cmd += ["-c", "quit"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired as e:
            raise StorageError(f"{server} didn't respond in time") from e
        except OSError as e:
            raise StorageError(f"couldn't run smbclient: {e}") from e
        if r.returncode != 0:
            msg = (r.stderr or r.stdout or "connection failed").strip().splitlines()[-1]
            raise StorageError(f"couldn't connect to //{server}/{share}: {msg}")
    finally:
        os.unlink(authfile)


def add_smb_share(name: str, server: str, share: str, username: str, password: str,
                   smb_version: str = "3.0", library: bool = True) -> None:
    if not NAME_RE.match(name):
        raise StorageError("name must be lowercase letters, digits and _ (max 31 chars)")
    if (STORAGE_DIR / f"{name}.conf").exists():
        raise StorageError(f"'{name}' already exists")
    server = _safe(server, "server address")
    share = _safe(share, "share name").strip("/")  # "Share/sub/folder/" -> "Share/sub/folder"
    if smb_version not in SMB_VERSIONS:
        raise StorageError(f"smb_version must be one of {', '.join(SMB_VERSIONS)}")
    if "\n" in username or "\n" in password:
        raise StorageError("username/password can't contain a newline")

    _test_smb(server, share, username, password, smb_version)

    STORAGE_DIR.mkdir(mode=0o700, exist_ok=True)
    cred = f"username={username or 'guest'}\npassword={password}\n"
    cred_path = STORAGE_DIR / f"{name}.cred"
    cred_path.write_text(cred)
    cred_path.chmod(0o600)
    conf = (
        f"# {name} - created by the dashboard. Edit on the host, then: nyabox storage apply\n"
        f'TYPE="smb"\nSERVER="{server}"\nSHARE="{share}"\nSMB_VERSION="{smb_version}"\n'
        f'LIBRARY="{"yes" if library else "no"}"\n'
    )
    conf_path = STORAGE_DIR / f"{name}.conf"
    conf_path.write_text(conf)
    conf_path.chmod(0o600)


def remove_share(name: str) -> None:
    if not NAME_RE.match(name):
        raise StorageError("bad name")
    conf_path = STORAGE_DIR / f"{name}.conf"
    if not conf_path.exists():
        raise StorageError(f"no storage named '{name}'")
    conf_path.unlink()
    (STORAGE_DIR / f"{name}.cred").unlink(missing_ok=True)
