# help: follow logs  [jellyfin|qbittorrent|web|worker]
main() { compose logs -f --tail=200 "$@"; }
