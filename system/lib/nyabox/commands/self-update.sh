# help: update scripts + dashboard from git (git pull in /opt/nyabox/src) and re-apply
main() {
    need_root
    [[ -d $SRC_DIR/.git ]] || die "$SRC_DIR is not a git checkout"
    local branch=${1:-}
    cd "$SRC_DIR" || die "cannot cd to $SRC_DIR"
    if ! git remote get-url origin >/dev/null 2>&1; then
        die "no git remote set. Point it at your repo first:  git -C $SRC_DIR remote add origin https://github.com/<you>/nyabox.git"
    fi
    # mkarchiso strips the executable bit from everything but a short whitelist in build.sh, so
    # a checkout from an older ISO can have scripts git tracks as 755 sitting at 644 on disk -
    # looks like a local edit and blocks the merge below on any commit that touches one. Newer
    # deploy.sh sets this on creation; fix it here too so an existing install self-heals.
    git config core.fileMode false
    git fetch --prune origin
    [[ -n $branch ]] && git checkout "$branch"
    local before; before=$(git rev-parse HEAD)
    git merge --ff-only "@{upstream}" || die "local changes in $SRC_DIR conflict with origin - resolve with git there"
    if [[ $(git rev-parse HEAD) == "$before" && ${FORCE:-0} != 1 ]]; then
        info "already up to date ($(git log -1 --format='%h %s'))"; return 0
    fi
    git log --oneline "$before..HEAD" | sed 's/^/  /'
    "$SRC_DIR/deploy.sh" /
    "$0" packages sync   # installs anything newly required (e.g. samba) - never removes/upgrades
    systemctl daemon-reload
    # Glob for *.path/*.timer units rather than naming each one: this function's own body was
    # loaded into memory before the git pull above, so a unit *name* a just-pulled commit adds
    # to a hardcoded list here wouldn't exist in this running copy yet (bit us once - a new
    # unit's .path watcher silently never got enabled). The glob itself is evaluated against the
    # filesystem right now though, after deploy.sh already wrote any new unit file to $UNIT_DIR,
    # so it's never stale - every such unit just needs WantedBy=multi-user.target, same as these.
    # shellcheck disable=SC2046
    systemctl enable nyabox.service nyabox-firewall.service \
        $(cd "$UNIT_DIR" 2>/dev/null && shopt -s nullglob && echo nyabox-*.path nyabox-*.timer) \
        >/dev/null 2>&1 || true
    udevadm control --reload 2>/dev/null || true
    # re-exec the freshly deployed CLI for the rest
    exec /usr/local/bin/nyabox apply
}
