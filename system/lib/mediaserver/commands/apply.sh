# help: apply /etc/mediaserver/mediaserver.conf (firewall, storage units, ports) and restart what changed
main() {
    need_root
    "$0" storage apply
    "$0" firewall apply
    "$0" up
}
