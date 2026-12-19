#!/usr/bin/env bash
# Shell tests for the nyabox CLI. Run: bash tests/test_cli.sh
# Everything runs against a temporary directory tree - nothing on the machine is touched.
set -uo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export MS_TEST=1 MS_NO_SYSTEMD=1
export MS_LIB=$REPO/system/lib/nyabox MS_SHARE=$REPO/system/share/nyabox
export ETC_DIR=$T/etc UNIT_DIR=$T/units RUN_DIR=$T/run DATA_DIR=$T/data WG_DIR=$T/wireguard
mkdir -p "$UNIT_DIR"
MS="$REPO/system/bin/nyabox"
pass=0 fail=0
ok()   { echo "  ok   $1"; pass=$((pass+1)); }
bad()  { echo "  FAIL $1"; fail=$((fail+1)); }
check() { local name=$1; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }

echo "== before first run (no /etc/nyabox yet, as on a fresh boot)"
check "firewall show works before nyabox.conf exists" "$MS" firewall show
check "/etc/nyabox not created just by reading config" test ! -e "$ETC_DIR/nyabox.conf"

echo "== dispatcher"
out=$("$MS" help 2>&1)
check "help lists storage"  grep -q "storage" <<<"$out"
check "help lists firewall" grep -q "firewall" <<<"$out"
check "help lists qbit"     grep -q "qbit" <<<"$out"
check "unknown command falls back to help" grep -q "nyabox" <<<"$("$MS" nope 2>&1)"
check "bad command name rejected" bash -c "! '$MS' '../x' >/dev/null 2>&1"
mkdir -p "$ETC_DIR/commands"
printf '# help: my own thing\nmain() { echo "hello $*"; }\n' > "$ETC_DIR/commands/hello.sh"
check "local command in /etc/nyabox/commands" grep -qx "hello world" <<<"$("$MS" hello world)"
check "local command shown in help" grep -q "my own thing" <<<"$("$MS" help)"

echo "== banner + nya alias"
check "nya alias runs nyabox" grep -q "storage" <<<"$("$REPO/system/bin/nya" help 2>&1)"
check "banner has the name" grep -q "███╗   ██╗" <<<"$(LANG=en_US.UTF-8 "$MS" banner --plain)"
check "banner is signed" grep -q "by Nyjako" <<<"$(LANG=en_US.UTF-8 "$MS" banner --plain)"
check "ASCII fallback without UTF-8" bash -c "LC_ALL=C '$MS' banner --plain | grep -q '|_|' && ! LC_ALL=C '$MS' banner --plain | grep -q '█'"
check "banner lines fit 80 columns" python3 -c "import sys; sys.exit(any(len(l.rstrip(chr(10))) > 80 for f in sys.argv[1:] for l in open(f, encoding='utf-8')))" "$REPO/system/share/nyabox/banner.txt" "$REPO/system/share/nyabox/banner-ascii.txt"

echo "== config"
(source "$MS_LIB/common.sh"; ensure_conf; conf_set TORRENT_PORT 51413; conf_set NEW_KEY 'a "quoted" value')
check "conf_set replaces"  grep -qx 'TORRENT_PORT="51413"' "$ETC_DIR/nyabox.conf"
check "conf_set appends"   grep -qx 'NEW_KEY="a \\"quoted\\" value"' "$ETC_DIR/nyabox.conf"
check "conf file is private" bash -c "[[ \$(stat -c %a '$ETC_DIR/nyabox.conf') == 600 ]]"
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

echo "== disks (SMART)"
# Real lsblk/smartctl need actual hardware (and usually root) - fake them so the parsing and
# sqlite write can be checked deterministically.
FAKEBIN=$T/fakebin; mkdir -p "$FAKEBIN"
cat > "$FAKEBIN/lsblk" <<'EOF'
#!/usr/bin/env bash
echo '{"blockdevices": [{"name":"sda","type":"disk"},{"name":"sda1","type":"part"},
                        {"name":"nvme0n1","type":"disk"},{"name":"vbad","type":"disk"}]}'
