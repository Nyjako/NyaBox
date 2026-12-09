# help: poweroff | reboot | update: power the host, or (apply) run what the dashboard queued
# shellcheck source=../power.sh
source "$MS_LIB/power.sh"
main() {
    need_root
    case ${1:-} in
        poweroff) info "powering off"; sysd poweroff ;;
        reboot) info "rebooting"; sysd reboot ;;
        update) power_update ;;
        apply) power_apply ;;
        *) die "usage: nyabox power poweroff|reboot|update" ;;
    esac
}
