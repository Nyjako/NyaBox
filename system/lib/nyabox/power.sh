# shellcheck shell=bash
# Power off / reboot / update, requested from the dashboard: same unprivileged-container-writes-a-
# file, privileged-host-service-applies-it pattern as storage.sh (see compose.yaml's power-request
# bind mount and nyabox-power-watch.path). The dashboard can't do any of these itself - no
# CAP_SYS_BOOT, and "update" means replacing the very container that would be running it.

POWER_REQUEST_FILE=$ETC_DIR/power-request

# power_update  - git pull + redeploy (nyabox self-update), recording progress into the dashboard's
# db (same host-writes-sqlite-directly pattern as disks_refresh in disks.sh) so the dashboard can
# show whether an update it triggered is still running and how it went.
power_update() {
    local db=$DATA_DIR/mediactl/mediactl.db
    if [[ -f $db ]]; then
        DB="$db" python3 - <<'EOF'
import json, os, sqlite3, time
c = sqlite3.connect(os.environ["DB"], timeout=30)
c.execute("INSERT INTO settings(key,value) VALUES('_state:update',?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
          (json.dumps({"running": True, "started": time.time()}),))
c.commit()
EOF
    fi
    local ok=1 out
    out=$("$0" self-update 2>&1) || ok=0
    printf '%s\n' "$out"
    if [[ -f $db ]]; then
        DB="$db" OK="$ok" OUT="$out" python3 - <<'EOF'
import json, os, sqlite3, time
c = sqlite3.connect(os.environ["DB"], timeout=30)
c.execute("INSERT INTO settings(key,value) VALUES('_state:update',?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
          (json.dumps({"running": False, "ok": os.environ["OK"] == "1", "finished": time.time(),
                       "message": os.environ["OUT"][-2000:]}),))
c.commit()
EOF
    fi
}

# power_apply  - run (and clear) whatever the dashboard last requested. A no-op when there's
# nothing pending, so nyabox-power-watch.path firing on the file being cleared doesn't loop.
power_apply() {
    [[ -s $POWER_REQUEST_FILE ]] || return 0
    local action; action=$(<"$POWER_REQUEST_FILE")
    : > "$POWER_REQUEST_FILE"
    case $action in
        poweroff|reboot|update) info "dashboard requested: $action"; "$0" power "$action" ;;
        "") ;;
        *) warn "unknown queued power action '$action'" ;;
    esac
}
