# help: show dashboard and qBittorrent passwords
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    need_root
    print_creds || die "not started yet - run: nyabox up"
}
