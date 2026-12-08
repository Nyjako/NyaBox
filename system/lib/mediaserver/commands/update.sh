# help: pull newer container images, rebuild the dashboard, restart
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    need_root
    ensure_runtime
    compose pull --ignore-buildable
    compose build --pull
    compose up -d --remove-orphans
    docker image prune -f >/dev/null
}
