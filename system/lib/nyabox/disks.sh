# shellcheck shell=bash
# SMART health: `nyabox disks` runs smartctl on every physical disk and writes a summary into
# the dashboard's database (same host-writes-sqlite-directly pattern as dashboard_add_library
# in common.sh), so the Overview page can show disk health without the container needing raw
# /dev access, which it doesn't have (no CAP_SYS_ADMIN, not its own disks).

# disks_refresh  - query every physical disk's SMART health and store a summary in the
# dashboard's database; also prints a human-readable table (used by both the CLI command and
# the nyabox-smart.timer, whose stdout just goes to the journal).
disks_refresh() {
    local db=$DATA_DIR/mediactl/mediactl.db
    if [[ ! -f $db ]]; then
        warn "dashboard not started yet - run: nyabox up"
        return 1
    fi
    DB="$db" python3 - <<'EOF'
import json
import os
import sqlite3
import subprocess
import time

ATA_ATTR_IDS = {5: "reallocated_sectors", 197: "pending_sectors", 198: "offline_uncorrectable"}


def disk_names() -> list[str]:
    try:
        r = subprocess.run(["lsblk", "-J", "-o", "NAME,TYPE"], capture_output=True, text=True, timeout=10, check=True)
        out = json.loads(r.stdout)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return []
    return [d["name"] for d in out.get("blockdevices", []) if d.get("type") == "disk"]


def smart_one(name: str) -> dict:
    dev = f"/dev/{name}"
    out = {
        "device": dev, "model": None, "serial": None, "type": "unknown", "supported": False,
        "passed": None, "temperature_c": None, "power_on_hours": None,
        "reallocated_sectors": None, "pending_sectors": None, "offline_uncorrectable": None,
        "percentage_used": None, "media_errors": None, "error": None, "checked_at": time.time(),
    }
    try:
        r = subprocess.run(["smartctl", "-a", "-j", dev], capture_output=True, text=True, timeout=20)
        j = json.loads(r.stdout) if r.stdout.strip() else {}
    except FileNotFoundError:
        out["error"] = "smartmontools not installed"
        return out
    except (subprocess.SubprocessError, json.JSONDecodeError) as e:
        out["error"] = str(e)
        return out

    errors = [m["string"] for m in j.get("smartctl", {}).get("messages", []) if m.get("severity") == "error"]
    out["model"] = j.get("model_name")
    out["serial"] = j.get("serial_number")
    out["type"] = j.get("device", {}).get("type", "unknown")
    out["supported"] = not errors
    out["error"] = "; ".join(errors) or None
    if "smart_status" in j:
        out["passed"] = j["smart_status"].get("passed")
    if "temperature" in j:
        out["temperature_c"] = j["temperature"].get("current")
    if "power_on_time" in j:
        out["power_on_hours"] = j["power_on_time"].get("hours")
    for attr in j.get("ata_smart_attributes", {}).get("table", []):
        key = ATA_ATTR_IDS.get(attr.get("id"))
        if key:
            out[key] = (attr.get("raw") or {}).get("value")
    nvme = j.get("nvme_smart_health_information_log")
    if nvme:
        out["percentage_used"] = nvme.get("percentage_used")
        out["media_errors"] = nvme.get("media_errors")
        if out["temperature_c"] is None:
            out["temperature_c"] = nvme.get("temperature")
        if out["power_on_hours"] is None:
            out["power_on_hours"] = nvme.get("power_on_hours")
    return out


results = [smart_one(n) for n in disk_names()]

conn = sqlite3.connect(os.environ["DB"], timeout=30)
conn.execute("INSERT INTO settings(key,value) VALUES('_state:smart',?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(results),))
conn.commit()

print(f"{'DEVICE':<12} {'MODEL':<24} {'HEALTH':<8} {'TEMP':<6} {'POWER-ON'}")
for d in results:
    health = "n/a" if not d["supported"] else "PASSED" if d["passed"] else "FAILED" if d["passed"] is False else "unknown"
    temp = f"{d['temperature_c']:.0f}C" if d["temperature_c"] is not None else "-"
    hours = f"{d['power_on_hours']}h" if d["power_on_hours"] is not None else "-"
    print(f"{d['device']:<12} {str(d['model'] or '?'):<24} {health:<8} {temp:<6} {hours}")
    if d["error"]:
        print(f"             {d['error']}")
EOF
}
