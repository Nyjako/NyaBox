# shellcheck shell=bash
# Preparing the container stack: secrets, runtime env, GPU passthrough, first-start config seeds.

ENV_FILE=$ETC_DIR/.env
DEFAULT_PASSWORD=changeme

ensure_runtime() {
    ensure_conf
    load_conf
    install -d -m 755 "$RUN_DIR"
    # Each path is listed explicitly (not just the deepest one): `install -d` only applies
    # -o/-g/-m to the directories it's actually given, not to intermediate ones it has to
    # create along the way - e.g. without listing jellyfin/config too, that bind-mount point
    # (see compose.yaml) would stay root-owned and Jellyfin (running as $MEDIA_UID) couldn't
    # write to it, even though the jellyfin/config/config seed path further down got it right.
    install -d -o "$MEDIA_UID" -g "$MEDIA_GID" -m 775 \
        "$DATA_DIR" "$DATA_DIR/jellyfin/config" "$DATA_DIR/jellyfin/config/config" "$DATA_DIR/jellyfin/cache" \
        "$DATA_DIR/qbittorrent" "$DATA_DIR/qbittorrent/qBittorrent" "$DATA_DIR/mediactl" \
        /srv/media /srv/downloads /srv/scratch

    if [[ ! -f $ENV_FILE ]]; then
        ( umask 077
          cat > "$ENV_FILE" <<EOS
# Generated on first start. CHANGE THESE before trusting this box with anything - either
# \`nyabox creds set\` or the dashboard's Settings page. Shown by \`nyabox creds\`.
ADMIN_PASSWORD=$DEFAULT_PASSWORD
QBIT_USERNAME=admin
QBIT_PASSWORD=$DEFAULT_PASSWORD
JELLYFIN_USERNAME=nyabox
JELLYFIN_PASSWORD=$DEFAULT_PASSWORD
SESSION_SECRET=$(randpw 48)
# Empty = disabled. Set from the dashboard's Settings page to hand out a second, read-only
# login (plus adding torrents/RSS feeds) for someone connecting over the VPN - see \`nyabox vpn\`.
VIEWER_PASSWORD=
EOS
        )
    fi
    # Owned by $MEDIA_UID (not root) and kept at 600: the `web` container runs as that uid (see
    # compose.yaml) and writes this file directly when the dashboard changes a credential, same
    # as the CLI does as root. Re-chowned every run (not just on first create) so an existing
    # root:root .env from before this fix gets picked up on the next `nyabox up`/apply too.
    chown "$MEDIA_UID:$MEDIA_GID" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    # shellcheck disable=SC1090,SC1091
    source "$ENV_FILE"

    local tz render_gid
    tz=$(timedatectl show -p Timezone --value 2>/dev/null || true)
    [[ -z $tz || $tz == UTC ]] && tz=Europe/Warsaw
    render_gid=$(getent group render | cut -d: -f3 || true)
    cat > "$RUN_DIR/runtime.env" <<EOS
PUID=$MEDIA_UID
PGID=$MEDIA_GID
TZ=$tz
RENDER_GID=${render_gid:-0}
HOST_IP=$(host_ip)
HOST_NAME=$(uname -n)
LIVE=$(is_live && echo 1 || echo 0)
DASHBOARD_PORT=$DASHBOARD_PORT
JELLYFIN_PORT=$JELLYFIN_PORT
QBIT_WEBUI_PORT=$QBIT_WEBUI_PORT
TORRENT_PORT=$TORRENT_PORT
EOS

    # Intel GPU passthrough only when a GPU exists (a VM has none -> encoder falls back to x265).
    # The worker's /dev/dri is also what hashcat's OpenCL backend uses for GPU-mode jobs.
    if [[ -e /dev/dri/renderD128 ]]; then
        cat > "$RUN_DIR/gpu.yaml" <<'EOS'
services:
  jellyfin:
    devices: ["/dev/dri:/dev/dri"]
    group_add: ["${RENDER_GID}"]
  worker:
    devices: ["/dev/dri:/dev/dri"]
    group_add: ["${RENDER_GID}"]
EOS
    else
        rm -f "$RUN_DIR/gpu.yaml"
        warn "no Intel GPU (/dev/dri/renderD128): no hardware transcoding, encoder uses CPU (x265)"
    fi

    seed_qbittorrent "$QBIT_USERNAME" "$QBIT_PASSWORD"
    seed_jellyfin
}

