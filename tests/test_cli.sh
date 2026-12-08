#!/usr/bin/env bash
# Shell tests for the mediaserver CLI. Run: bash tests/test_cli.sh
# Everything runs against a temporary directory tree - nothing on the machine is touched.
set -uo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export MS_TEST=1 MS_NO_SYSTEMD=1
export MS_LIB=$REPO/system/lib/mediaserver MS_SHARE=$REPO/system/share/mediaserver
export ETC_DIR=$T/etc UNIT_DIR=$T/units RUN_DIR=$T/run DATA_DIR=$T/data
mkdir -p "$UNIT_DIR"
MS="$REPO/system/bin/mediaserver"
pass=0 fail=0
ok()   { echo "  ok   $1"; pass=$((pass+1)); }
bad()  { echo "  FAIL $1"; fail=$((fail+1)); }
check() { local name=$1; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }

echo "== dispatcher"
out=$("$MS" help 2>&1)
check "help lists storage"  grep -q "storage" <<<"$out"
check "help lists firewall" grep -q "firewall" <<<"$out"
check "help lists qbit"     grep -q "qbit" <<<"$out"
check "unknown command falls back to help" grep -q "mediaserver" <<<"$("$MS" nope 2>&1)"
check "bad command name rejected" bash -c "! '$MS' '../x' >/dev/null 2>&1"
mkdir -p "$ETC_DIR/commands"
printf '# help: my own thing\nmain() { echo "hello $*"; }\n' > "$ETC_DIR/commands/hello.sh"
check "local command in /etc/mediaserver/commands" grep -qx "hello world" <<<"$("$MS" hello world)"
check "local command shown in help" grep -q "my own thing" <<<"$("$MS" help)"

echo "== config"
(source "$MS_LIB/common.sh"; ensure_conf; conf_set TORRENT_PORT 51413; conf_set NEW_KEY 'a "quoted" value')
check "conf_set replaces"  grep -qx 'TORRENT_PORT="51413"' "$ETC_DIR/mediaserver.conf"
check "conf_set appends"   grep -qx 'NEW_KEY="a \\"quoted\\" value"' "$ETC_DIR/mediaserver.conf"
check "conf file is private" bash -c "[[ \$(stat -c %a '$ETC_DIR/mediaserver.conf') == 600 ]]"
v=$(source "$MS_LIB/common.sh"; load_conf; echo "$TORRENT_PORT|$JELLYFIN_PORT")
check "load_conf: user value + default" test "$v" = "51413|8096"

echo "== storage"
S=$ETC_DIR/storage; mkdir -p "$S"
printf 'TYPE="smb"\nSERVER="192.168.1.110"\nSHARE="Konrad"\nSMB_VERSION="2.0"\n' > "$S/nas.conf"
printf 'username=u\npassword=p\n' > "$S/nas.cred"
printf 'TYPE="nfs"\nSERVER="10.0.0.5"\nEXPORT="/volume1/video"\n' > "$S/films.conf"
printf 'TYPE="disk"\nUUID="ABCD-1234"\nFSTYPE="ntfs"\n' > "$S/usbdisk.conf"
printf 'TYPE="9p"\nTAG="hostmedia"\n' > "$S/hostmedia.conf"
printf 'TYPE="smb"\n' > "$S/Bad-Name.conf"
"$MS" storage apply >/dev/null 2>&1
check "smb unit"  grep -qx 'What=//192.168.1.110/Konrad' "$UNIT_DIR/mnt-nas.mount"
check "smb opts"  grep -q '^Options=credentials=.*/storage/nas.cred,uid=1000,gid=1000.*vers=2.0' "$UNIT_DIR/mnt-nas.mount"
check "smb waits for network" grep -qx 'After=network-online.target' "$UNIT_DIR/mnt-nas.mount"
check "nfs unit"  grep -qx 'What=10.0.0.5:/volume1/video' "$UNIT_DIR/mnt-films.mount"
check "disk ntfs -> ntfs3 with uid" grep -q '^Type=ntfs3' "$UNIT_DIR/mnt-usbdisk.mount"
check "disk doesn't block boot" grep -qx 'DefaultDependencies=no' "$UNIT_DIR/mnt-usbdisk.mount"
check "disk by uuid" grep -qx 'What=/dev/disk/by-uuid/ABCD-1234' "$UNIT_DIR/mnt-usbdisk.mount"
check "9p unit" grep -q '^Options=trans=virtio' "$UNIT_DIR/mnt-hostmedia.mount"
check "bad name skipped" test ! -e "$UNIT_DIR/mnt-Bad-Name.mount"
check "where = /mnt/<name>" grep -qx 'Where=/mnt/films' "$UNIT_DIR/mnt-films.mount"
echo '[Mount]' > "$UNIT_DIR/mnt-handmade.mount"
rm "$S/films.conf"; "$MS" storage apply >/dev/null 2>&1
check "removed conf -> unit removed" test ! -e "$UNIT_DIR/mnt-films.mount"
check "hand-written units untouched" test -e "$UNIT_DIR/mnt-handmade.mount"
list=$("$MS" storage list 2>&1)
check "list shows smb source" grep -q "//192.168.1.110/Konrad" <<<"$list"
before=$(stat -c %Y "$UNIT_DIR/mnt-nas.mount"); sleep 1; "$MS" storage apply >/dev/null 2>&1
check "unchanged units not rewritten" test "$(stat -c %Y "$UNIT_DIR/mnt-nas.mount")" = "$before"
check "storage remove" bash -c "'$MS' storage remove hostmedia >/dev/null 2>&1 && [[ ! -e '$UNIT_DIR/mnt-hostmedia.mount' && ! -e '$S/hostmedia.conf' ]]"

