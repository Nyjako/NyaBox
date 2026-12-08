# help: mode, IP, containers, storage, firewall
# shellcheck source=../storage.sh
source "$MS_LIB/storage.sh"
main() {
    load_conf
    mini_banner
    echo "${B}Mode:${N} $(is_live && echo 'LIVE USB (changes are lost on reboot)' || echo installed)   ${B}IP:${N} $(host_ip)"
    echo
    compose ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}' 2>/dev/null || echo "stack not running (nyabox up)"
    echo
    storage_list
    echo
    if nft list table inet nyabox >/dev/null 2>&1; then echo "${B}Firewall:${N} on (nyabox firewall status)"; else echo "${B}Firewall:${N} ${Y}off${N}"; fi
}