qbit_hash() {  # qBittorrent's WebUI password format: PBKDF2-SHA512, 100k rounds, 16 byte salt
    QB_PW="$1" python3 - <<'EOS'
import base64, hashlib, os
salt = os.urandom(16)
key = hashlib.pbkdf2_hmac("sha512", os.environ["QB_PW"].encode(), salt, 100000, 64)
print(f"@ByteArray({base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()})")
EOS
}

seed_qbittorrent() {
    local conf=$DATA_DIR/qbittorrent/qBittorrent/qBittorrent.conf
    [[ -f $conf ]] && return 0
    cat > "$conf" <<EOS
[BitTorrent]
Session\\DefaultSavePath=/srv/downloads
Session\\Port=$TORRENT_PORT
Session\\QueueingSystemEnabled=true

[LegalNotice]
Accepted=true

[Network]
PortForwardingEnabled=true

[Preferences]
Downloads\\SavePath=/srv/downloads/
WebUI\\Username=$1
WebUI\\Password_PBKDF2="$(qbit_hash "$2")"
WebUI\\HostHeaderValidation=false
WebUI\\Port=8080

[RSS]
AutoDownloader\\EnableProcessing=true
Session\\EnableProcessing=true
Session\\RefreshInterval=15
EOS
    chown -R "$MEDIA_UID:$MEDIA_GID" "$DATA_DIR/qbittorrent"
}

# qbit_set_login USER PASS  - change qBittorrent's own WebUI login + keep /etc/nyabox/.env in sync.
# Used by both `nyabox qbit password` and `nyabox creds set`.
qbit_set_login() {
    local user=$1 pass=$2
    local conf=$DATA_DIR/qbittorrent/qBittorrent/qBittorrent.conf hash
    [[ -f $conf ]] || die "qBittorrent not set up yet - run: nyabox up"
    hash=$(qbit_hash "$pass")
    compose stop qbittorrent
    CONF_FILE=$conf QB_USER=$user HASH=$hash python3 - <<'EOP'
import os, re
p = os.environ["CONF_FILE"]; s = open(p).read()
uline = 'WebUI\\Username=' + os.environ["QB_USER"]
pline = 'WebUI\\Password_PBKDF2="' + os.environ["HASH"] + '"'
for pat, line in ((r'^WebUI\\Username=.*$', uline), (r'^WebUI\\Password_PBKDF2=.*$', pline)):
    if re.search(pat, s, flags=re.M):
        s = re.sub(pat, lambda m, line=line: line, s, count=1, flags=re.M)
    else:
        s = s.replace("[Preferences]\n", "[Preferences]\n" + line + "\n", 1)
open(p, "w").write(s)
EOP
    env_set QBIT_USERNAME "$user"
    env_set QBIT_PASSWORD "$pass"
    ensure_runtime >/dev/null
    compose up -d --force-recreate qbittorrent web worker
}

# jellyfin_set_password PASS  - change Jellyfin's own admin password (username stays
# JELLYFIN_USERNAME) via its REST API + keep /etc/nyabox/.env in sync. Used by `nyabox creds set`.
jellyfin_set_password() {
    local pass=$1
    load_env
    JF_URL="http://localhost:${JELLYFIN_PORT}" JF_USER="$JELLYFIN_USERNAME" \
        JF_CUR="$JELLYFIN_PASSWORD" JF_NEW="$pass" python3 <<'EOP' || die "Jellyfin password change failed"
import json, os, urllib.error, urllib.request

url = os.environ["JF_URL"]
auth = 'MediaBrowser Client="NyaBox", Device="nyabox", DeviceId="nyabox-cli", Version="1.0.0"'


def post(path, body, headers):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                  headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.read()


token = json.loads(post("/Users/AuthenticateByName",
                         {"Username": os.environ["JF_USER"], "Pw": os.environ["JF_CUR"]},
                         {"X-Emby-Authorization": auth}))["AccessToken"]
post("/Users/Password", {"CurrentPw": os.environ["JF_CUR"], "NewPw": os.environ["JF_NEW"]},
     {"Authorization": f'MediaBrowser Token="{token}"'})
EOP
    env_set JELLYFIN_PASSWORD "$pass"
}

