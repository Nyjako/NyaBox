# help: NAS shares and disks: add [smb|nfs|disk|9p] | list | remove <name> | apply | edit <name>
# shellcheck source=../storage.sh
source "$MS_LIB/storage.sh"
main() {
    local sub=${1:-list}; [[ $# -gt 0 ]] && shift
    case $sub in
        list|ls) storage_list ;;
        add) need_root; ensure_conf; storage_add "${1:-}" ;;
        remove|rm) need_root; [[ -n ${1:-} ]] || die "usage: mediaserver storage remove <name>"; storage_remove "$1" ;;
        apply) need_root; storage_apply "$@" ;;
        edit) need_root; [[ -f $STORAGE_DIR/${1:-}.conf ]] || die "no storage named ${1:-}"
              "${EDITOR:-nano}" "$STORAGE_DIR/$1.conf"; storage_apply ;;
        *) die "usage: mediaserver storage add|list|remove|apply|edit" ;;
    esac
}
