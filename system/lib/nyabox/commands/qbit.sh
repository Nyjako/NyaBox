# help: qBittorrent: password [new] | url | logs   (speed limits, seeding etc. are in the dashboard)
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    local sub=${1:-url}; [[ $# -gt 0 ]] && shift
    case $sub in
        password|passwd)
            need_root
            local pw=${1:-}
            if [[ -z $pw ]]; then
                pw=$(ask_secret "New qBittorrent WebUI password (empty = random)")
                [[ -n $pw ]] || pw=$(randpw 16)
            fi
            [[ ${#pw} -ge 6 ]] || die "qBittorrent needs at least 6 characters"
            [[ $pw =~ ^[^[:space:]\"\'\$\`]+$ ]] || die "password can't contain spaces, quotes, \$ or backticks"
            load_env
            qbit_set_login "${QBIT_USERNAME:-admin}" "$pw"
            info "qBittorrent password changed (user: $QBIT_USERNAME)"
            ;;
        url) load_conf; echo "http://$(host_ip):$QBIT_WEBUI_PORT/   (login: nyabox creds)" ;;
        logs) compose logs -f --tail=100 qbittorrent ;;
        *) die "usage: nyabox qbit password|url|logs" ;;
    esac
}
