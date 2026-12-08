# help: disks: SMART health of every physical disk (also shown in the dashboard)
# shellcheck source=../disks.sh
source "$MS_LIB/disks.sh"
main() {
    need_root
    disks_refresh
}
