# help: restart containers  [service...]
main() { need_root; compose restart "$@"; }
