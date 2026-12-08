# help: firewall: status | apply | off | open <port>[/udp] [lan|any] | close <port>[/udp]
# shellcheck source=../firewall.sh
source "$MS_LIB/firewall.sh"
main() {
    local sub=${1:-status}; [[ $# -gt 0 ]] && shift
    case $sub in
        status) fw_status ;;
        apply) need_root; fw_apply ;;
        off) need_root; fw_off; warn "firewall off until the next 'firewall apply' or reboot (set FIREWALL=\"no\" to keep it off)" ;;
        show) fw_render ;;
        open|close)
            need_root; load_conf
            local spec=${1:?port} who=${2:-lan} port proto key cur
            port=${spec%/*}; proto=tcp; [[ $spec == */udp ]] && proto=udp
            [[ $port =~ ^[0-9]+$ ]] || die "port must be a number"
            for key in EXTRA_${proto^^}_LAN EXTRA_${proto^^}_ANY; do
                cur=" ${!key} "; cur=${cur// $port / }; cur=$(echo "$cur" | xargs)
                conf_set "$key" "$cur"
            done
            if [[ $sub == open ]]; then
                [[ $who == lan || $who == any ]] || die "open <port> lan|any"
                key=EXTRA_${proto^^}_${who^^}; load_conf
                conf_set "$key" "$(echo "${!key} $port" | xargs)"
            fi
            fw_apply ;;
        *) die "usage: mediaserver firewall status|apply|off|show|open|close" ;;
    esac
}
