# shellcheck shell=bash
# Shared helpers for `mediaserver` commands. Sourced by bin/mediaserver and bin/mediaserver-install.
# Paths can be overridden through the environment (used by the tests).

: "${MS_LIB:=/usr/local/lib/mediaserver}"
: "${MS_SHARE:=/usr/local/share/mediaserver}"
: "${APP_DIR:=/opt/mediaserver}"
: "${SRC_DIR:=/opt/mediaserver/src}"
: "${ETC_DIR:=/etc/mediaserver}"
: "${DATA_DIR:=/srv/mediaserver}"
: "${RUN_DIR:=/run/mediaserver}"
: "${UNIT_DIR:=/etc/systemd/system}"
: "${UDEV_DIR:=/etc/udev/rules.d}"
: "${MS_NO_SYSTEMD:=0}"   # 1 = don't call systemctl/udevadm (tests, chroot)

MEDIA_UID=1000
MEDIA_GID=1000
CONF=$ETC_DIR/mediaserver.conf

# ------------------------------------------------------------------ output
if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' N=$'\e[0m'; else B="" G="" Y="" R="" N=""; fi
die()  { echo "${R}error:${N} $*" >&2; exit 1; }
warn() { echo "${Y}warning:${N} $*" >&2; }
info() { echo "${G}>>${N} $*"; }
need_root() { [[ $EUID -eq 0 || ${MS_TEST:-0} == 1 ]] || die "run as root: sudo mediaserver ${MS_CMD:-} $*"; }

# ------------------------------------------------------------------ prompts
# ask "Question" default  -> prints answer
ask() { local v; read -rp "$1 [$2]: " v </dev/tty; echo "${v:-$2}"; }
# ask_yn "Question" y|n  -> exit status
ask_yn() {
    local v def=$2 hint="y/N"; [[ $def == y ]] && hint="Y/n"
    read -rp "$1 [$hint]: " v </dev/tty
    v=${v:-$def}; [[ ${v,,} == y* ]]
}
ask_secret() { local v; read -rsp "$1: " v </dev/tty; echo >/dev/tty; echo "$v"; }

# ------------------------------------------------------------------ system
is_live() { [[ -d /run/archiso ]]; }
randpw() { tr -dc 'A-Za-z0-9' </dev/urandom | head -c "${1:-16}" || true; }
host_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}'; }
sysd() { [[ $MS_NO_SYSTEMD == 1 ]] && return 0; systemctl "$@"; }

# IPv4 networks of the physical interfaces (what "the LAN" is). Docker/VPN bridges excluded.
detect_lan() {
    ip -4 -o addr show scope global 2>/dev/null \
        | awk '$2 !~ /^(docker|br-|veth|virbr|lo)/ {print $4}' \
        | python3 -c 'import ipaddress,sys; print(" ".join(sorted({str(ipaddress.ip_interface(l.strip()).network) for l in sys.stdin if l.strip()})))'
}

# ------------------------------------------------------------------ config file (/etc/mediaserver/mediaserver.conf)
ensure_conf() {
    install -d -m 700 "$ETC_DIR" "$ETC_DIR/storage" "$ETC_DIR/hooks/pre-up.d" "$ETC_DIR/hooks/post-up.d"
    [[ -f $CONF ]] || install -m 600 "$MS_SHARE/mediaserver.conf.default" "$CONF"
    [[ -f $ETC_DIR/versions.env ]] || install -m 644 "$MS_SHARE/versions.env.default" "$ETC_DIR/versions.env"
}

load_conf() {
    # defaults first, then the user's file - new keys added in updates always have a value
    # shellcheck disable=SC1091
    source "$MS_SHARE/mediaserver.conf.default"
    # shellcheck disable=SC1090
    [[ -f $CONF ]] && source "$CONF"
}

# conf_set KEY VALUE  - replace or append KEY="VALUE" in mediaserver.conf
conf_set() {
    local key=$1 val=$2
    [[ $key =~ ^[A-Z_][A-Z0-9_]*$ ]] || die "bad config key $key"
    [[ -f $CONF ]] || ensure_conf
    if grep -qE "^${key}=" "$CONF"; then
        KEY=$key VAL=$val python3 - "$CONF" <<'EOF'
import os, re, sys
p = sys.argv[1]; k = os.environ["KEY"]; v = os.environ["VAL"].replace('"', '\\"')
s = open(p).read()
s = re.sub(rf'^{k}=.*$', f'{k}="{v}"', s, count=1, flags=re.M)
open(p, "w").write(s)
EOF
    else
        printf '%s="%s"\n' "$key" "${val//\"/\\\"}" >> "$CONF"
    fi
}

# ------------------------------------------------------------------ docker compose
compose() {
    local files=(-f "$APP_DIR/compose.yaml")
    [[ -f $RUN_DIR/gpu.yaml ]] && files+=(-f "$RUN_DIR/gpu.yaml")
    docker compose -p mediaserver --project-directory "$APP_DIR" "${files[@]}" \
        --env-file "$ETC_DIR/versions.env" --env-file "$RUN_DIR/runtime.env" "$@"
}

run_hooks() {  # run_hooks pre-up|post-up
    local d=$ETC_DIR/hooks/$1.d f
    [[ -d $d ]] || return 0
    for f in "$d"/*.sh; do
        [[ -x $f ]] || continue
        info "hook $f"
        "$f" || warn "hook $f failed"
    done
}

# ------------------------------------------------------------------ dashboard database (library folders)
# Adds a folder to the encoder's library list in the dashboard database (if the DB exists yet).
dashboard_add_library() {
    local path=$1 db=$DATA_DIR/mediactl/mediactl.db
    if [[ ! -f $db ]]; then
        # dashboard not started yet: queue it, `up` applies pending folders
        mkdir -p "$ETC_DIR"; echo "$path" >> "$ETC_DIR/pending-library-folders"
        return 0
    fi
    DB=$db P=$path python3 - <<'EOF'
import json, os, sqlite3
c = sqlite3.connect(os.environ["DB"], timeout=30)
row = c.execute("SELECT value FROM settings WHERE key='library_roots'").fetchone()
roots = json.loads(row[0]) if row else ["/srv/media"]
p = os.environ["P"].rstrip("/")
if p not in roots:
    roots.append(p)
    c.execute("INSERT INTO settings(key,value) VALUES('library_roots',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(roots),))
    c.commit()
EOF
}
