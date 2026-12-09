# shellcheck shell=bash
# Shared helpers for `nyabox` commands. Sourced by bin/nyabox and bin/nyabox-install.
# Paths can be overridden through the environment (used by the tests).

: "${MS_LIB:=/usr/local/lib/nyabox}"
: "${MS_SHARE:=/usr/local/share/nyabox}"
: "${APP_DIR:=/opt/nyabox}"
: "${SRC_DIR:=/opt/nyabox/src}"
: "${ETC_DIR:=/etc/nyabox}"
: "${DATA_DIR:=/srv/nyabox}"
: "${RUN_DIR:=/run/nyabox}"
: "${UNIT_DIR:=/etc/systemd/system}"
: "${UDEV_DIR:=/etc/udev/rules.d}"
: "${WG_DIR:=/etc/wireguard}"
: "${MS_NO_SYSTEMD:=0}"   # 1 = don't call systemctl/udevadm (tests, chroot)

MEDIA_UID=1000
MEDIA_GID=1000
CONF=$ETC_DIR/nyabox.conf

# ------------------------------------------------------------------ output
if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' M=$'\e[38;5;212m' D=$'\e[2m' N=$'\e[0m'
else B="" G="" Y="" R="" M="" D="" N=""; fi
die()  { echo "${R}error:${N} $*" >&2; exit 1; }
warn() { echo "${Y}warning:${N} $*" >&2; }
info() { echo "${G}>>${N} $*"; }
need_root() { [[ $EUID -eq 0 || ${MS_TEST:-0} == 1 ]] || die "run as root: sudo nyabox ${MS_CMD:-} $*"; }

# media_chown PATH...  - chown to $MEDIA_UID:$MEDIA_GID. Skipped under MS_TEST: real deployments
# always run this as root (chown to any uid always succeeds there), but a test sandbox usually
# runs as an unprivileged, non-$MEDIA_UID user, where chowning to a *different* uid is EPERM.
media_chown() { [[ ${MS_TEST:-0} == 1 ]] && return 0; chown "$MEDIA_UID:$MEDIA_GID" "$@"; }

# ------------------------------------------------------------------ banner
# banner [--plain]   the NyaBox logo. Gradient colors on a terminal, pure ASCII without UTF-8.
banner() {
    local f=$MS_SHARE/banner.txt
    [[ ${LC_ALL:-${LC_CTYPE:-${LANG:-}}} =~ [Uu][Tt][Ff]-?8 ]] || f=$MS_SHARE/banner-ascii.txt
    [[ -f $f ]] || return 0
    if [[ -t 1 && ${1:-} != --plain && -z ${NO_COLOR:-} ]]; then
        local colors=(225 225 225 218 212 177 141 111 117) i=0 line
        while IFS= read -r line; do
            if [[ $line == *"by Nyjako"* ]]; then
                printf '\e[2m%s\e[0m\e[1;38;5;212m%s\e[0m\n' "${line%by Nyjako}" "by Nyjako"
            else
                printf '\e[38;5;%sm%s\e[0m\n' "${colors[i]:-117}" "$line"
            fi
            i=$((i + 1))
        done < "$f"
    else
        cat "$f"
    fi
}
# one-line version for headers
mini_banner() { printf '%s=^.^=%s %sNyaBox%s %s· by Nyjako%s\n' "${M:-}" "${N}" "${B}" "${N}" "${D:-}" "${N}"; }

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

# ------------------------------------------------------------------ config file (/etc/nyabox/nyabox.conf)
ensure_conf() {
    install -d -m 700 "$ETC_DIR" "$ETC_DIR/storage" "$ETC_DIR/hooks/pre-up.d" "$ETC_DIR/hooks/post-up.d"
    [[ -f $CONF ]] || install -m 600 "$MS_SHARE/nyabox.conf.default" "$CONF"
    [[ -f $ETC_DIR/versions.env ]] || install -m 644 "$MS_SHARE/versions.env.default" "$ETC_DIR/versions.env"
    # Dashboard's power off/reboot/update buttons write an action word here (see power.sh); has to
    # pre-exist so Docker can bind-mount it as a file (see compose.yaml) instead of a directory, and
    # has to be writable by the web container's uid, same as .env.
    [[ -f $ETC_DIR/power-request ]] || install -m 600 /dev/null "$ETC_DIR/power-request"
    media_chown "$ETC_DIR/power-request"
    # Dashboard's Settings -> Sharing card writes the SMB export selection here (see share.sh);
    # same reasons as power-request - has to pre-exist for the bind mount, writable by the web uid.
    if [[ ! -f $ETC_DIR/share.conf ]]; then
        printf 'ENABLED="no"\nPATHS=()\n' > "$ETC_DIR/share.conf"
        chmod 600 "$ETC_DIR/share.conf"
    fi
    media_chown "$ETC_DIR/share.conf"
}

load_conf() {
    # defaults first, then the user's file - new keys added in updates always have a value
    # shellcheck disable=SC1091
    source "$MS_SHARE/nyabox.conf.default"
    # shellcheck disable=SC1090
    [[ -f $CONF ]] && source "$CONF"
    return 0   # own exit status must not depend on whether $CONF exists yet (callers run under set -e)
}

# conf_set KEY VALUE  - replace or append KEY="VALUE" in nyabox.conf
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
    docker compose -p nyabox --project-directory "$APP_DIR" "${files[@]}" \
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
