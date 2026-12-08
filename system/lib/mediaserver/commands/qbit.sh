# help: qBittorrent: password [new] | url | logs   (speed limits, seeding etc. are in the dashboard)
# shellcheck source=../stack.sh
source "$MS_LIB/stack.sh"
main() {
    local sub=${1:-url}; [[ $# -gt 0 ]] && shift
    case $sub in
        password|passwd)
            need_root
            local pw=${1:-}
            if [[ -z $pw ]]; then
                pw=$(ask_secret "New qBittorrent WebUI password (empty = random)")
                [[ -n $pw ]] || pw=$(randpw 16)
            fi
            [[ ${#pw} -ge 6 ]] || die "qBittorrent needs at least 6 characters"
            [[ $pw =~ ^[^[:space:]\"\'\$\`]+$ ]] || die "password can't contain spaces, quotes, \$ or backticks"
            local conf=$DATA_DIR/qbittorrent/qBittorrent/qBittorrent.conf hash
            [[ -f $conf ]] || die "qBittorrent not set up yet - run: mediaserver up"
            hash=$(qbit_hash "$pw")
            compose stop qbittorrent
            CONF_FILE=$conf HASH=$hash python3 - <<'EOP'
import os, re
p = os.environ["CONF_FILE"]; s = open(p).read()
line = 'WebUI\\Password_PBKDF2="' + os.environ["HASH"] + '"'
if re.search(r'^WebUI\\Password_PBKDF2=.*$', s, flags=re.M):
    s = re.sub(r'^WebUI\\Password_PBKDF2=.*$', lambda m: line, s, flags=re.M)
else:
    s = s.replace("[Preferences]\n", "[Preferences]\n" + line + "\n", 1)
open(p, "w").write(s)
EOP
            SECRETS=$ETC_DIR/secrets.env PW=$pw python3 -c 'import os,re; p=os.environ["SECRETS"]; s=open(p).read(); open(p,"w").write(re.sub(r"^QBIT_PASSWORD=.*$", lambda m: "QBIT_PASSWORD="+os.environ["PW"], s, flags=re.M))'
            ensure_runtime >/dev/null
            compose up -d --force-recreate qbittorrent web worker
            info "qBittorrent password changed (user: $(sed -n 's/^QBIT_USERNAME=//p' "$ETC_DIR/secrets.env"))"
            ;;
        url) load_conf; echo "http://$(host_ip):$QBIT_WEBUI_PORT/   (login: mediaserver creds)" ;;
        logs) compose logs -f --tail=100 qbittorrent ;;
        *) die "usage: mediaserver qbit password|url|logs" ;;
    esac
}