echo "== firewall"
"$MS" firewall show > "$T/fw.nft" 2>/dev/null
check "rules render" grep -q "chain forward_guard" "$T/fw.nft"
check "custom torrent port used" grep -q 'tcp dport 51413 accept comment "torrent"' "$T/fw.nft"
if command -v nft >/dev/null && nft -c -f "$T/fw.nft" >/dev/null 2>&1; then ok "nft accepts the rules"
elif command -v nft >/dev/null; then
    if nft -c -f "$T/fw.nft" 2>&1 | grep -q "Operation not permitted"; then echo "  skip nft check (no permission)"; else bad "nft accepts the rules"; fi
else echo "  skip nft check (nft not installed)"; fi
(source "$MS_LIB/common.sh"; conf_set FIREWALL no)
"$MS" firewall open 9000 any >/dev/null 2>&1
check "firewall open adds port" grep -qx 'EXTRA_TCP_ANY="9000"' "$ETC_DIR/mediaserver.conf"
"$MS" firewall open 9000/udp lan >/dev/null 2>&1
check "firewall open udp lan" grep -qx 'EXTRA_UDP_LAN="9000"' "$ETC_DIR/mediaserver.conf"
"$MS" firewall close 9000 >/dev/null 2>&1
check "firewall close removes port" grep -qx 'EXTRA_TCP_ANY=""' "$ETC_DIR/mediaserver.conf"
(source "$MS_LIB/common.sh"; conf_set JELLYFIN_FROM sometimes)
check "invalid FROM value rejected" bash -c "! '$MS' firewall show >/dev/null 2>&1"
(source "$MS_LIB/common.sh"; conf_set JELLYFIN_FROM lan; conf_set DASHBOARD_PORT 99999)
check "invalid port rejected" bash -c "! '$MS' firewall show >/dev/null 2>&1"
(source "$MS_LIB/common.sh"; conf_set DASHBOARD_PORT 80)

echo "== deploy.sh"
R=$T/root; "$REPO/deploy.sh" "$R" --with-src >/dev/null
check "cli installed + executable" test -x "$R/usr/local/bin/mediaserver"
check "commands installed" test -f "$R/usr/local/lib/mediaserver/commands/storage.sh"
check "usb helper executable" test -x "$R/usr/local/lib/mediaserver/usb-automount"
check "units installed" test -f "$R/etc/systemd/system/mediaserver-firewall.service"
check "udev rules installed" test -f "$R/etc/udev/rules.d/70-mediaserver-usb-automount.rules"
check "dashboard installed" test -f "$R/opt/mediaserver/mediactl/mediactl/web.py"
check "repo copy for self-update" test -x "$R/opt/mediaserver/src/deploy.sh"
check "no site/ or out/ in repo copy" bash -c "[[ ! -e '$R/opt/mediaserver/src/site' && ! -e '$R/opt/mediaserver/src/out' ]]"
check "/etc/mediaserver untouched by deploy" test ! -e "$R/etc/mediaserver"

echo
echo "$pass passed, $fail failed"
[[ $fail -eq 0 ]]
