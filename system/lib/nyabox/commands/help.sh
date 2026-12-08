# help: this list
main() {
    banner
    echo
    echo "Usage: ${B}nyabox${N} <command>   or the short form: ${B}nya${N} <command>"
    echo
    local f name text
    for f in "$MS_LIB"/commands/*.sh "$ETC_DIR"/commands/*.sh; do
        [[ -f $f ]] || continue
        name=$(basename "$f" .sh)
        text=$(sed -n 's/^# help: //p' "$f" | head -1)
        printf '  %-13s %s\n' "$name" "$text"
    done
    cat <<'EOT'

Config:  /etc/nyabox/nyabox.conf (ports, firewall, USB) -> `nyabox apply`
         /etc/nyabox/storage/*.conf (one file per share/disk)  -> `nyabox storage apply`
Data:    /srv/nyabox (app data)  /srv/media  /srv/downloads  /srv/scratch
Own commands: drop a file into /etc/nyabox/commands/<name>.sh with a main() function
Hooks:   executable scripts in /etc/nyabox/hooks/{pre-up,post-up}.d/ run on every `up`
EOT
}
