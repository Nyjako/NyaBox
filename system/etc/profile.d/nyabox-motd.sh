# NyaBox greeting on interactive login: full logo over SSH, one line on the local console
# (the console already shows the logo on its login screen).
if [[ $- == *i* && -z ${NYABOX_GREETED:-} && -r /usr/local/lib/nyabox/common.sh ]]; then
    export NYABOX_GREETED=1
    (
        MS_LIB=/usr/local/lib/nyabox
        # shellcheck source=/dev/null
        source "$MS_LIB/common.sh"
        # shellcheck source=/dev/null
        source "$MS_LIB/stack.sh"
        load_conf 2>/dev/null
        ip=$(host_ip)
        if [[ $(tty 2>/dev/null) == /dev/tty* ]]; then mini_banner; else banner; fi
        where=$(uname -n); is_live && where="LIVE USB"
        dash="http://${ip:-?}"; [[ ${DASHBOARD_PORT:-80} != 80 ]] && dash+=":$DASHBOARD_PORT"
        printf '  %s%s%s  ·  dashboard %s  ·  jellyfin :%s  ·  %snya help%s\n' \
            "$B" "$where" "$N" "$dash" "${JELLYFIN_PORT:-8096}" "$B" "$N"
        [[ $EUID -eq 0 ]] && { echo; print_creds; }
        echo
    )
fi
