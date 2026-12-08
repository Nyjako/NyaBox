"""Host statistics, read from the host's /proc (mounted at $HOST_PROC) and /sys."""
from __future__ import annotations

import os
import time

import psutil

HOST_PROC = os.environ.get("HOST_PROC")
if HOST_PROC and os.path.isdir(HOST_PROC):
    psutil.PROCFS_PATH = HOST_PROC

_last_net: dict = {}
_IGNORED_FS = {"tmpfs", "devtmpfs", "proc", "sysfs", "cgroup2", "overlay", "squashfs", "autofs", "devpts",
               "mqueue", "debugfs", "tracefs", "securityfs", "pstore", "bpf", "configfs", "fusectl",
               "hugetlbfs", "efivarfs", "binfmt_misc", "nsfs", "ramfs", "rpc_pipefs"}
psutil.cpu_percent(interval=None)  # prime


def _host_file(rel: str) -> str:
    base = HOST_PROC if HOST_PROC and os.path.isdir(HOST_PROC) else "/proc"
    return os.path.join(base, rel)


def net_rates() -> list[dict]:
    """Per-interface throughput of the HOST network namespace (pid 1)."""
    path = _host_file("1/net/dev")
    try:
        lines = open(path).read().splitlines()[2:]
    except OSError:
        lines = open("/proc/net/dev").read().splitlines()[2:]
    now = time.time()
    out = []
    for line in lines:
        name, _, rest = line.partition(":")
        name = name.strip()
        if name == "lo" or name.startswith(("veth", "br-", "docker")):
            continue
        f = rest.split()
        rx, tx = int(f[0]), int(f[8])
        prev = _last_net.get(name)
        rx_rate = tx_rate = 0.0
        if prev and now > prev[0]:
            dt = now - prev[0]
            rx_rate, tx_rate = max(0, (rx - prev[1]) / dt), max(0, (tx - prev[2]) / dt)
        _last_net[name] = (now, rx, tx)
        out.append({"iface": name, "rx_rate": rx_rate, "tx_rate": tx_rate, "rx_total": rx, "tx_total": tx})
    return out


def host_mounts() -> dict[str, tuple[str, str]]:
    out = {}
    try:
        for line in open(_host_file("1/mounts")):
            dev, mnt, fs = line.split()[:3]
            if fs not in _IGNORED_FS:
                out[mnt.replace("\\040", " ")] = (dev, fs)
    except OSError:
        pass
    return out


def disks(extra_paths: list[str]) -> list[dict]:
    mounts = host_mounts()
    candidates = ["/srv"] + [p for p in mounts if p.startswith(("/srv", "/mnt"))] + extra_paths
    seen, out = set(), []
    for p in candidates:
        try:
            st = os.statvfs(p)
            dev = os.stat(p).st_dev
        except OSError:
            continue
        if dev in seen:
            continue
        seen.add(dev)
        # find the mount this path lives on (longest prefix)
        mnt = max((m for m in mounts if p == m or p.startswith(m.rstrip("/") + "/")), key=len, default="/")
        src, fs = mounts.get(mnt, ("?", "?"))
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        out.append({"path": mnt if mnt != "/" else p, "device": src, "fs": fs, "total": total,
                    "used": total - free, "free": free, "pct": round(100 * (total - free) / total, 1) if total else 0})
    return out


def temps() -> dict:
    res = {}
    try:
        for chip, entries in psutil.sensors_temperatures().items():
            for e in entries:
                if chip == "coretemp" and e.label.startswith("Package"):
                    res["cpu"] = e.current
                elif chip == "nvme" and "nvme" not in res:
                    res["nvme"] = e.current
                elif chip in ("acpitz",) and "board" not in res:
                    res["board"] = e.current
            if "cpu" not in res and chip in ("k10temp", "coretemp") and entries:
                res["cpu"] = entries[0].current
    except (AttributeError, OSError):
        pass
    return res


def snapshot(extra_paths: list[str]) -> dict:
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    try:
        freq = psutil.cpu_freq()
        mhz = round(freq.current) if freq else None
    except (OSError, NotImplementedError):
        mhz = None
    return {
        "hostname": open("/etc/hostname").read().strip() if os.path.exists("/etc/hostname") else "",
        "uptime": time.time() - psutil.boot_time(),
        "cpu": {"pct": psutil.cpu_percent(interval=None), "per_core": psutil.cpu_percent(interval=None, percpu=True),
                "load": os.getloadavg(), "cores": psutil.cpu_count(), "mhz": mhz},
        "mem": {"total": vm.total, "used": vm.total - vm.available, "pct": vm.percent,
                "swap_used": sw.used, "swap_total": sw.total},
        "temps": temps(),
        "net": net_rates(),
        "disks": disks(extra_paths),
    }
