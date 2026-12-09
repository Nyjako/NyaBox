# help: check|sync - make sure every package NyaBox needs is installed (sync installs what's missing)
# self-update only pulls code/config, never packages - a feature added later (like samba for
# sharing) needs installing by hand on an already-running server unless this catches it first.
# Only ever *installs* what's missing from system/share/nyabox/install-packages.txt - never
# removes or upgrades anything already there, so it's safe to run unattended from self-update.
main() {
    local sub=${1:-check} missing=() p
    while IFS= read -r p; do
        [[ -n $p ]] || continue
        pacman -Qi "$p" >/dev/null 2>&1 || missing+=("$p")
    done < <(grep -vE '^\s*(#|$)' "$MS_SHARE/install-packages.txt")

    case $sub in
        check)
            if [[ ${#missing[@]} -eq 0 ]]; then
                info "all packages installed"
            else
                warn "missing: ${missing[*]} - run: sudo nyabox packages sync"
            fi ;;
        sync)
            need_root
            if [[ ${#missing[@]} -eq 0 ]]; then info "all packages installed"; return 0; fi
            info "installing missing packages: ${missing[*]}"
            [[ ${MS_TEST:-0} == 1 ]] && { pacman -S --needed --noconfirm "${missing[@]}"; return 0; }
            pacman -Sy --noconfirm >/dev/null || warn "pacman -Sy failed (no network?) - trying anyway with the existing package list"
            pacman -S --needed --noconfirm "${missing[@]}" \
                || warn "couldn't install: ${missing[*]} - try by hand: sudo pacman -S ${missing[*]}"
            ;;
        *) die "usage: nyabox packages check|sync" ;;
    esac
}
