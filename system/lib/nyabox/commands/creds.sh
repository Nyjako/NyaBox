# help: creds: show | set   (dashboard + qBittorrent + Jellyfin passwords; `set` is also in the dashboard's Settings page)
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    local sub=${1:-show}
    case $sub in
        show) need_root; print_creds || die "not started yet - run: nyabox up" ;;
        set)
            need_root
            [[ -f $ENV_FILE ]] || die "not started yet - run: nyabox up"
            load_env
            local admin_pw qbit_user qbit_pw jellyfin_pw
            admin_pw=$(ask_secret "New dashboard password (empty = keep current)")
            qbit_user=$(ask "qBittorrent username" "${QBIT_USERNAME:-admin}")
            qbit_pw=$(ask_secret "New qBittorrent password (empty = keep current)")
            jellyfin_pw=$(ask_secret "New Jellyfin password for ${JELLYFIN_USERNAME:-nyabox} (empty = keep current)")
            if [[ -n $admin_pw ]]; then
                [[ ${#admin_pw} -ge 8 ]] || die "dashboard password needs at least 8 characters"
                env_set ADMIN_PASSWORD "$admin_pw"
                compose up -d --force-recreate web worker
            fi
            if [[ -n $qbit_pw || $qbit_user != "$QBIT_USERNAME" ]]; then
                [[ -z $qbit_pw ]] && qbit_pw=$QBIT_PASSWORD
                [[ ${#qbit_pw} -ge 6 ]] || die "qBittorrent needs at least 6 characters"
                qbit_set_login "$qbit_user" "$qbit_pw"
            fi
            if [[ -n $jellyfin_pw ]]; then
                [[ ${#jellyfin_pw} -ge 8 ]] || die "Jellyfin password needs at least 8 characters"
                jellyfin_set_password "$jellyfin_pw"
            fi
            info "credentials updated"
            ;;
        *) die "usage: nyabox creds show|set" ;;
    esac
}