EOF
cat > "$FAKEBIN/smartctl" <<'EOF'
#!/usr/bin/env bash
dev=${*: -1}
case $dev in
  /dev/sda) cat <<'JSON'
{"device":{"type":"ata"},"model_name":"Fake HDD","serial_number":"ATA123",
 "smart_status":{"passed":true},"temperature":{"current":35},"power_on_time":{"hours":1234},
 "ata_smart_attributes":{"table":[{"id":5,"raw":{"value":0}},{"id":197,"raw":{"value":2}}]}}
JSON
    ;;
  /dev/nvme0n1) cat <<'JSON'
{"device":{"type":"nvme"},"model_name":"Fake NVMe","serial_number":"NVME456",
 "smart_status":{"passed":true},
 "nvme_smart_health_information_log":{"percentage_used":5,"media_errors":0,"temperature":40,"power_on_hours":500}}
JSON
    ;;
  /dev/vbad) echo '{"smartctl":{"messages":[{"string":"Unable to detect device type","severity":"error"}]}}'; exit 1 ;;
esac
EOF
chmod +x "$FAKEBIN/lsblk" "$FAKEBIN/smartctl"
mkdir -p "$DATA_DIR/mediactl"
python3 -c "import sqlite3; c=sqlite3.connect('$DATA_DIR/mediactl/mediactl.db'); c.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)'); c.commit()"
out=$(PATH="$FAKEBIN:$PATH" "$MS" disks 2>&1)
check "disks prints ATA health" grep -q "FAKE HDD" <<<"${out^^}"
check "disks prints NVMe health" grep -q "FAKE NVME" <<<"${out^^}"
check "disks flags unsupported device" grep -q "n/a" <<<"$out"
smart=$(python3 -c "
import json, sqlite3
c = sqlite3.connect('$DATA_DIR/mediactl/mediactl.db')
print(c.execute(\"SELECT value FROM settings WHERE key='_state:smart'\").fetchone()[0])
")
check "db: ata passed + attrs"  python3 -c "
import json, sys
rows = {d['device']: d for d in json.loads('''$smart''')}
a = rows['/dev/sda']
assert a['passed'] is True and a['reallocated_sectors'] == 0 and a['pending_sectors'] == 2, a
"
check "db: nvme percentage_used + media_errors" python3 -c "
import json
rows = {d['device']: d for d in json.loads('''$smart''')}
n = rows['/dev/nvme0n1']
assert n['percentage_used'] == 5 and n['media_errors'] == 0 and n['temperature_c'] == 40, n
"
check "db: unsupported device marked + error kept" python3 -c "
import json
rows = {d['device']: d for d in json.loads('''$smart''')}
v = rows['/dev/vbad']
assert v['supported'] is False and 'Unable to detect' in v['error'], v
"
check "partitions skipped (sda1 not probed)" bash -c "! grep -q sda1 <<<'$smart'"

echo "== firewall"
"$MS" firewall show > "$T/fw.nft" 2>/dev/null
check "rules render" grep -q "chain forward_guard" "$T/fw.nft"
check "custom torrent port used" grep -q 'tcp dport 51413 accept comment "torrent"' "$T/fw.nft"
# `nft -c` needs real netlink/kernel access just to initialize its cache, even for a trivially
# valid ruleset - it's not a pure syntax checker. So a sandbox without that access (seen in CI,
# with a message that doesn't always say the same thing) fails *any* ruleset the same way; check
# a known-good trivial one first to tell "this sandbox can't check at all" from "our rules are bad".
echo "table inet nyabox_probe {}" > "$T/trivial.nft"
if ! command -v nft >/dev/null; then
    echo "  skip nft check (nft not installed)"
elif ! nft -c -f "$T/trivial.nft" >/dev/null 2>&1; then
    echo "  skip nft check (no netlink access in this sandbox)"
elif nft -c -f "$T/fw.nft" >/dev/null 2>&1; then
    ok "nft accepts the rules"
else
    bad "nft accepts the rules"
fi
(source "$MS_LIB/common.sh"; conf_set FIREWALL no)
"$MS" firewall open 9000 any >/dev/null 2>&1
check "firewall open adds port" grep -qx 'EXTRA_TCP_ANY="9000"' "$ETC_DIR/nyabox.conf"
"$MS" firewall open 9000/udp lan >/dev/null 2>&1
check "firewall open udp lan" grep -qx 'EXTRA_UDP_LAN="9000"' "$ETC_DIR/nyabox.conf"
"$MS" firewall close 9000 >/dev/null 2>&1
check "firewall close removes port" grep -qx 'EXTRA_TCP_ANY=""' "$ETC_DIR/nyabox.conf"
(source "$MS_LIB/common.sh"; conf_set JELLYFIN_FROM sometimes)
check "invalid FROM value rejected" bash -c "! '$MS' firewall show >/dev/null 2>&1"
(source "$MS_LIB/common.sh"; conf_set JELLYFIN_FROM lan; conf_set DASHBOARD_PORT 99999)
check "invalid port rejected" bash -c "! '$MS' firewall show >/dev/null 2>&1"
(source "$MS_LIB/common.sh"; conf_set DASHBOARD_PORT 80)

echo "== credentials"
check "creds show before setup fails" bash -c "! '$MS' creds show >/dev/null 2>&1"
printf 'ADMIN_PASSWORD=changeme\nQBIT_USERNAME=admin\nQBIT_PASSWORD=changeme\nSESSION_SECRET=testsecret\n' > "$ETC_DIR/.env"
out=$("$MS" creds show 2>&1)
check "creds show displays password" grep -q "password: changeme" <<<"$out"
check "creds show warns about default" grep -qi "default password" <<<"$out"
(source "$MS_LIB/common.sh"; source "$MS_LIB/stack.sh"; env_set ADMIN_PASSWORD NewPass1234)
check "env_set replaces"   grep -qx 'ADMIN_PASSWORD=NewPass1234' "$ETC_DIR/.env"
(source "$MS_LIB/common.sh"; source "$MS_LIB/stack.sh"; env_set NEW_ENV_KEY somevalue)
check "env_set appends"    grep -qx 'NEW_ENV_KEY=somevalue' "$ETC_DIR/.env"
check ".env stays unquoted (it's a Docker env_file)" bash -c "! grep -q '\"' '$ETC_DIR/.env'"
out=$("$MS" creds show 2>&1)
check "still warns while qbit password is untouched" grep -qi "default password" <<<"$out"
(source "$MS_LIB/common.sh"; source "$MS_LIB/stack.sh"; env_set QBIT_PASSWORD NewQbitPw1)
out=$("$MS" creds show 2>&1)
# shellcheck disable=SC2016  # single-quoted on purpose: $1 is the nested bash -c's own arg
check "no warning once both are changed" bash -c '! grep -qi "default password" <<<"$1"' _ "$out"

echo "== vpn"
check "status before setup" "$MS" vpn status
printf 'PRIVATE_KEY="cHJpdmF0ZWtleQ=="\nADDRESS="10.66.0.2/32"\nPEER_PUBLIC_KEY="cHVibGlja2V5"\nENDPOINT="203.0.113.5:51820"\nALLOWED_IPS="10.66.0.0/24"\nPERSISTENT_KEEPALIVE="25"\n' > "$ETC_DIR/vpn.conf"
"$MS" vpn apply >/dev/null 2>&1
check "wg0.conf rendered"      grep -qx 'PrivateKey = cHJpdmF0ZWtleQ==' "$WG_DIR/wg0.conf"
check "wg0.conf has the peer"  grep -qx 'Endpoint = 203.0.113.5:51820' "$WG_DIR/wg0.conf"
check "wg0.conf is private"    bash -c "[[ \$(stat -c %a '$WG_DIR/wg0.conf') == 600 ]]"
check "tunnel subnet added to LAN_SUBNETS" grep -qx 'LAN_SUBNETS="auto 10.66.0.0/24"' "$ETC_DIR/nyabox.conf"
"$MS" vpn apply >/dev/null 2>&1
check "re-apply doesn't duplicate the subnet" grep -qx 'LAN_SUBNETS="auto 10.66.0.0/24"' "$ETC_DIR/nyabox.conf"
check "status after setup" bash -c "'$MS' vpn status 2>&1 | grep -q '203.0.113.5:51820'"

echo "== power (poweroff/reboot/update, requested from the dashboard)"
(source "$MS_LIB/common.sh"; ensure_conf)
check "power-request file created by ensure_conf" test -f "$ETC_DIR/power-request"
check "apply is a no-op when nothing is queued" "$MS" power apply
printf 'poweroff' > "$ETC_DIR/power-request"
check "apply runs the queued action" "$MS" power apply
check "power-request cleared after apply" bash -c "[[ ! -s '$ETC_DIR/power-request' ]]"
printf 'mystery' > "$ETC_DIR/power-request"
check "unknown queued action warns, doesn't fail" bash -c "'$MS' power apply 2>&1 | grep -qi unknown"
check "bad power subcommand rejected" bash -c "! '$MS' power bogus >/dev/null 2>&1"

# power_update shells out to `$0 self-update` - stand in a fake nyabox for that one call (via
# bash -c's own $0 trick) so this can check the db bookkeeping without a real git checkout.
FAKENYA=$T/fake-nyabox.sh
cat > "$FAKENYA" <<'EOF'
#!/usr/bin/env bash
[[ $1 == self-update ]] || exit 1
if [[ -n ${FAKE_UPDATE_FAIL:-} ]]; then echo "boom: no git remote set"; exit 1; fi
echo "already up to date"
EOF
chmod +x "$FAKENYA"
out=$(bash -c 'source "$MS_LIB/common.sh"; source "$MS_LIB/power.sh"; power_update' "$FAKENYA" 2>&1)
check "power_update prints the (fake) self-update output" grep -q "already up to date" <<<"$out"
state=$(python3 -c "
import sqlite3
print(sqlite3.connect('$DATA_DIR/mediactl/mediactl.db').execute(\"SELECT value FROM settings WHERE key='_state:update'\").fetchone()[0])
")
check "db: update success recorded" python3 -c "
import json
s = json.loads('''$state''')
assert s['running'] is False and s['ok'] is True, s
"
FAKE_UPDATE_FAIL=1 bash -c 'source "$MS_LIB/common.sh"; source "$MS_LIB/power.sh"; power_update' "$FAKENYA" >/dev/null 2>&1
state=$(python3 -c "
import sqlite3
print(sqlite3.connect('$DATA_DIR/mediactl/mediactl.db').execute(\"SELECT value FROM settings WHERE key='_state:update'\").fetchone()[0])
")
check "db: update failure recorded, message kept" python3 -c "
import json
s = json.loads('''$state''')
assert s['running'] is False and s['ok'] is False and 'no git remote' in s['message'], s
"

echo "== packages (missing ones installed on self-update)"
FAKEBIN=$T/fakebin-pacman; mkdir -p "$FAKEBIN"
cat > "$FAKEBIN/pacman" <<'EOF'
#!/usr/bin/env bash
# Starts with only "samba" missing; an -S install "installs" it for later -Qi checks, just like
# the real thing, so a second sync run can be checked as a no-op.
STATE=$PACMAN_LOG.installed
case $1 in
    -Qi) [[ $2 == samba && ! -f $STATE ]] && exit 1; exit 0 ;;
    -S) echo "install: ${*:2}" >> "$PACMAN_LOG"; touch "$STATE" ;;
esac
EOF
chmod +x "$FAKEBIN/pacman"
export PACMAN_LOG=$T/pacman.log
out=$(PATH="$FAKEBIN:$PATH" "$MS" packages check 2>&1)
check "check reports the one missing package" grep -qx 'warning: missing: samba - run: sudo nyabox packages sync' <<<"$out"
PATH="$FAKEBIN:$PATH" "$MS" packages sync >/dev/null 2>&1
check "sync installs exactly the missing package" grep -qx 'install: --needed --noconfirm samba' "$PACMAN_LOG"
rm -f "$PACMAN_LOG"
PATH="$FAKEBIN:$PATH" "$MS" packages sync >/dev/null 2>&1
check "sync is a no-op once nothing is missing" test ! -s "$PACMAN_LOG"

echo "== share (SMB file export, requested from the dashboard)"
check "share.conf created by ensure_conf" test -f "$ETC_DIR/share.conf"
check "share status works before anything is selected" "$MS" share status
check "disabled by default" grep -qx 'ENABLED="no"' "$ETC_DIR/share.conf"

# Regression: commands/share.sh only sourced share.sh, not stack.sh too - share_sync_password's
# own MS_TEST guard meant every other check here never actually called load_env, so this shipped
# and broke on a real (non-MS_TEST) run with "load_env: command not found".
FAKEBIN_SHARE=$T/fakebin-share; mkdir -p "$FAKEBIN_SHARE"
printf '#!/usr/bin/env bash\ncat >/dev/null\n' > "$FAKEBIN_SHARE/smbpasswd"
chmod +x "$FAKEBIN_SHARE/smbpasswd"
printf 'ADMIN_PASSWORD=testpw\n' > "$ETC_DIR/.env"
# Sources the real commands/share.sh (not the pieces by hand) so this actually fails if its own
# source lines stop wiring up something share_sync_password needs - then calls the function
# directly, skipping main()/need_root, since MS_TEST has to be genuinely unset for this to mean
# anything (share_sync_password's own guard would hide the bug).
out=$(MS_TEST='' LC_ALL=C PATH="$FAKEBIN_SHARE:$PATH" bash -c '
source "$MS_LIB/common.sh"; source "$MS_LIB/commands/share.sh"; share_sync_password
' 2>&1)
# shellcheck disable=SC2016  # single-quoted on purpose: $1 is the nested bash -c's own arg
check "commands/share.sh wires up what share_sync_password needs (load_env)" \
    bash -c '! grep -qi "command not found" <<<"$1"' _ "$out"

export SMB_CONF=$T/smb.conf VSFTPD_CONF=$T/vsftpd.conf FTP_USERLIST=$T/vsftpd.nyabox_userlist PAM_VSFTPD=$T/pam.d-vsftpd PAM_FTP=$T/pam.d-ftp
SRC1=$T/share-src1; SRC2=$T/share-src2; mkdir -p "$SRC1" "$SRC2"
cat > "$ETC_DIR/share.conf" <<EOF
ENABLED="yes"
FTP_ENABLED="yes"
PATHS=(
"$SRC1"
"$SRC2"
)
EOF
"$MS" share apply >/dev/null 2>&1
check "smb.conf points at the combined share root" grep -qx "    path = $DATA_DIR/share" "$SMB_CONF"
check "smb.conf forces the dedicated share user" grep -q 'force user = nyabox' "$SMB_CONF"
# Regression: `force group` needs a resolvable group *name* - a bare gid number made Samba
# reject every connection with NT_STATUS_NO_SUCH_GROUP right at tree-connect, after auth had
# already succeeded (which made it a particularly confusing one to track down).
# shellcheck disable=SC2016  # single-quoted on purpose: $1 is the nested bash -c's own arg
check "smb.conf's force group is a name, not a bare gid" \
    bash -c '! grep -E "^ {4}force group = [0-9]+\$" "$1"' _ "$SMB_CONF"
U1=$UNIT_DIR/$(systemd-escape --path --suffix=mount "$DATA_DIR/share/$(basename "$SRC1")")
U2=$UNIT_DIR/$(systemd-escape --path --suffix=mount "$DATA_DIR/share/$(basename "$SRC2")")
check "mount unit written for first folder" grep -qx "What=$SRC1" "$U1"
check "mount unit written for second folder" grep -qx "What=$SRC2" "$U2"
check "firewall opens smb to the LAN once enabled" bash -c "'$MS' firewall show 2>/dev/null | grep -q 'tcp dport 445 accept comment \"smb\"'"

check "vsftpd.conf points at the same combined share root" grep -qx "local_root=$DATA_DIR/share" "$VSFTPD_CONF"
check "vsftpd.conf restricts to the share user only" grep -qx 'userlist_deny=NO' "$VSFTPD_CONF"
check "vsftpd userlist contains only the share user" test "$(cat "$FTP_USERLIST")" = nyabox
# Regression: vsftpd's own default /etc/pam.d/vsftpd includes `pam_shells.so`, which refuses any
# account whose shell isn't in /etc/shells - $SHARE_USER's nologin shell isn't, so every FTP
# login would fail with "530 Login incorrect" regardless of password unless this line is dropped.
# shellcheck disable=SC2016  # single-quoted on purpose: $1 is the nested bash -c's own arg
check "vsftpd's PAM config does not reject the share user's nologin shell" \
    bash -c '! grep -qE "^[^#]*pam_shells" "$1"' _ "$PAM_VSFTPD"
check "vsftpd's PAM config still checks the password" grep -q pam_unix.so "$PAM_VSFTPD"
# Regression: vsftpd.conf's own `pam_service_name` directive turned out not to actually change
# which PAM service vsftpd authenticates against on a real box - its journal kept logging
# service=[ftp] regardless, which (with no /etc/pam.d/ftp ever written) fell through to
# /etc/pam.d/other's unconditional deny. The fix has to land at *that* path too, not just vsftpd.
check "the same fixed PAM config is also written under vsftpd's real default service name (ftp)" \
    test "$(cat "$PAM_FTP")" = "$(cat "$PAM_VSFTPD")"
# shellcheck disable=SC2016  # single-quoted on purpose: $1 is the nested bash -c's own arg
check "vsftpd.conf no longer claims a pam_service_name override that doesn't actually work" \
    bash -c '! grep -q pam_service_name "$1"' _ "$VSFTPD_CONF"
check "firewall opens ftp to the LAN once enabled" bash -c "'$MS' firewall show 2>/dev/null | grep -q 'tcp dport 21 accept comment \"ftp\"'"
check "firewall opens the ftp passive range to the LAN once enabled" \
    bash -c "'$MS' firewall show 2>/dev/null | grep -q 'tcp dport 30000-30100 accept comment \"ftp-passive\"'"

cat > "$ETC_DIR/share.conf" <<EOF
ENABLED="no"
FTP_ENABLED="no"
PATHS=(
"$SRC1"
)
EOF
"$MS" share apply >/dev/null 2>&1
check "unit for a folder no longer selected is removed" test ! -e "$U2"
check "unit for a folder still selected stays" test -e "$U1"
check "firewall closes smb once disabled" bash -c "! '$MS' firewall show 2>/dev/null | grep -q 'tcp dport 445 accept comment \"smb\"'"
check "firewall closes ftp once disabled" bash -c "! '$MS' firewall show 2>/dev/null | grep -q 'tcp dport 21 accept comment \"ftp\"'"

mkdir -p "$T/other-src/$(basename "$SRC1")"
cat > "$ETC_DIR/share.conf" <<EOF
ENABLED="no"
PATHS=(
"$SRC1"
"$T/other-src/$(basename "$SRC1")"
)
EOF
check "two folders with the same name warn, don't fail" bash -c "'$MS' share apply 2>&1 | grep -qi 'already used'"

echo "== build.sh"
for f in "$REPO"/system/bin/*; do
    b=$(basename "$f")
    check "build.sh keeps /usr/local/bin/$b executable on the ISO (mkarchiso resets unlisted perms)" \
        grep -q "/usr/local/bin/$b\"\]=\"0:0:755\"" "$REPO/build.sh"
done

echo "== deploy.sh"
R=$T/root; "$REPO/deploy.sh" "$R" --with-src >/dev/null
check "cli installed + executable" test -x "$R/usr/local/bin/nyabox"
check "docker daemon.json installed"            test -f "$R/etc/docker/daemon.json"
check "containerd image store stays off (its overlayfs snapshotter fails to extract some images)" \
    grep -q '"containerd-snapshotter": false' "$R/etc/docker/daemon.json"
check "commands installed" test -f "$R/usr/local/lib/nyabox/commands/storage.sh"
check "usb helper executable" test -x "$R/usr/local/lib/nyabox/usb-automount"
check "units installed" test -f "$R/etc/systemd/system/nyabox-firewall.service"
check "udev rules installed" test -f "$R/etc/udev/rules.d/70-nyabox-usb-automount.rules"
check "nya alias installed" test -x "$R/usr/local/bin/nya"
check "login screen generated" grep -q 'by Nyjako' "$R/etc/issue.d/50-nyabox.issue"
# shellcheck disable=SC1003  # literal doubled backslashes
check "login screen escapes backslashes" grep -qF '/\\_/\\' "$R/etc/issue.d/50-nyabox.issue"
check "ssh greeting installed" test -f "$R/etc/profile.d/nyabox-motd.sh"
check "dashboard installed" test -f "$R/opt/nyabox/mediactl/mediactl/web.py"
check "repo copy for self-update" test -x "$R/opt/nyabox/src/deploy.sh"
check "no site/ or out/ in repo copy" bash -c "[[ ! -e '$R/opt/nyabox/src/site' && ! -e '$R/opt/nyabox/src/out' ]]"
check "/etc/nyabox untouched by deploy" test ! -e "$R/etc/nyabox"

echo
echo "$pass passed, $fail failed"
[[ $fail -eq 0 ]]
