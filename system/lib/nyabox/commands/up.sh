# help: start the whole stack (or apply changes to it)
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    need_root
    ensure_runtime
    run_hooks pre-up
    compose up -d --build --remove-orphans
    apply_pending_library
    run_hooks post-up
    print_urls
}
