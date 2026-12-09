# help: status|apply - SMB file sharing (what's shared is picked from the dashboard's Settings page)
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"   # share_apply() needs load_env() to sync the Samba password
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
