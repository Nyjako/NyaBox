# help: this list
main() {
    echo "${B}mediaserver${N} - Jellyfin + qBittorrent + dashboard + auto-encoder"
    echo
    local f name text
    for f in "$MS_LIB"/commands/*.sh "$ETC_DIR"/commands/*.sh; do
        [[ -f $f ]] || continue
        name=$(basename "$f" .sh)
        text=$(sed -n 's/^# help: //p' "$f" | head -1)
        printf '  %-13s %s\n' "$name" "$text"
    done
    cat <<'EOT'

Config:  /etc/mediaserver/mediaserver.conf (ports, firewall, USB) -> `mediaserver apply`
         /etc/mediaserver/storage/*.conf (one file per share/disk)  -> `mediaserver storage apply`
Data:    /srv/mediaserver (app data)  /srv/media  /srv/downloads  /srv/scratch
Own commands: drop a file into /etc/mediaserver/commands/<name>.sh with a main() function
Hooks:   executable scripts in /etc/mediaserver/hooks/{pre-up,post-up}.d/ run on every `up`
EOT
}
