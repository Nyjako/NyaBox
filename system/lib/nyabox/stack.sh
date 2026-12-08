# shellcheck shell=bash
# Preparing the container stack: secrets, runtime env, GPU passthrough, first-start config seeds.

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

    if [[ ! -f $ETC_DIR/secrets.env ]]; then
        ( umask 077
          cat > "$ETC_DIR/secrets.env" <<EOS
# Generated on first start. Shown by \`nyabox creds\`. Change qBittorrent's with \`nyabox qbit password\`.
ADMIN_PASSWORD=$(randpw 14)
QBIT_USERNAME=admin
QBIT_PASSWORD=$(randpw 16)
SESSION_SECRET=$(randpw 48)
EOS
        )
    fi
    # shellcheck disable=SC1091
    source "$ETC_DIR/secrets.env"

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

print_creds() {
    [[ -f $ETC_DIR/secrets.env ]] || return 1
    # shellcheck disable=SC1091
    source "$ETC_DIR/secrets.env"
    load_conf
    echo "  Dashboard:   password: $ADMIN_PASSWORD"
    echo "  qBittorrent: user: $QBIT_USERNAME   password: $QBIT_PASSWORD"
    echo "  Jellyfin:    create your admin account in the setup wizard (http://$(host_ip):$JELLYFIN_PORT)"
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
