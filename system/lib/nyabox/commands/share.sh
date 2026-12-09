# help: status|apply - SMB file sharing (what's shared is picked from the dashboard's Settings page)
# shellcheck source=../share.sh
source "$MS_LIB/share.sh"
main() {
    local sub=${1:-status}
    case $sub in
        status) share_status ;;
        apply) need_root; share_apply ;;
        *) die "usage: nyabox share status|apply" ;;
    esac
}