seed_jellyfin() {
    local enc=$DATA_DIR/jellyfin/config/config/encoding.xml
    [[ -f $enc || ! -e /dev/dri/renderD128 ]] && return 0
    cat > "$enc" <<'EOS'
<?xml version="1.0" encoding="utf-8"?>
<EncodingOptions xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <HardwareAccelerationType>qsv</HardwareAccelerationType>
  <QsvDevice>/dev/dri/renderD128</QsvDevice>
  <EnableHardwareEncoding>true</EnableHardwareEncoding>
  <EnableDecodingColorDepth10Hevc>true</EnableDecodingColorDepth10Hevc>
  <EnableDecodingColorDepth10Vp9>true</EnableDecodingColorDepth10Vp9>
  <EnableTonemapping>true</EnableTonemapping>
  <EnableVppTonemapping>true</EnableVppTonemapping>
  <HardwareDecodingCodecs>
    <string>h264</string>
    <string>hevc</string>
    <string>mpeg2video</string>
    <string>vc1</string>
    <string>vp8</string>
    <string>vp9</string>
  </HardwareDecodingCodecs>
</EncodingOptions>
EOS
    chown "$MEDIA_UID:$MEDIA_GID" "$enc"
}

apply_pending_library() {
    local f=$ETC_DIR/pending-library-folders db=$DATA_DIR/mediactl/mediactl.db i p
    [[ -s $f ]] || return 0
    for i in $(seq 30); do [[ -f $db ]] && break; sleep 2; done
    [[ -f $db ]] || return 0
    sort -u "$f" | while read -r p; do [[ -n $p ]] && dashboard_add_library "$p"; done
    rm -f "$f"
}

# load_env  - source /etc/nyabox/.env (ADMIN_PASSWORD, QBIT_USERNAME, QBIT_PASSWORD, SESSION_SECRET)
load_env() {
    # shellcheck disable=SC1090,SC1091
    [[ -f $ENV_FILE ]] && source "$ENV_FILE"
    return 0
}

# env_set KEY VALUE  - replace or append KEY=VALUE in /etc/nyabox/.env (unquoted: it's a Docker env_file)
env_set() {
    local key=$1 val=$2
    [[ $key =~ ^[A-Z_][A-Z0-9_]*$ ]] || die "bad env key $key"
    [[ -f $ENV_FILE ]] || die "not started yet - run: nyabox up"
    if grep -qE "^${key}=" "$ENV_FILE"; then
        KEY=$key VAL=$val python3 - "$ENV_FILE" <<'EOF'
import os, re, sys
p = sys.argv[1]; k = os.environ["KEY"]; v = os.environ["VAL"]
s = open(p).read()
s = re.sub(rf'^{k}=.*$', lambda m: f'{k}={v}', s, count=1, flags=re.M)
open(p, "w").write(s)
EOF
    else
        printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
    fi
}

creds_are_default() {
    [[ -f $ENV_FILE ]] || return 1
    local ADMIN_PASSWORD QBIT_PASSWORD JELLYFIN_PASSWORD
    load_env
    [[ $ADMIN_PASSWORD == "$DEFAULT_PASSWORD" || $QBIT_PASSWORD == "$DEFAULT_PASSWORD" \
        || $JELLYFIN_PASSWORD == "$DEFAULT_PASSWORD" ]]
}

print_creds() {
    [[ -f $ENV_FILE ]] || return 1
    load_env
    load_conf
    echo "  Dashboard:   password: $ADMIN_PASSWORD"
    echo "  qBittorrent: user: $QBIT_USERNAME   password: $QBIT_PASSWORD"
    echo "  Jellyfin:    user: ${JELLYFIN_USERNAME:-nyabox}   password: ${JELLYFIN_PASSWORD:-?}   (http://$(host_ip):$JELLYFIN_PORT)"
    if [[ -n ${VIEWER_PASSWORD:-} ]]; then
        echo "  Limited/VPN: password: $VIEWER_PASSWORD   (read-only dashboard login, see Settings)"
    else
        echo "  Limited/VPN: disabled   (set one in the dashboard's Settings page to hand out over the VPN)"
    fi
    creds_are_default && warn "still the default password(s) - change them: nyabox creds set (or the dashboard's Settings page)"
    return 0
}

print_urls() {
    local ip; ip=$(host_ip)
    load_conf
    local dash="http://${ip:-<ip>}"; [[ $DASHBOARD_PORT != 80 ]] && dash+=":$DASHBOARD_PORT"
    echo
    mini_banner
    echo "  Dashboard:   $dash/   (or http://$(uname -n).local/)"
    echo "  Jellyfin:    http://${ip:-<ip>}:$JELLYFIN_PORT/"
    echo "  qBittorrent: http://${ip:-<ip>}:$QBIT_WEBUI_PORT/"
    echo "  Passwords:   nyabox creds"
    echo
}
