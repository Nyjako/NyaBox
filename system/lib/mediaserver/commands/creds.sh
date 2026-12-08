# help: show dashboard and qBittorrent passwords
main() {
    need_root
    [[ -f $ETC_DIR/secrets.env ]] || die "not started yet - run: mediaserver up"
    # shellcheck disable=SC1091
    source "$ETC_DIR/secrets.env"
    load_conf
    echo "Dashboard:   password: $ADMIN_PASSWORD"
    echo "qBittorrent: user: $QBIT_USERNAME   password: $QBIT_PASSWORD"
    echo "Jellyfin:    create your admin account in the setup wizard (http://$(host_ip):$JELLYFIN_PORT)"
}
