# help: VPN: setup | status | up | down | apply | edit  (WireGuard relay client, for remote access without a static IP)
# shellcheck source=../vpn.sh
source "$MS_LIB/vpn.sh"
main() {
    local sub=${1:-status}; [[ $# -gt 0 ]] && shift
    case $sub in
        setup) need_root; vpn_setup ;;
        apply) need_root; vpn_apply ;;
        up) need_root; vpn_up ;;
        down) need_root; vpn_down ;;
        edit) need_root; [[ -f $VPN_CONF ]] || die "not configured yet - run: nyabox vpn setup"
              "${EDITOR:-nano}" "$VPN_CONF"; vpn_apply ;;
        status) vpn_status ;;
        *) die "usage: nyabox vpn setup|status|up|down|apply|edit" ;;
    esac
}
