#!/bin/sh
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
LC_ALL=C
export LC_ALL
IFS=' 	
'
umask 022
HELPER_VERSION=49
SCAN_CLAMD=0
WNEXT=
QDIR=/var/lib/nexus-quarantine
JOBDIR=/var/lib/nexus-updates
SELF=/usr/local/lib/nodvard-deck/shield-root
SDMARK=/run/systemd/system
AUDITDIR=/var/lib/nodvard-shield-audit
LYNIS_REPORT=/var/log/lynis-report.dat
LYNIS_PIDS='/run/lynis.pid /var/run/lynis.pid'
LYNIS_LIMIT=10800
LOCKDIR=/run/nodvard-shield
TMPRUN=/run
ETCDIR=/etc
PROCDIR=/proc
RT_WAIT=120
RT_SETTLE=10
RT_CONF=$ETCDIR/clamav/nodvard-onaccess.conf
RT_WATCH=$ETCDIR/clamav/nodvard-onaccess.watch
RT_EXCLUDE=$ETCDIR/clamav/nodvard-onaccess.exclude
RT_STATE=$ETCDIR/clamav/nodvard-onaccess.state
RT_DROPIN=$ETCDIR/systemd/system/clamav-clamonacc.service.d/nodvard.conf
RT_LOG=/var/log/clamav/nodvard-onaccess.log
RT_BATCH=2000
RT_NL='
'
RT_CR=$(printf '\r')
die() {
printf '%s\n' "shield-root: $1" >&2
exit 64
} # ende
check_path() {
case $1 in
/*);;
*) die "ungueltiger Pfad";;
esac
case $1 in
*[!A-Za-z0-9_./*@+-]*|*..*) die "ungueltiger Pfad";;
esac
}
guard_ports() {
if sk=$(ss -H -tulnpe 2>/dev/null)||sk=$(ss -tulnpe 2>/dev/null);then
:
elif sk=$(ss -tulnp 2>/dev/null);then
printf '!proc-net:%s\n' "$(printf '\001\000' | od -An -tu2 | tr -d '[:space:]')"
for table in tcp tcp6 udp udp6;do
awk -v table="$table" 'FNR > 1&&$10 ~ /^[1-9][0-9]*$/&&
((table ~ /^tcp/&&$4 == "0A")||(table ~ /^udp/&&$4 == "07")) {
print "proc|" table "|" $2 "|" $4 "|" $10
}' "/proc/net/$table" 2>/dev/null
done
else
return 1
fi
printf '%s\n' "$sk"|grep -E '^(tcp|udp)[[:space:]]'||:
}
guard_containers() {
C=!empty
if command -v docker >/dev/null 2>&1;then
if ! ids=$(timeout -k 1 5 docker ps -q 2>/dev/null);then
C=!unavailable
elif [ -n "$ids" ];then
C=$(timeout -k 1 5 docker inspect --type container --format '{{.Id}}|{{.Name}}|{{.Config.Image}}|{{.HostConfig.NetworkMode}}|{{.State.Pid}}' $ids 2>/dev/null)||C=!unavailable
fi
fi
printf '%s\n' "$C"
}
guard_owner_fds() {
awk '
($1 == "tcp"||$1 == "udp")&&NF >= 7 {
rest = $0
for (i = 0; i < 6; i++) sub(/^[[:space:]]*[^[:space:]]+/, "", rest)
if (!sub(/^[[:space:]]+users:\(/, "", rest)) next
pairs = ""
while (match(rest, /^\("[^"\r]*",pid=[0-9]+,fd=[0-9]+\)/)) {
owner = substr(rest, 1, RLENGTH)
rest = substr(rest, RLENGTH + 1)
sub(/^[^"]*"[^"]*",pid=/, "", owner)
sub(/,fd=/, " ", owner)
sub(/\)$/, "", owner)
split(owner, fields, " ")
if (length(fields[1]) > 10||length(fields[2]) > 10) break
pairs = pairs owner "\n"
if (rest ~ /^\)([[:space:]]|$)/) {
printf "%s", pairs
break
}
if (!sub(/^,/, "", rest)) break
}
}'
} # ende
guard_cgroups() {
{
printf '%s\n' "$1"|guard_owner_fds
printf '%s\n' "$C"|cut -d'|' -f5|grep -E '^[1-9][0-9]*$'
}|sort -u|awk '{fds[$1]=fds[$1] " " $2} END {for (p in fds) print p fds[p]}'|sort -n|
while read -r p fds;do
(
if ! cd "/proc/$p" 2>/dev/null||! data=$(base64 -w 0 cgroup 2>/dev/null);then
[ -z "$fds" ]||printf '%s|!\n' "$p"
exit 0
fi
printf '%s|%s\n' "$p" "$data"
for fd in $fds;do
if ! link=$(readlink "fd/$fd" 2>/dev/null);then
if [ -x fd ]||[ ! -e cgroup ];then printf '%s|!\n' "$p";fi
continue
fi
case $link in socket:\[*\]) ino=${link#socket:\[};ino=${ino%\]};;*) printf '%s|!\n' "$p";continue;;esac
case $ino in ''|*[!0-9]*) continue;;esac
printf 'fd|%s|%s|%s\n' "$p" "$fd" "$ino"
done
)
done
}
guard_file() {
printf '%s %s %s b64:%s\n' "$(sha256sum 2>/dev/null < "$1" | cut -d' ' -f1)" \
"$(stat -c '%a %U %Y %s' "$1" 2>/dev/null)" "$2" "$(printf '%s' "$1" | base64 -w 0)"
}
guard_ssh_tail() {
awk -v max="$1" -v limit="$2" -v p="$pat" '
$0 ~ p {
n = length($0) + 1
if (n > max) { cut = 1; next }
while (used + n > max) {
if (++lo in rows) { used -= length(rows[lo]) + 1; delete rows[lo] }
cut = 1
}
rows[NR] = $0
used += n
}
END {
if (NR > limit) { cut = 1; if (lo < 1) lo = 1 }
for (i = lo + 1; i <= NR; i++) if (i in rows) print rows[i]
if (cut) print "!partial"
}'
} # ende
guard_ssh_files() {
ad=$(tail -n "$(($2 + 1))" /var/log/auth.log 2>/dev/null&&printf .)||ad=
sd=$(tail -n "$(($2 + 1))" /var/log/secure 2>/dev/null&&printf .)||sd=
if [ -z "$ad" ]&&[ -z "$sd" ];then return 0;fi
ar=$(printf '%s' "${ad%.}"|guard_ssh_tail "$1" "$2";printf .)
sl=$(($1 - ${#ar} + 1))
half=$(($1 / 2))
[ "$sl" -ge "$half" ]||sl=$half
rows=$(printf '%s' "${sd%.}"|guard_ssh_tail "$sl" "$2";printf .)
al=$(($1 - ${#rows} + 1))
if [ "$((${#ar} - 1))" -gt "$al" ];then
ar=$(printf '%s' "${ad%.}"|guard_ssh_tail "$al" "$2";printf .)
fi
if [ -n "$ad" ];then
printf '==> /var/log/auth.log <==\n%s' "${ar%.}"
fi
if [ -n "$sd" ];then
printf '==> /var/log/secure <==\n%s' "${rows%.}"
fi
}
guard() {
files=
bins=
ib=0
for a in "$@";do
if [ "$ib" -eq 0 ]&&[ "$a" = -- ];then
ib=1
continue
fi
check_path "$a"
if [ "$ib" -eq 0 ];then
files="$files $a"
else
case $a in
*'*'*) die "ungueltiger Pfad";;
esac
bins="$bins $a"
fi
done
[ "$ib" -eq 1 ]||die "guard erwartet Dateien, dann --, dann Programme"
set +eu
echo @@uid
id -u
pat='Failed password|Failed publickey|Invalid user|Accepted |Connection closed by authenticating user'
L=$({ journalctl --system --since '24 hours ago' --no-pager -q --all -o json \
SYSLOG_IDENTIFIER=sshd SYSLOG_IDENTIFIER=sshd-session SYSLOG_IDENTIFIER=sshd-auth \
+ _SYSTEMD_UNIT=ssh.service _SYSTEMD_UNIT=sshd.service 2>/dev/null||printf '\n!unavailable\n'; }|
awk -v p="$pat" '
$0=="!unavailable" {print;next}
{
r=""
while(match($0,/"(MESSAGE|SYSLOG_IDENTIFIER|_SYSTEMD_UNIT|__REALTIME_TIMESTAMP)"[ \t]*:[ \t]*"([^"\\]|\\.)*"/)) {
f=substr($0,RSTART,RLENGTH)
$0=substr($0,RSTART+RLENGTH)
sub(/[ \t]*:[ \t]*/,":",f)
r=r (r==""?"":",") f
}
if(r~("\"MESSAGE\":\"(" p ")")) print "{" r "}"
}'|tail -n 20001)
jr=0
case "$L" in *'!unavailable') L=;jr=1;; esac
logs=
[ -n "$L" ]||logs=$(guard_ssh_files 2097152 20000)
if [ -n "$logs" ];then
echo @@sshclock
shi=$(date +%s)&&slo=$((shi-86400)) \
&&start=$(date -d "@$slo" +%Y-%m-%dT%H:%M:%S%z) \
&&end=$(date -d "@$shi" +%Y-%m-%dT%H:%M:%S%z)&&{
printf '%s\n' "$start" "$end"
bf=${start#*T??:??:??}
after=${end#*T??:??:??}
sp=
if [ "$bf" = "$after" ];then
slo=$((slo-86400))
sp=$(date -d "@$slo" +%z)&&[ -n "$sp" ]||sp=!partial
bf=$sp
fi
if [ "$bf" != "$after" ];then
echo @@sshclockchange
while [ "$bf" != '!partial' ]&&[ "$((shi-slo))" -gt 1 ];do
mid=$(((slo + shi) / 2))
off=$(date -d "@$mid" +%z)&&[ -n "$off" ]||break
if [ "$off" = "$bf" ];then slo=$mid;else shi=$mid;fi
done
if [ "$((shi-slo))" -eq 1 ];then
echo "$shi"
[ -z "$sp" ]||echo "$sp"
else
echo '!partial'
fi
fi
echo @@ssh
printf '%s\n' "$logs"
}
else
echo @@ssh
if [ -z "$L" ]&&{ [ "$jr" -ne 0 ]||
! entry=$(journalctl --system --no-pager -q -n 1 -o short-unix 2>/dev/null)||
[ -z "$entry" ]; };then
echo '!unavailable'
else
printf '%s\n' "$L"|guard_ssh_tail 2097152 20000
if ! older=$(journalctl --system --until '24 hours ago' --no-pager -q -r -n 1 -o short-unix 2>/dev/null)||
[ -z "$older" ];then
echo '!journal-short'
fi
fi
fi
echo @@f2b
if command -v fail2ban-client >/dev/null 2>&1;then
o=$(fail2ban-client ping 2>&1)
rc=$?
if [ "$rc" -eq 0 ];then
echo running
for j in $(fail2ban-client status 2>/dev/null|sed -n 's/.*Jail list:[[:space:]]*//p'|tr ',' ' ');do
echo "@@jail $j"
fail2ban-client status "$j" 2>/dev/null
done
elif printf '%s' "$o"|grep -qiE 'permission denied|you must be root';then
echo noaccess
else
echo stopped
fi
else
echo none
fi
echo @@sshd
sshd=$(command -v sshd||printf %s /usr/sbin/sshd)
out=$("$sshd" -T 2>&1)
src=$?
if [ "$src" -eq 0 ];then
cfg=$(printf '%s\n' "$out"|grep -iE \
'^(port|permitrootlogin|passwordauthentication|permitemptypasswords|pubkeyauthentication|maxauthtries|x11forwarding|kbdinteractiveauthentication) ')
[ -z "$cfg" ]||printf '%s\n' "$cfg"
echo @@sshderror
[ -n "$cfg" ]||echo '!Die Ausgabe von sshd -T war leer.'
else
echo @@sshderror
printf '%s\n' "${out:-sshd -T ist fehlgeschlagen (Exit-Code $src).}"|sed 's/^/!/'
fi
echo @@range
cat /proc/sys/net/ipv4/ip_local_port_range 2>/dev/null
S=$(guard_ports)||S=!unavailable
C=$(guard_containers)
G=$(guard_cgroups "$S")
if printf '%s\n' "$G"|grep -q '^[0-9][0-9]*|!$';then
if S=$(guard_ports);then
[ "$C" = "!unavailable" ]||C=$(guard_containers)
G=$(guard_cgroups "$S")
if printf '%s\n' "$G"|grep -q '^[0-9][0-9]*|!$';then S=!unavailable;fi
else
S=!unavailable
fi
fi
echo @@ports
printf '%s\n' "$S"
echo @@containers
printf '%s\n' "$C"
echo @@cgroups64
echo '!socket-fds'
printf '%s\n' "$G"
echo @@files
for f in $files;do
[ -f "$f" ]&& guard_file "$f" -
done
echo @@bins
for f in $bins; do
[ -f "$f" ] || continue
v=-
if command -v dpkg >/dev/null 2>&1; then
r=$(readlink -f "$f")
a=$r
case $r in
/usr/bin/* | /usr/sbin/*) a=${r#/usr} ;;
/bin/* | /sbin/*) a=/usr$r ;;
esac
[ "$(readlink -f "$a")" = "$r" ] || a=$r
p=$(dpkg -S "$r" "$f" "$a" 2>/dev/null | sed 's/:.*//;q')
if [ -n "$p" ]; then
m=$(md5sum "$f")
v=pkg-mismatch
grep -qE "^${m%% *}  (${r#/}|${f#/}|${a#/})$" /var/lib/dpkg/info/$p.md5sums /var/lib/dpkg/info/$p:*.md5sums 2>/dev/null &&
v=pkg-ok
fi
fi
guard_file "$f" "$v"
done
echo @@end
} # ende
detect_templates() {
[ "$#" -eq 0 ]||die "detect-templates erwartet keine Argumente"
set +eu
echo @@samba
grep -iE '^[[:space:]]*(\[[^]]*\]|(path|directory)[[:space:]]*=)' /etc/samba/smb.conf 2>/dev/null|head -n 300
echo @@nfs
grep -vE '^[[:space:]]*(#|$)' /etc/exports 2>/dev/null|head -n 50
echo @@nextcloud
for f in /var/www/nextcloud/config/config.php /var/www/html/nextcloud/config/config.php /var/www/html/config/config.php;do
sed -n "s/^[[:space:]]*'datadirectory'[[:space:]]*=>[[:space:]]*'\([^']*\)'.*/\1/p" "$f" 2>/dev/null
done|head -n 10
for d in /var/lib/docker/volumes/*nextcloud*/_data /var/lib/docker/volumes/*nextcloud*/_data/data;do
for a in "$d"/appdata_*;do
[ -d "$a" ]&&echo "$d"
break
done
done 2>/dev/null|head -n 10
echo @@end
}
package_inventory() {
[ "$#" -eq 0 ]||die "package-inventory erwartet keine Argumente"
echo @@os
cat "$ETCDIR/os-release"
echo @@packages
if command -v dpkg-query >/dev/null 2>&1;then
dpkg-query -W -f='${db:Status-Abbrev}\t${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\t${Architecture}\n'
elif command -v rpm >/dev/null 2>&1;then
rpm -qa --qf 'ii \t%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{SOURCERPM}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\t%{RSAHEADER:pgpsig}\n'
else
echo @@unsupported
fi
echo @@end
}
refresh_packages() {
[ "$#" -eq 0 ]||die "refresh-packages erwartet keine Argumente"
set +eu
rr=0
ro=
if command -v apt-get >/dev/null 2>&1;then
ro=$(apt-get update -qq 2>&1)||rr=$?
ro=$(printf '%s\n' "$ro"|awk -v failed="$rr" '
BEGIN {
esc["\220"] = esc["\302\220"] = "\033P"
esc["\233"] = "\302\233"
esc["\234"] = esc["\302\234"] = "\033\\"
esc["\235"] = esc["\302\235"] = "\033]"
}
{
rest = $0; clean = ""
while (match(rest, /[\220\233-\235]|[\302-\337][\200-\277]|[\340-\357][\200-\277][\200-\277]|[\360-\364][\200-\277][\200-\277][\200-\277]/)) {
seq = substr(rest, RSTART, RLENGTH)
clean = clean substr(rest, 1, RSTART - 1) ((seq in esc) ? esc[seq] : seq)
rest = substr(rest, RSTART + RLENGTH)
}
$0 = clean rest
gsub(/\033\][^\007\033]*(\007|\033\\)|\033P[^\033\r]*\033\\|(\033\[|\302\233)[0-?]*[ -\/]*[@-~]|\033[ -\/]*[0-~]/, "")
}
/^(E|Err|W):/||(failed&&!/^(Hit|Get|Ign):/)
')||return 1
elif command -v dnf >/dev/null 2>&1;then
ro=$(dnf -q makecache 2>&1)||rr=$?
elif command -v apk >/dev/null 2>&1;then
ro=$(apk update -q 2>&1)||rr=$?
fi
ro=$(printf '%s\n' "$ro"|sed -E 's#(https?://)[^/[:space:]]*@#\1#g')||return 1
ro=$(printf '%s\n' "$ro"|tail -n 20)||return 1
ro=$(printf '%s\n' "$ro"|cut -c 1-500)||return 1
printf '%s\n' "$ro"
return "$rr"
} # ende
check_qname() {
case $1 in
""|.*|*[!A-Za-z0-9._-]*) die "ungueltiger Name in der Quarantaene";;
esac
} # ende
confirm_finding() {
if clamdscan --ping 1 >/dev/null 2>&1;then
R=0
clamdscan --fdpass --no-summary "$1" >/dev/null 2>&1||R=$?
[ "$R" -eq 1 ]&&return 0
fi
R=0
clamscan --no-summary --max-filesize=4000M --max-scansize=4000M "$1" >/dev/null 2>&1||R=$?
case $R in
1) return 0;;
0) return 1;;
*) return 2;;
esac
} # ende
mode4() {
case $1 in
[0-7]) echo "000$1";;
[0-7][0-7]) echo "00$1";;
[0-7][0-7][0-7]) echo "0$1";;
[0-7][0-7][0-7][0-7]) echo "$1";;
*) return 1;;
esac
} # ende
split_path() {
case $1 in
/*);;
*) die "ungueltiger Pfad";;
esac
pr=${1%/*}
name=${1##*/}
case $name in
""|.|..) die "ungueltiger Pfad";;
esac
[ -n "$pr" ]||pr=/
} # ende
qdir_safe() {
make=$1
shift
for d in "$QDIR" "$@";do
if [ "$make" = anlegen ]&&[ ! -e "$d" ]&&[ ! -L "$d" ];then
mkdir -m 700 "$d" 2>/dev/null||return 1
fi
[ -d "$d" ]&&[ ! -L "$d" ]||return 1
case "$(stat -c %u:%a "$d" 2>/dev/null)" in "$(id -u):700"|"$(id -u):2700");;*) return 1;;esac
done
} # ende
put_back() {
stuck=
if [ -e "$at" ]||[ -L "$at" ];then return 3;fi
T=$(mktemp -d ./.nodvard-wiederherstellen.XXXXXX 2>/dev/null)||return 5
cd -P "$T" 2>/dev/null&&[ "$(pwd -P)" = "$base/${T#./}" ]&&
case "$(stat -c %u:%a .)" in "$(id -u):700"|"$(id -u):2700") true;;*) false;;esac||
{ cd "$pr" 2>/dev/null&&rmdir "$T" 2>/dev/null||true;return 5;}
[ -z "$2" ]||chmod "$2" "$1"
mv -T -n "$1" "$at" 2>/dev/null||true
if [ -e "$1" ]||[ -L "$1" ];then
cd ..&&rmdir "$T" 2>/dev/null||true
return 4
fi
mv -T -n "$at" "$up" 2>/dev/null||true
if [ -e "$at" ]||[ -L "$at" ];then
mv -T -n "$at" "$1" 2>/dev/null||true
if [ -f "$1" ];then
cd ..&&rmdir "$T" 2>/dev/null||true
return 6
fi
stuck=$(pwd -P)
return 7
fi
cd ..&&rmdir "$T" 2>/dev/null||true
} # ende
keep_rejected() {
kept=$(mktemp -d "$QDIR/.abgewiesen.XXXXXX")||return 1
mv -T -n "$1" "$kept/$2"||{ rmdir "$kept";return 1;}
} # ende
quarantine() {
[ "$#" -eq 2 ]||die "quarantine erwartet Datei und Name"
check_qname "$2"
split_path "$1"
at="./$name"
up="../$name"
if [ "$pr" = / ];then base=;else base=$pr;fi
dest="$QDIR/$2"
check="$QDIR/.pruefen/$2"
og="$QDIR/.herkunft/$2"
umask 077
cd -P "$pr" 2>/dev/null||{ echo "@@msg=gone";exit 3;}
[ "$(pwd -P)" = "$pr" ]||{ echo "@@msg=path_link";exit 5;}
[ -L "$at" ]&&{ echo "@@msg=symlink";exit 5;}
[ -f "$at" ]||{ echo "@@msg=gone";exit 3;}
[ "$(stat -c %h "$at")" = 1 ]||{ echo "@@msg=hardlink";exit 5;}
qdir_safe anlegen "$QDIR/.herkunft" "$QDIR/.pruefen"||{ echo "@@msg=quarantine_dir_unsafe";exit 5;}
if [ -L "$check" ]||{ [ -e "$check" ]&&[ ! -d "$check" ];};then
echo "@@msg=quarantine_check_busy"
exit 5
fi
F=0
confirm_finding "$at"||F=$?
[ "$F" -eq 1 ]&&{ echo "@@msg=quarantine_not_found";exit 6;}
[ "$F" -eq 0 ]||{ echo "@@msg=quarantine_unchecked";exit 7;}
I=$(stat -c %d:%i "$at" 2>/dev/null)||{ echo "@@msg=gone";exit 3;}
lk=
exec 9<"$QDIR/.pruefen"
if flock -x 9 2>/dev/null;then lk=1;fi
if [ -e "$check" ]||[ -L "$check" ];then
if [ -z "$lk" ]||[ ! -d "$check" ]||[ -L "$check" ];then
echo "@@msg=quarantine_check_busy"
exit 5
fi
keep_rejected "$check" "$2"||{ echo "@@msg=quarantine_kept $check";exit 4;}
fi
trap 'trap "" TERM INT HUP; put_back "$check" "" >/dev/null 2>&1||true; exit 143' TERM INT HUP
E=$(LC_ALL=C mv -T -n "$at" "$check" 2>&1)||{
R=$?
trap - TERM INT HUP
A=$(stat -c %d:%i "$at" 2>/dev/null)||{ echo "@@msg=gone";exit 3;}
[ "$A" = "$I" ]||{ echo "@@msg=quarantine_check_busy";exit 5;}
case $E in
*"No space left on device"*|*"Disk quota exceeded"*) echo "@@msg=quarantine_no_space";;
*) echo "@@msg=quarantine_move_failed";;
esac
exit "$R"
}
if [ "$(stat -c %d:%i "$at" 2>/dev/null)" = "$I" ];then
trap - TERM INT HUP
echo "@@msg=quarantine_check_busy"
exit 5
fi
[ -e "$check" ]||[ -L "$check" ]||{ echo "@@msg=gone";exit 3;}
if [ -L "$check" ];then rm -f "$check";echo "@@msg=symlink_swapped";exit 5;fi
if [ ! -f "$check" ];then
keep_rejected "$check" "$2"||{ echo "@@msg=quarantine_kept $check";exit 4;}
trap - TERM INT HUP
echo "@@msg=quarantine_kept $kept/$2"
exit 4
fi
exec 9<&-
if [ "$(stat -c %h "$check")" != 1 ];then rm -f "$check";echo "@@msg=hardlink_swapped";exit 5;fi
M=$(mode4 "$(stat -c %a "$check")")
F=0
confirm_finding "$check"||F=$?
trap - TERM INT HUP
if [ "$F" -ne 0 ];then
R=0
put_back "$check" ""||R=$?
if [ "$R" -ne 0 ];then
[ "$R" -eq 7 ]||stuck=$check
echo "@@msg=quarantine_kept $stuck"
exit 4
fi
[ "$F" -eq 1 ]&&{ echo "@@msg=quarantine_not_found";exit 6;}
echo "@@msg=quarantine_unchecked"
exit 7
fi
printf '%s\n%s\n' "$M" "$1" >"$og"
chmod 000 "$check"
mv -T -f "$check" "$dest"||{ rm -f "$og";exit 1;}
echo "@@mode=$M"
} # ende
restore() {
[ "$#" -eq 1 ]||die "restore erwartet einen Namen"
check_qname "$1"
from="$QDIR/$1"
og="$QDIR/.herkunft/$1"
[ -f "$from" ]||{ echo "@@msg=not_in_quarantine";exit 3;}
[ -e "$QDIR/.herkunft" ]||[ -L "$QDIR/.herkunft" ]||{ echo "@@msg=restore_no_origin";exit 3;}
qdir_safe pruefen "$QDIR/.herkunft"||{ echo "@@msg=quarantine_dir_unsafe";exit 5;}
[ -f "$og" ]&&[ ! -L "$og" ]||{ echo "@@msg=restore_no_origin";exit 3;}
mode=$(mode4 "$(sed -n 1p "$og")")||{ echo "@@msg=restore_no_origin";exit 3;}
orig=$(sed 1d "$og";echo x)
orig=${orig%x}
orig=${orig%?}
split_path "$orig"
at="./$name"
up="../$name"
if [ "$pr" = / ];then base=;else base=$pr;fi
cd -P "$pr" 2>/dev/null||{ echo "@@msg=restore_folder_missing";exit 3;}
[ "$(pwd -P)" = "$pr" ]||{ echo "@@msg=restore_link";exit 5;}
R=0
put_back "$from" "$mode"||R=$?
case $R in
0);;
3) echo "@@msg=restore_occupied";exit 4;;
5) echo "@@msg=restore_stage_failed";exit 5;;
4) chmod 000 "$from";echo "@@msg=restore_not_moved";exit 4;;
6) chmod 000 "$from";echo "@@msg=restore_target_taken";exit 4;;
*) echo "@@msg=restore_stuck $stuck";exit 4;;
esac
rm -f "$og"
printf '@@restored_to=%s\n' "$orig"
echo ok
} # ende
quarantine_state() {
[ "$#" -eq 1 ]||die "quarantine-state erwartet einen Namen"
check_qname "$1"
set +e
if [ -f "$QDIR/$1" ]&&[ ! -L "$QDIR/$1" ];then
echo "@@state=quarantined"
M=
if [ -f "$QDIR/.herkunft/$1" ]&&[ ! -L "$QDIR/.herkunft/$1" ];then
M=$(sed -n 1p "$QDIR/.herkunft/$1" 2>/dev/null)
fi
if M=$(mode4 "$M");then echo "@@mode=$M";fi
elif [ -e "$QDIR/.pruefen/$1" ]||[ -L "$QDIR/.pruefen/$1" ];then
echo "@@state=checking"
else
echo "@@state=absent"
fi
}
original_path_state() {
[ "$#" -eq 1 ]||die "original-path-state erwartet einen Pfad"
split_path "$1"
case $1 in */../*|*/./*) die "ungueltiger Pfad";;esac
rc=0
message=$(LC_ALL=C stat -- "$1" 2>&1 >/dev/null)||rc=$?
[ "$rc" -ne 0 ]||return 0
[ "$rc" -eq 1 ]||return 1
case $message in
stat:*': No such file or directory') printf '%s\n' '@@path=absent';;
*) return 1;;
esac
}
delete() {
[ "$#" -eq 1 ]||die "delete erwartet einen Namen"
check_qname "$1"
rm -f "$QDIR/$1" "$QDIR/.herkunft/$1"&&echo ok
}
fail2ban_set() {
action=$1
shift
[ "$#" -eq 2 ]||die "ban/unban erwartet IP und Jail"
case $1 in
""|*[!0-9A-Fa-f:.]*) die "ungueltige IP-Adresse";;
esac
[ "${#1}" -le 45 ]||die "ungueltige IP-Adresse"
case $2 in
""|[!A-Za-z0-9]*|*[!A-Za-z0-9_.-]*) die "ungueltiger Jail-Name";;
esac
[ "${#2}" -le 64 ]||die "ungueltiger Jail-Name"
fail2ban-client set "$2" "$action" "$1"
}
fail2ban_jails() {
printf 'sshd\n'
for f in "$ETCDIR"/fail2ban/jail.conf "$ETCDIR"/fail2ban/jail.local "$ETCDIR"/fail2ban/jail.d/*.conf "$ETCDIR"/fail2ban/jail.d/*.local;do
[ -f "$f" ]||continue
sed -n 's/^[[:space:]]*\[\([A-Za-z0-9][A-Za-z0-9_.-]*\)\][[:space:]]*$/\1/p' "$f"
done|grep -viE '^(DEFAULT|INCLUDES|logtarget|loglevel|syslogsocket|allowipv6|dbfile|dbpurgeage|dbmaxmatches|thread)$'|sort -u
}
fail2ban_config_read() {
[ "$#" -eq 0 ]||die "fail2ban-config-read erwartet keine Argumente"
rt=1
for key in bantime findtime maxretry ignoreip;do
printf '@@%s\n' "$key"
if value=$(fail2ban-client get sshd "$key" 2>/dev/null);then
printf '%s\n' "$value"
else
rt=0
case $key in
bantime|findtime) echo 600;;
maxretry) echo 5;;
ignoreip) echo '127.0.0.1/8 ::1';;
esac
fi
done
echo @@available
fail2ban_jails
echo @@status
fail2ban-client status 2>/dev/null||rt=0
echo @@runtime
echo "$rt"
echo @@managed
if [ -f "$ETCDIR/fail2ban/jail.d/nodvard.local" ];then cat "$ETCDIR/fail2ban/jail.d/nodvard.local";fi
}
lockdir_safe() {
mkdir -m 700 "$LOCKDIR" 2>/dev/null||true
[ -d "$LOCKDIR" ]&&[ ! -L "$LOCKDIR" ]||return 1
case "$(stat -c %u:%a "$LOCKDIR" 2>/dev/null)" in "$(id -u):700"|"$(id -u):2700");;*) return 1;;esac
}
fail2ban_config_write() {
[ "$#" -eq 2 ]||die "fail2ban-config-write erwartet SSH-Adresse und Inhalt"
case $1 in ''|*[!0-9A-Fa-f:.]*) die "ungueltige SSH-Adresse";;esac
[ "${#1}" -le 45 ]&&[ "${#2}" -le 65536 ]||die "Konfiguration zu lang"
printf '%s\n' "$2"|awk -v peer="$1" '
function complete() {
if (jail == "") return 1
return seen["enabled"]&&(!on||(seen["bantime"]&&seen["findtime"]&&seen["maxretry"]&&seen["ignoreip"]))
}
/^$/ { next }
/^\[[A-Za-z0-9][A-Za-z0-9_.-]*\]$/ {
if (!complete()) exit 1
jail=substr($0, 2, length($0)-2)
if (length(jail)>64||used[jail]++) exit 1
delete seen; on=0; next
}
/^(enabled|bantime|findtime|maxretry|ignoreip|backend) = / {
if (jail == ""||seen[$1]++) exit 1
key=$1; value=substr($0, length(key)+4)
if (key == "enabled") {
if (value != "true"&&value != "false") exit 1
on=(value == "true"); if (jail == "sshd"&&on) ssh=1
} else if (key == "backend") {
if (jail != "sshd"||value != "systemd") exit 1
} else if (key == "ignoreip") {
if (value !~ /^[0-9A-Fa-f:./ ]+$/) exit 1
n=split(value, ips, " "); found=0
for (i=1; i<=n; i++) { if (length(ips[i])>49) exit 1; if (ips[i]==peer) found=1 }
if (!found) exit 1
} else {
if (value !~ /^[0-9]+$/||length(value)>8||value+0<1||value+0>(key=="maxretry" ? 1000 : 31536000)) exit 1
}
next
}
{ exit 1 }
END { if (!ssh||!complete()) exit 1 }
'||die "ungueltiger Inhalt"
known=$(fail2ban_jails)
for jail in $(printf '%s\n' "$2"|sed -n 's/^\[\(.*\)\]$/\1/p');do
printf '%s\n' "$known"|grep -Fxq "$jail"||die "unbekannter Jail"
done
dir=$ETCDIR/fail2ban/jail.d
[ ! -L "$dir" ]&&[ ! -L "$dir/nodvard.local" ]||die "Konfiguration ist ein Link"
[ -d "$dir" ]||mkdir -p "$dir"
lockdir_safe||die "unsicherer Sperrordner"
exec 9> "$LOCKDIR/fail2ban-config.lock"
flock -x 9
dest=$dir/nodvard.local
tmp=$(mktemp "$dir/.nodvard.XXXXXX")
bak=$(mktemp "$dir/.nodvard-backup.XXXXXX")
had=0
if [ -e "$dest" ];then cp -p "$dest" "$bak";had=1;fi
ok=0
trap 'if [ "$ok" -eq 0 ]; then if [ "$had" -eq 1 ]; then mv -f "$bak" "$dest"; else rm -f "$dest"; fi; fi; rm -f "$tmp" "$bak"' EXIT
trap 'exit 1' HUP INT TERM
printf '%s\n' "$2" > "$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$dest"
fail2ban-client -t
dump=$(fail2ban-client -d)
printf '%s\n' "$dump"|awk -v peer="$1" '
{ gsub(/[][\047,]/, " ") }
$1 == "add" { active[$2]=1 }
$1 == "set"&&$3 == "addignoreip" { for (i=4; i<=NF; i++) if ($i==peer) protected[$2]=1 }
END { if (!active["sshd"]) exit 1; for (j in active) if (!protected[j]) exit 1 }
'||{ echo @@msg=fail2ban_unprotected;exit 1;}
printf '%s\n' "$dump"|awk '
NR == FNR {
if ($0 ~ /^\[/) jail=substr($0, 2, length($0)-2)
if ($1 == "enabled") enabled[jail]=($3 == "true")
if ($1 ~ /^(bantime|findtime|maxretry)$/) wanted[jail, $1]=$3
if ($1 == "ignoreip") for (i=3; i<=NF; i++) wanted_ignore[jail, $i]=1
next
}
{ gsub(/[][\047,]/, " ") }
$1 == "add" { active[$2]=1 }
$1 == "set"&&$3 ~ /^(bantime|findtime|maxretry)$/ { effective[$2, $3]=$4 }
$1 == "set"&&$3 == "addignoreip" { for (i=4; i<=NF; i++) effective_ignore[$2, $i]=1 }
END {
for (ip in wanted_ignore) if (!(ip in effective_ignore)) exit 1
for (ip in effective_ignore) if (!(ip in wanted_ignore)) exit 1
for (j in enabled) if (enabled[j] != (j in active)) exit 1
for (j in active) {
if (!enabled[j]) exit 1
n=split("bantime findtime maxretry", keys, " ")
for (i=1; i<=n; i++) if (effective[j, keys[i]] != wanted[j, keys[i]]) exit 1
}
}
' "$dest" -||{ echo @@msg=fail2ban_conflict;exit 1;}
fail2ban-client reload
ok=1
echo ok
} # ende
pkg_install() {
if command -v rpm-ostree >/dev/null 2>&1||[ -f /run/ostree-booted ];then
echo '@@msg=rpm_ostree'
exit 2
fi
if command -v apt-get >/dev/null;then DEBIAN_FRONTEND=noninteractive apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q $1
elif command -v dnf >/dev/null;then dnf install -y $2
elif command -v apk >/dev/null;then apk update
apk add $3
else echo 'Kein bekannter Paketmanager';exit 2;fi
}
freshclam_once_cleanup() {
if systemctl cat clamav-freshclam-once.timer >/dev/null 2>&1&&
systemctl is-enabled --quiet clamav-freshclam >/dev/null 2>&1;then
if ! systemctl is-active --quiet clamav-freshclam >/dev/null 2>&1;then
systemctl stop clamav-freshclam-once.timer clamav-freshclam-once.service >/dev/null 2>&1||true
if ! systemctl enable --now clamav-freshclam >/dev/null 2>&1||
! systemctl is-active --quiet clamav-freshclam >/dev/null 2>&1;then
systemctl enable --now clamav-freshclam-once.timer >/dev/null 2>&1||true
return 1
fi
fi
systemctl disable --now clamav-freshclam-once.timer clamav-freshclam-once.service >/dev/null 2>&1||true
systemctl reset-failed clamav-freshclam clamav-freshclam-once.service >/dev/null 2>&1||true
! systemctl is-active --quiet clamav-freshclam-once.timer clamav-freshclam-once.service >/dev/null 2>&1
fi
} # ende
installed_version() {
PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"
ver=$("$1" --version 2>/dev/null)||return 1
ver=${ver#"${ver%%[![:space:]]*}"}
ver=${ver%"${ver##*[![:space:]]}"}
match=$(printf '%s\n' "$ver"|grep -m 1 -xE "$2")||return 1
[ "$ver" = "$match" ]||return 1
printf '%s\n' "$ver"
}
install_package() {
[ "$#" -eq 1 ]||die "install erwartet ein Paket"
case $1 in
clamav|lynis|fail2ban|unattended|signatures);;
*) die "unbekanntes Paket";;
esac
set +e
vt='[0-9]+\.[0-9]+\.[0-9]+'
case $1 in
clamav)
pkg_install 'clamav clamav-freshclam' 'clamav clamav-update' 'clamav clamav-libunrar'||return $?
if command -v apt-get >/dev/null;then freshclam_once_cleanup||return $?;fi
installed_version clamscan "ClamAV $vt([-+][0-9A-Za-z][0-9A-Za-z.+-]*)?(/[0-9]+/.+)?"||{
echo 'ClamAV wurde nicht aufrufbar installiert.';return 1
}
;;
lynis)
pkg_install lynis lynis lynis||return $?
installed_version lynis "$vt"||{
echo 'Lynis wurde nicht aufrufbar installiert.';return 1
}
;;
fail2ban)
pkg_install fail2ban fail2ban fail2ban
if [ ! -f "$ETCDIR/fail2ban/jail.d/nodvard.local" ];then
mkdir -p "$ETCDIR/fail2ban/jail.d"
printf '[sshd]\nenabled = true\nbackend = systemd\n' > "$ETCDIR/fail2ban/jail.d/nodvard.local"
fi
fail2ban-client -t||exit 1
systemctl enable --now fail2ban 2>/dev/null
fail2ban-client reload||exit $?
fail2ban-client ping
;;
unattended)
command -v apt-get >/dev/null||{ echo "@@msg=only_apt";exit 2;}
DEBIAN_FRONTEND=noninteractive apt-get update -q&&DEBIAN_FRONTEND=noninteractive apt-get install -y -q unattended-upgrades&&
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades&&
echo ok
;;
signatures)
if ! systemctl show --property=Version >/dev/null 2>&1;then
echo '@@msg=freshclam_no_init'
exit 2
fi
systemctl enable clamav-freshclam 2>/dev/null
freshclam_once_cleanup
systemctl stop clamav-freshclam 2>/dev/null
freshclam --quiet
R=$?
systemctl enable --now clamav-freshclam 2>/dev/null
if ! systemctl is-active --quiet clamav-freshclam >/dev/null 2>&1;then
systemctl enable --now clamav-freshclam-once.timer >/dev/null 2>&1||true
if [ "$R" -ne 0 ]||! systemctl is-active --quiet clamav-freshclam-once.timer clamav-freshclam.timer clamav-update.timer freshclam.timer >/dev/null 2>&1;then
echo '@@msg=freshclam_not_started'
[ "$R" -ne 0 ]||R=1
fi
fi
exit $R
;;
esac
}
reboot_host() {
[ "$#" -eq 0 ]||die "reboot erwartet keine Argumente"
set +e
if command -v shutdown >/dev/null 2>&1;then shutdown -r +1 'Neustart durch Nodvard Deck nach Updates' 2>&1
else (sleep 5;reboot) >/dev/null 2>&1 & echo 'Neustart in 5 Sekunden';fi
}
job_kind() {
case $1 in
upgrade)
JD=$JOBDIR
JP=upd
JU=lattice-upgrade-
JL='Nodvard Deck Update'
;;
audit)
JD=$AUDITDIR
JP=audit
JU=nodvard-shield-audit-
JL='Nodvard Shield Audit'
;;
esac
}
check_rid() {
job_kind "$1"
case $2 in
"$JP"_????????????????);;
*) die "ungueltige Lauf-ID";;
esac
case ${2#"$JP"_} in
*[!0-9a-f]*) die "ungueltige Lauf-ID";;
esac
}
one_rid() {
[ "$#" -eq 3 ]||die "$2 erwartet eine Lauf-ID"
check_rid "$1" "$3"
}
check_upgrade() {
[ "$#" -ge 4 ]||die "erwartet Lauf-ID, Paketmanager, Art und dist/plain"
check_rid upgrade "$1"
case $2:$3 in
apt:all|apt:security|apt:cleanup|dnf:all|dnf:security|dnf:cleanup|apk:all|apk:security|apk:cleanup);;
*) die "nicht unterstuetzt";;
esac
case $4:$2:$3 in
plain:*);;
dist:apt:all);;
*) die "dist nur bei apt und all";;
esac
if [ "$2:$3" = apt:security ];then
[ "$#" -ge 5 ]||die "keine Pakete"
else
[ "$#" -eq 4 ]||die "Pakete nur bei apt und security"
fi
shift 4
for p in "$@";do
case $p in
[A-Za-z0-9]*);;
*) die "ungueltiger Paketname";;
esac
case $p in
*[!A-Za-z0-9+._:~-]*|*-) die "ungueltiger Paketname";;
esac
done
}
apt_q() {
apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$@"
}
run_upgrade() {
m=$1
mode=$2
dist=$3
shift 3
case $m:$mode in
apt:all)
export DEBIAN_FRONTEND=noninteractive
if [ "$dist" = dist ];then
apt-get update -q&&if command -v pveversion >/dev/null 2>&1;then apt_q dist-upgrade;else apt_q upgrade --with-new-pkgs;fi
else
apt-get update -q&&apt_q upgrade --with-new-pkgs
fi
;;
apt:security)
export DEBIAN_FRONTEND=noninteractive
apt-get update -q&&apt_q install --only-upgrade "$@"
;;
apt:cleanup)
export DEBIAN_FRONTEND=noninteractive
apt-get -y -q autoremove --purge&&apt-get clean
;;
dnf:all) dnf -y upgrade;;
dnf:security) dnf -y upgrade --security;;
dnf:cleanup) dnf -y autoremove&&dnf clean packages;;
apk:all|apk:security) apk update -q&&apk upgrade;;
apk:cleanup) apk cache clean 2>/dev/null;true;;
esac
R=$?
echo '@@upgrade-done'
[ -f /var/run/reboot-required ]&&echo '@@reboot-required'
exit $R
}
run_job() {
job_kind "$1"
f=$JD/$2
shift 2
set +e
echo $$ >"$f.pid.tmp"&&mv -f "$f.pid.tmp" "$f.pid"
( "$@" ) </dev/null >"$f.log" 2>&1
echo $? >"$f.rc.tmp"
mv -f "$f.rc.tmp" "$f.rc"
}
start_job() {
job_kind "$1"
rid=$2
d=$JD
shift 2
set +e
echo @@launch
mkdir -p -m 700 "$d"||{ echo @@nopid;exit 1;}
find "$d" -maxdepth 1 -type f -name "${JP}_*" -mtime +30 -exec rm -f {} + 2>/dev/null
if [ -e "$d/$rid.pid" ];then echo @@exists;echo "@@pid=$(cat "$d/$rid.pid")";exit 0;fi
if [ -d "$SDMARK" ]&&command -v systemd-run >/dev/null 2>&1;then
if systemd-run --unit="$JU$rid" --collect --quiet --description="$JL $rid" \
/bin/sh "$SELF" "$@" </dev/null 2>&1;then
echo @@method=systemd
else
sleep 1
[ -s "$d/$rid.pid" ]||{
nohup setsid /bin/sh "$SELF" "$@" </dev/null >/dev/null 2>&1 &
echo @@method=setsid-fallback
}
fi
elif command -v setsid >/dev/null 2>&1;then
nohup setsid /bin/sh "$SELF" "$@" </dev/null >/dev/null 2>&1 &
echo @@method=setsid
else
nohup /bin/sh "$SELF" "$@" </dev/null >/dev/null 2>&1 &
echo @@method=nohup
fi
i=0
while [ ! -s "$d/$rid.pid" ]&&[ $i -lt 50 ];do
sleep 0.1 2>/dev/null||sleep 1
i=$((i+1))
done
if [ -s "$d/$rid.pid" ];then echo "@@pid=$(cat "$d/$rid.pid")";else echo @@nopid;fi
}
job_alive() {
job_kind "$1"
p=$(cat "$JD/$2.pid" 2>/dev/null)
[ -n "$p" ]&&[ -r "/proc/$p/cmdline" ]&&tr '\000' ' ' <"/proc/$p/cmdline"|grep -q "$2"
}
job_poll() {
kind=$1
shift
one_rid "$kind" "$kind-poll" "$@"
rid=$1
log=$JD/$rid.log
set +e
if job_alive "$kind" "$rid";then
echo @@running
echo @@tail
[ "$kind" = audit ]||tail -n 1 "$log" 2>/dev/null
elif [ -f "$JD/$rid.rc" ];then
echo "@@rc=$(cat "$JD/$rid.rc")"
if [ "$kind" = upgrade ];then
echo @@summary
grep -E 'upgraded, .* newly installed|aktualisiert, .* neu installiert|^E:' "$log" 2>/dev/null|tail -n 5
awk '/(have been kept back|zur.*ckgehalten).*:[ \t]*$/ { if (f) print ""; f = 1; printf "@@kept-back:"; next } f&&/^[ \t]+[^ \t]/ { $1 = $1; printf " %s", $0; next } f { f = 0; print "" } END { if (f) print "" }' \
"$log" 2>/dev/null|head -n 2
echo @@tail
tail -c 20000 "$log" 2>/dev/null
else
echo @@tail
tail -c 262144 "$log" 2>/dev/null
fi
elif [ -n "$p" ];then
echo @@lost
if [ "$kind" = upgrade ];then
echo @@summary
dpkg --audit 2>/dev/null|head -n 5
echo @@tail
tail -n 20 "$log" 2>/dev/null||:
else
echo @@tail
tail -n 20 "$log" 2>/dev/null
fi
else
echo @@unknown
echo @@tail
fi
}
lynis_audit() {
rid=$1
PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"
command -v lynis >/dev/null 2>&1||{ echo @@nolynis;exit 0;}
cd "$AUDITDIR"||exit 1
L=
command -v flock >/dev/null 2>&1&&L=1
(
if [ -n "$L" ];then flock -n 9;[ $? -ne 1 ]||{ echo @@busy;exit 0;};fi
for f in $LYNIS_PIDS;do
p=$(cat "$f" 2>/dev/null)
case "$p" in ''|*[!0-9]*) continue;;esac
if [ -r "/proc/$p/cmdline" ]&&tr '\000' ' ' <"/proc/$p/cmdline"|grep -q 'lynis audit';then
echo @@busy
exit 0
fi
done
: >"$AUDITDIR/$rid.start"||exit 1
N=
command -v nice >/dev/null 2>&1&&N="nice -n 19"
if command -v ionice >/dev/null 2>&1&&ionice -c3 true >/dev/null 2>&1;then N="$N ionice -c3";fi
T=
case "$(timeout --version 2>/dev/null)" in
*coreutils*) timeout -k 1 5 true >/dev/null 2>&1&&T="timeout -k 60 $LYNIS_LIMIT";;
esac
echo "@@prio=${N:-normal}"
S=$(date +%s 2>/dev/null)
$T $N lynis audit system --quick --quiet --no-colors </dev/null
R=$?
if [ -n "$T" ]&&[ "$R" -eq 124 ];then echo @@timeout;exit 0;fi
if [ "$R" -eq 137 ];then
E=$(date +%s 2>/dev/null)
if [ -n "$T" ]&&{ [ -z "$S" ]||[ -z "$E" ]||[ $((E-S)) -ge "$LYNIS_LIMIT" ];};then
echo @@timeout
else
echo @@killed
fi
exit 0
fi
echo "@@lynis-rc=$R"
if [ -f "$LYNIS_REPORT" ]&&[ ! -L "$LYNIS_REPORT" ]&&[ "$LYNIS_REPORT" -nt "$AUDITDIR/$rid.start" ];then
echo @@report
grep -E '^(warning\[\]|suggestion\[\]|hardening_index|finish)=' "$LYNIS_REPORT"
else
echo @@stale
fi
) 9>>"$AUDITDIR/lynis.lock"
}
audit_stop() {
one_rid audit audit-stop "$@"
rid=$1
set +e
if job_alive audit "$rid";then
systemctl stop --no-block "nodvard-shield-audit-$rid.service" >/dev/null 2>&1
pkill -TERM -s "$p" 2>/dev/null
kill -TERM "-$p" 2>/dev/null
kill -TERM "$p" 2>/dev/null
i=0
while [ $i -lt 10 ]&&kill -0 "$p" 2>/dev/null;do
sleep 1
i=$((i+1))
done
pkill -KILL -s "$p" 2>/dev/null
kill -KILL "-$p" 2>/dev/null
kill -KILL "$p" 2>/dev/null
sleep 1
if job_alive audit "$rid"||pgrep -s "$p" >/dev/null 2>&1;then echo @@stuck;else echo @@stopped;fi
else
echo @@notrunning
fi
}
check_mark() {
case $1 in
@@scan-rc-????????????????=);;
*) die "ungueltige Marke";;
esac
m=${1#@@scan-rc-}
case ${m%=} in
*[!0-9a-f]*) die "ungueltige Marke";;
esac
}
check_num() {
case $1 in
''|*[!0-9]*|0*) die "ungueltige Zahl";;
esac
[ "${#1}" -le 6 ]||die "ungueltige Zahl"
}
check_lists() {
first=$1
shift "$(($2 + 2))"
sn=0
n=0
for a do
if [ "$sn" -eq 0 ];then
if [ "$a" = -- ];then
sn=1
continue
fi
case $a in
"$first"?*);;
*) die "ungueltige Ausnahme";;
esac
else
case $a in
/*);;
*) die "ungueltiger Pfad";;
esac
n=$((n+1))
fi
done
[ "$n" -ge 1 ]||die "erwartet Ausnahmen, dann --, dann Pfade"
}
check_watch_lists() {
shift 5
case ${1:-} in
resume=*) check_mark "@@scan-rc-${1#resume=}=";shift;;
esac
check_lists / 0 "$@"
}
check_take() {
case $1 in
-|n);;
w*) check_num "${1#w}";;
*) die "ungueltige Sperre";;
esac
}
check_clamd() {
case $1 in
0|1);;
*) die "ungueltige Angabe zu clamd";;
esac
}
guarded() {
inner=$1
mark=$2
limit_s=$3
wait=$4
shift 4
hex=${mark#@@scan-rc-}
hex=${hex%=}
if [ "$limit_s" -gt 90 ];then
limit=$((limit_s-45))
else
limit=$((limit_s/2))
[ "$limit" -ge 1 ]||limit=1
fi
if [ "$wait" = n ];then
take=n
else
w=$wait
[ "$w" -le $((limit/2)) ]||w=$((limit/2))
[ "$w" -ge 1 ]||w=1
take=w$w
fi
set +eu
D=$LOCKDIR
N=scan.lock
F=
case "$(flock --version 2>/dev/null)" in
*util-linux*)
if lockdir_safe&&
(: >>"$D/$N") 2>/dev/null;then
F="$D/$N"
fi
;;
esac
[ -n "$F" ]||take=-
T=
case "$(timeout --version 2>/dev/null)" in
*coreutils*) timeout -k 1 5 true 2>/dev/null&&T="timeout -k 15 $limit";;
esac
$T /bin/sh "$SELF" "$inner" "$take" "$mark" "$@" 9>>"${F:-/dev/null}"
R=$?
if [ -n "$T" ]&&{ [ "$R" -eq 124 ]||[ "$R" -eq 137 ];};then echo "@@scan-timeout-$hex";fi
}
take_lock() {
hex=${2#@@scan-rc-}
hex=${hex%=}
case $1 in
n)
flock -n 9
LOCK_RC=$?
[ "$LOCK_RC" -ne 1 ]||{ echo "@@scan-busy-$hex";exit 0;}
;;
w*)
flock -w "${1#w}" 9
[ $? -ne 1 ]||{ echo "@@scan-busy-$hex";exit 0;}
;;
esac
}
resolve_roots() {
label=$1
shift
NL=$RT_NL CR=$RT_CR
while [ "$1" != -- ];do shift;done
shift
for P do
D=$(cd -P -- "$P" 2>/dev/null&&pwd -P||readlink -f -- "$P" 2>/dev/null)
case "$D" in *"$NL"*|*"$CR"*) D=;;esac
printf '%s\n' "$label$D"
done
}
scan_memory() {
A=$(awk '/^MemAvailable:/ {print $2; exit}' /proc/meminfo 2>/dev/null)
case $A in
''|*[!0-9]*) echo 'ERROR: Freier Arbeitsspeicher nicht feststellbar. clamscan wurde nicht gestartet.';return 2;;
esac
if [ "$A" -lt 1572864 ];then
echo 'ERROR: Zu wenig freier Arbeitsspeicher: clamscan braucht mindestens 1536 MiB. Bitte clamd starten oder Arbeitsspeicher freigeben.'
return 2
fi
} # ende
clamd_batch() {
[ "$#" -ge 1 ]||die "clamd-batch erwartet Pfade"
t=0
for p do
case $p in /*);;*) die "absoluter Pfad erwartet";;esac
case $p in *"$RT_NL"*|*"$RT_CR"*) t=$((t+1));;esac
done
{
r=0
clamdscan --fdpass --no-summary -i --config-file="$ETCDIR/clamav/clamd.conf" "$@"||r=$?
printf '%s %s\n' "$r" "$t" >&4
} 2>&1|tee -a /dev/fd/5 >&3
} # ende
clamd_scan() (
tag=$1
mb=$2
shift 2
cf="$ETCDIR/clamav/clamd.conf"
limit=$(awk -v l="$((mb*1048576))" '
$1~/^(MaxFileSize|MaxScanSize)$/ {
if(++s[$1]>1||$2!~/^[0-9]+[kKmMgG]?$/||$2+0==0)exit 1
u=tolower(substr($2,length($2)))
b=($2+0)*(u=="g"?1073741824:u=="m"?1048576:u=="k"?1024:1)
if(b<l)l=b
}
END{if(!s["MaxFileSize"]||!s["MaxScanSize"])exit 1;printf "%.0f\n",l}
' "$cf" 2>/dev/null)||exit 2
clamdscan --ping 1 --config-file="$cf" >/dev/null 2>&1||exit 2
X= Y= Z=
trap 'rm -f "$X" "$Y" "$Z"' 0
X=$(scan_tmp)&&Y=$(scan_tmp)&&Z=$(scan_tmp)||exit 2
trap 'exit 143' TERM
R=0
L=$Z K=$Z
scan_find daemon "$@" 3>&1 4>>"$Y" 5>>"$X" >"$Z" 2>>"$X"||R=2
T=0
while read -r r t;do
T=$((T+t))
case $r in
0);;
1) [ "$R" -ne 0 ]||R=1;;
*) R=2;;
esac
done <"$Y"
if [ "$R" -gt 1 ]||grep -qE '^(ERROR:|WARNING:|LibClamAV Error)| ERROR$' "$X";then exit 2;fi
if [ "$T" -eq 0 ]&&[ "$R" -eq 1 ]&&{ ! grep -q ' FOUND$' "$X"||grep -qvE ' FOUND$|^$' "$X";};then exit 2;fi
if [ -s "$Y" ];then
echo "@@scan-limits-unverified-${tag%=}"
else
echo 'Scanned files: 0'
fi
[ "$T" -eq 0 ]||echo "Unusual file names: $T"
S=$(wc -l <"$Z"|tr -d ' ')
[ "$S" -eq 0 ]||echo "@@scan-size-skipped-$tag$S"
exit "$R"
) # ende
scan_cleanup() {
rm -f "$L" "$X" "$Y" "$K" ${O:+"$O"} ${WNEXT:+"$WNEXT"}
} # ende
scan_tmp() {
mktemp -p "$TMPRUN" 2>/dev/null||mktemp
} # ende
scan_find() {
mode=$1
shift
n=$#
set -- "$@" -H
i=0
np=0
last=
sn=0
for a do
i=$((i+1))
[ "$i" -le "$n" ]||break
if [ "$a" = -- ];then sn=1
elif [ "$sn" -eq 1 ];then
set -- "$@" "$a"
np=$((np+1))
last=$a
fi
done
if [ "$mode" = watch ]||{ [ "$np" -eq 1 ]&&[ "$last" = / ];};then set -- "$@" -xdev;fi
set -- "$@" -regextype posix-extended
i=0
have=0
for a do
i=$((i+1))
[ "$i" -le "$n" ]&&[ "$a" != -- ]||break
[ "$have" -eq 0 ]&&set -- "$@" '('||set -- "$@" -o
if [ "$mode" = watch ];then set -- "$@" -path "$a" -o -path "$a/*"
else set -- "$@" -regex "$a.*";fi
have=1
done
[ "$have" -eq 0 ]||set -- "$@" ')' -prune -o
set -- "$@" -type f
if [ "$mode" = watch ];then
set -- "$@" '(' -mmin "-$M" -o -cmin "-$M" ')' -size "-${MB}M" -not -path "$QDIR/*" -not -path '/dev/shm/qb-*'
[ -z "$WBASE" ]||set -- "$@" -not -path "$WBASE.*"
else set -- "$@" -size "-$((mb*1024*1024+1))c";fi
set -- "$@" -not -path "$L" -not -path "$X" -not -path "$Y" -not -path "$K"
if [ "$mode" = daemon ];then
set -- "$@" '(' -size +"$limit"c -printf '1\n' -o -exec /bin/sh "$SELF" clamd-batch '{}' + ')'
shift "$n"
LC_ALL=C find "$@"
return
fi
set -- "$@" '(' '(' -path "*$NL*" -o -path "*$CR*" -o -path "$LONG" ')'
if [ "$mode" = watch ];then
set -- "$@" -exec /bin/sh "$SELF" odd-scan "$X" "$Y" '{}' + -o -printf '%C@ %D:%i %p\n'
else set -- "$@" -fprintf "$X" x -o -print;fi
set -- "$@" ')'
shift "$n"
LC_ALL=C find "$@" 2>/dev/null
} # ende
scan_files() {
mb=$1
shift
n=$#
set -- "$@" "--max-filesize=${mb}M" "--max-scansize=$((mb*4))M"
np=0
last=
sn=0
i=0
for a do
i=$((i+1))
[ "$i" -le "$n" ]||break
if [ "$sn" = 1 ];then
set -- "$@" "$a"
np=$((np+1))
last=$a
elif [ "$a" = -- ];then sn=1
else set -- "$@" "--exclude-dir=$a";fi
done
shift "$n"
if [ "$np" -eq 1 ]&&[ "$last" = / ];then set -- --cross-fs=no "$@";fi
scan_memory&&clamscan -r -i --stdout "$@" 2>&1
} # ende
scan_quick() {
n=$#
sn=0
roots=
for a do
if [ "$sn" -eq 0 ];then
[ "$a" != -- ]||sn=1
elif [ ! -e "$a" ];then
echo "@@scan-root-unavailable-$hex"
continue
else
roots=1
fi
set -- "$@" "$a"
done
shift "$n"
[ "$roots" ]||return 0
memory=memory
if clamdscan --ping 1 >/dev/null 2>&1;then
(watch_run - "$mark" 0 "$mb" quick "$@")
R=$?
[ "$R" -gt 1 ]||{ echo "$mark$R";return;}
memory=clamd-incomplete
fi
if scan_memory;then
[ "$memory" = memory ]||echo "@@scan-retry-$hex"
scan_files "$mb" "$@"
R=$?
if [ "$memory" = memory ];then echo "@@scan-standalone-$hex"
else echo "@@scan-fallback-$hex";fi
echo "$mark$R"
else echo "@@scan-$memory-$hex";fi
} # ende
scan_run() {
take=$1
mark=$2
mb=$3
shift 3
set +eu
take_lock "$take" "$mark"
resolve_roots "@@scan-roots-${mark#@@scan-rc-}" "$@"
[ "$SCAN_CLAMD" != 1 ]||{ scan_quick "$@";return;}
clamd_scan "$hex=" "$mb" "$@"
R=$?
if [ "$R" -le 1 ];then echo "$mark$R";return;fi
echo "@@scan-retry-$hex"
scan_files "$mb" "$@"
R=$?
echo "@@scan-fallback-$hex"
echo "$mark$R"
}
watch_clamd() {
set -- clamdscan --fdpass --no-summary -i --file-list="$L"
command -v stdbuf >/dev/null 2>&1&&set -- stdbuf -oL -eL "$@"
{
R=$(
exec 4>&1
{
"$@"
printf '%s\n' "$?" >&4
} 2>&1|tee "$O" >&3
)&&D=$(cat "$O")
} 3>&1||{ echo;return 2;}
[ -z "$D" ]||echo
case $R in
0) [ -z "$D" ];;
1|2)
[ -n "$D" ]||return 1
[ "$R" -ne 1 ]||printf '%s\n' "$D"|grep -q ' FOUND$'||return 1
printf '%s\n' "$D"|(
gone=0
while IFS= read -r line;do
case $line in
*' FOUND');;
"ERROR: Can't access file /"*)
file=${line#"ERROR: Can't access file "}
[ ! -e "$file" ]&&[ ! -L "$file" ]||exit 1
d=$file
until d=${d%/*};[ -e "$d/" ];do :;done
[ -x "$d/" ]||exit 1
gone=1
;;
*) exit 1;;
esac
done
[ "$R" -ne 2 ]||[ "$gone" -eq 1 ]
)
;;
*) return 1;;
esac
} # ende
watch_list() {
{ LC_ALL=C sort -s -S 8M -k1,1nr||echo; }|
LC_ALL=C L="$L" K="$K" WNEXT="$WNEXT" awk '
FILENAME == ARGV[1] {
if (FNR > 1) checked[$0]=1
next
}
!length { failed=1; next }
$0 == "!" { wf=1; next }
$0 in checked {
if (ENVIRON["WNEXT"] != "") print >> ENVIRON["WNEXT"]
next
}
++count <= 2000 {
if (ENVIRON["WNEXT"] != "") print >> ENVIRON["WNEXT"]
sub(/^[^ ]+ [^ ]+ /, ""); print > ENVIRON["L"]
}
END {
if (failed) exit 2
print (count > 2000 ? count - 2000 : 0), (wf + 0) > ENVIRON["K"]
}' "$WPREV" -
} # ende
watch_state() {
WPREV=/dev/null WNEXT=
[ -n "$WBASE" ]||return 0
scope=$(printf '%s\0' "$@"|sha256sum)||return 0
scope=${scope%% *}
[ -n "$scope" ]||return 0
if [ -n "$WACK" ]&&[ -r "$WBASE.pending" ]&&
[ "$(head -n 1 "$WBASE.pending")" = "$scope $WACK" ];then
mv -f "$WBASE.pending" "$WBASE.done"||return 0
fi
if [ -n "$WACK" ]&&[ "$(head -n 1 "$WBASE.done" 2>/dev/null)" = "$scope $WACK" ];then
WPREV=$WBASE.done
fi
WNEXT=$(mktemp "$WBASE.XXXXXXXXXX")||return 0
printf '%s %s\n' "$scope" "$hex" >"$WNEXT"||{ rm -f "$WNEXT"; WNEXT=; }
} # ende
watch_save() {
[ -n "$WNEXT" ]&&[ -s "$L" ]&&{ [ "$R" -le 1 ]||[ "$C" ];}||return 0
[ "$WPREV" != /dev/null ]||[ "${S:-0}" -gt 0 ]||return 0
if mv -f "$WNEXT" "$WBASE.pending";then
printf '@@scan-watch-batch-%s=%s\n' "$hex" "$(wc -l <"$L"|tr -d ' ')"
fi
} # ende
watch_run() {
take=$1
mark=$2
M=$3
MB=$4
cdm=$5
shift 5
set +eu
WBASE= WNEXT=
if [ "$cdm" != quick ];then
WACK=
case $1 in resume=*) WACK=${1#resume=};shift;; esac
LOCK_RC=1
take_lock "$take" "$mark"
if [ "$LOCK_RC" -eq 0 ]&&lockdir_safe&&[ "$LOCKDIR/scan.lock" -ef /dev/fd/9 ];then
WBASE=$LOCKDIR/scan.lock.watch
fi
resolve_roots "@@scan-roots-${mark#@@scan-rc-}" "$@"
fi
O=
trap 'scan_cleanup 2>/dev/null; exit 143' TERM
L=$(scan_tmp)
X=$(scan_tmp)
Y=$(scan_tmp)
K=$(scan_tmp)
LONG=$(printf '%01023d' 0|tr 0 '?')'*'
export ODD_SCAN_OUT=$X ODD_SCAN_RC=$Y
F=0
if [ "$cdm" = quick ];then
trap scan_cleanup 0
scan_find quick "$@" >"$L"||F=2
else
watch_state "$MB" "$@"
{ scan_find watch "$@"||echo '!'; }|watch_list||F=2
cat "$X"
[ "$F" -eq 0 ]||{ scan_cleanup; echo "@@scan-watch-list-failed-$hex"; echo "$mark$F"; return; }
fi
C= R=0
if [ -s "$L" ]&&
{ [ "$cdm" = quick ]||{ [ "$cdm" = 1 ]&&clamdscan --ping 1 >/dev/null 2>&1;};}&&
O=$(scan_tmp)&&watch_clamd;then C=1;fi
if [ "$cdm" = quick ];then
[ "$F" -eq 0 ]&&[ ! -s "$X" ]||return 2
if [ ! -s "$L" ];then echo 'Scanned files: 0';return 0;fi
[ "$C" ]&&{ [ "$R" -eq 0 ]||{ [ "$R" -eq 1 ]&&grep -q ' FOUND$' "$O";};}||return 2
echo "@@scan-limits-unverified-$hex"
return "$R"
fi
if [ ! -s "$L" ];then echo 'Scanned files: 0'
elif [ "$C" ];then G=$(grep -c "^ERROR: Can't access file /" "$O")
echo "Scanned files: $(($(wc -l <"$L")-G))"
[ "$G" -eq 0 ]||echo "@@scan-watch-gone-$hex=$G"
else
if [ -n "$O" ];then
echo "@@scan-retry-$hex"
cat "$X"
fi
scan_memory&&clamscan -i --stdout --file-list="$L" 2>&1
R=$?
if [ "$cdm" = 1 ];then echo "@@scan-fallback-$hex"
else echo "@@scan-watch-standalone-$hex";fi
fi
F=$R T=0 E=0
[ -z "$C" ]||F=0
while read -r r n;do
case $r:$n in
*[!0-9:]*|:|:*|*:)
scan_cleanup
die "ungueltige Ergebnisdatei"
;;
esac
T=$((T+n))
case "$r" in
0);;
1) [ "$R" -eq 127 ]||R=1;;
*) [ -s "$X" ]||E=$r; [ "$F" -gt 2 ]||F=$r; [ "$R" -eq 0 ]||[ "$R" -eq 2 ]&&R=$r;;
esac
done <"$Y"
[ "$T" -eq 0 ]||echo "Unusual file names: $T"
[ "$R" -ne 1 ]||[ "$F" -le 1 ]||echo "@@scan-watch-error-$hex=$F"
[ "$E" -eq 0 ]||echo "@@scan-odd-error-$hex=$E"
read -r S wf <"$K"
[ "${S:-0}" -eq 0 ]||echo "Skipped files: $S"
[ "$wf" -eq 0 ]||echo "@@scan-watch-list-failed-$hex"
watch_save
scan_cleanup
echo "$mark$R"
} # ende
odd_scan() {
[ "$#" -ge 3 ]||die "odd-scan erwartet zwei Dateien und Pfade"
[ "$1" = "${ODD_SCAN_OUT:-}" ]&&[ "$2" = "${ODD_SCAN_RC:-}" ]||die "ungueltige Datei"
for f in "$1" "$2";do
case $f in
"$TMPRUN"/tmp.??????????);;
*) die "ungueltige Datei";;
esac
[ -f "$f" ]&&[ ! -L "$f" ]&&[ -O "$f" ]||die "ungueltige Datei"
done
o=$1
r=$2
shift 2
for f do
case $f in
/*);;
*) die "ungueltiger Pfad";;
esac
done
set +eu
n=$#
{ scan_memory&&clamscan -i --stdout --no-summary "$@";} >>"$o" 2>&1
echo "$? $n" >>"$r"
}
check_rt_dir() {
case $1 in
/*);;
*) die "ungueltiger Ordner";;
esac
case $1 in
*"$RT_NL"*|*"$RT_CR"*) die "ungueltiger Ordner";;
esac
case /$1/ in
*/../*) die "ungueltiger Ordner";;
esac
[ "${#1}" -le 4096 ]||die "ungueltiger Ordner"
}
realtime_on() {
max=$1
shift
sn=0
n=0
for a in "$@";do
if [ "$sn" -eq 0 ]&&[ "$a" = -- ];then
sn=1
continue
fi
check_rt_dir "$a"
[ "$sn" -eq 0 ]||n=$((n+1))
done
[ "$sn" -eq 1 ]&&[ "$n" -ge 1 ]||die "erwartet Ausnahmen, dann --, dann Ordner"
if ! command -v clamd >/dev/null 2>&1||! command -v clamonacc >/dev/null 2>&1;then
echo @@msg=realtime_no_package
exit 3
fi
if [ ! -d "$SDMARK" ];then
echo @@msg=realtime_no_systemd
exit 3
fi
onacc=$(command -v clamonacc)
sock=$(awk '$1 == "LocalSocket" { print $2; exit }' "$ETCDIR/clamav/clamd.conf" 2>/dev/null)||true
[ -n "$sock" ]||sock=/run/clamav/clamd.ctl
mkdir -p "${RT_CONF%/*}" "${RT_DROPIN%/*}"
if [ ! -e "$RT_STATE" ];then
{
for prop in active enabled;do
saved=no
systemctl "is-$prop" --quiet clamav-daemon&&saved=yes
echo "clamd_$prop=$saved"
done
} > "$RT_STATE"
fi
printf '%s\n' "LocalSocket $sock" 'OnAccessExcludeUname clamav' "OnAccessMaxFileSize ${max}M" \
'OnAccessPrevention no' 'OnAccessExtraScanning yes' 'LogFileMaxSize 0' > "$RT_CONF"
: > "$RT_WATCH"
ne=0
sn=0
for a in "$@";do
if [ "$sn" -eq 0 ]&&[ "$a" = -- ];then
sn=1
continue
fi
if [ "$sn" -eq 1 ];then
printf '%s\n' "$a" >> "$RT_WATCH"
else
[ "$ne" -gt 0 ]||: > "$RT_EXCLUDE"
printf '%s\n' "$a" >> "$RT_EXCLUDE"
ne=$((ne+1))
fi
done
excl=
if [ "$ne" -gt 0 ];then
excl=" --exclude-list=$RT_EXCLUDE"
else
rm -f "$RT_EXCLUDE"
fi
printf '%s\n' '[Service]' 'ExecStart=' \
"ExecStart=$onacc -F --fdpass --config-file=$RT_CONF --watch-list=$RT_WATCH$excl --log=$RT_LOG" > "$RT_DROPIN"
systemctl daemon-reload
systemctl enable --now clamav-daemon
systemctl enable clamav-clamonacc
systemctl restart clamav-clamonacc||realtime_fail
w=0
while [ "$w" -lt "$RT_WAIT" ]&&! systemctl is-active --quiet clamav-clamonacc;do
sleep 2
w=$((w+2))
done
systemctl is-active --quiet clamav-clamonacc||realtime_fail
p=$(systemctl show -p MainPID --value clamav-clamonacc)||p=0
sleep "$RT_SETTLE"
[ "${p:-0}" != 0 ]&&[ "$(systemctl show -p MainPID --value clamav-clamonacc)" = "$p" ]||realtime_fail
echo @@realtime-on
}
realtime_fail() {
echo @@msg=realtime_not_started
journalctl -u clamav-clamonacc -n 20 --no-pager 2>&1||true
rt_undo
exit 4
}
rt_undo() {
set +e
systemctl disable --now clamav-clamonacc
rm -f "$RT_DROPIN" "$RT_CONF" "$RT_WATCH" "$RT_EXCLUDE"
rmdir "${RT_DROPIN%/*}" 2>/dev/null
systemctl daemon-reload
if grep -qxE '(clamd_active|ca)=no' "$RT_STATE" 2>/dev/null;then systemctl stop clamav-daemon;fi
if grep -qxE '(clamd_enabled|ce)=no' "$RT_STATE" 2>/dev/null;then systemctl disable clamav-daemon;fi
rm -f "$RT_STATE"
}
realtime_off() {
rt_undo
echo @@realtime-off
}
check_line() {
case $1 in
0);;
''|*[!0-9]*|0*) die "ungueltige Zeile";;
esac
[ "${#1}" -le 12 ]||die "ungueltige Zeile"
}
realtime_log() {
set +e
if systemctl is-active --quiet clamav-clamonacc;then echo @@active=yes;else echo @@active=no;fi
n=0
[ ! -r "$RT_LOG" ]||n=$(wc -l < "$RT_LOG")
n=$((n+0))
l=$1
[ "$l" -le "$n" ]||l=0
e=$((l+RT_BATCH))
[ "$e" -le "$n" ]||e=$n
echo "@@lines=$l-$e"
if [ "$e" -gt "$l" ];then sed -n "$((l+1)),${e}p" "$RT_LOG";fi
echo @@end
}
realtime_confirm() {
[ "$#" -ge 1 ]&&[ "$#" -le 50 ]||die "realtime-confirm erwartet 1 bis 50 Dateien"
for a in "$@";do
check_rt_dir "$a"
done
set +e
clamdscan --fdpass --no-summary "$@"
echo "@@rc=$?"
}
ssh_runtime() { mkdir -p -m 755 "$TMPRUN/sshd"; }
ssh_validate() { ssh_runtime && sshd -t; }
ssh_service_name() {
case $1 in
-* | *[!a-zA-Z0-9:_.@-]* | *@.service) return 1 ;;
?*.service) return 0 ;;
*) return 1 ;;
esac
}
ssh_service_status() {
service_state=$(systemctl show -p ActiveState --value "$1") || return 1
case $service_state in inactive|active|reloading|failed|activating) :;; *) return 1;; esac
}
ssh_unit_id() {
id=$(systemctl show -p Id --value "$1") && ssh_service_name "$id"
}
ssh_active_services() {
rc=0
for other in ssh.service sshd.service; do
if systemctl is-active --quiet "$other"; then
echo "$other"
else
case $? in 3 | 4) ;; *) rc=1 ;; esac
fi
done
return "$rc"
}
ssh_socket_target() {
service=
socket=active
systemctl is-active --quiet ssh.socket || {
case $? in 3 | 4) ;; *) return 1 ;; esac
socket=$(systemctl show -p ActiveState --value ssh.socket) || return 1
case $socket in
inactive) [ "$1" = configured ] || return 0 ;;
failed | activating) [ "$1" != apply ] || return 1 ;;
*) return 1 ;;
esac
if [ "$socket" != activating ]; then
load=$(systemctl show -p LoadState --value ssh.socket) || return 1
case $load in
not-found | masked) return 0 ;;
loaded) ;;
*) return 1 ;;
esac
fi
}
# Mit Accept=yes startet jede Verbindung einen eigenen sshd. Er liest die Konfiguration selbst, neu zu laden ist nichts.
if [ "$(systemctl show -p Accept --value ssh.socket)" = yes ]; then
[ "$1" != apply ]
return
fi
service=$(systemctl show -p Triggers --value ssh.socket) && ssh_service_name "$service" &&
ssh_unit_id "$service" && service=$id
}
ssh_standard_start() {
start=$(systemctl show -p ExecStart --value "$service") || return 1
case $start in
*'} {'* | *"$RT_NL"*) return 1 ;;
'{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D ; '*'}') return 0 ;;
'{ path=/usr/sbin/sshd ; argv[]=/usr/sbin/sshd -D $SSHD_OPTS ; '*'}') ;;
*) return 1 ;;
esac
for property in Environment PassEnvironment; do
env=$(systemctl show -p "$property" --value "$service") && [ -z "$env" ] || return 1
done
env=$(systemctl show -p EnvironmentFiles --value "$service") || return 1
case $env in
'') return 0 ;;
'/etc/default/ssh (ignore_errors=yes)') ;;
*) return 1 ;;
esac
[ -f "$ETCDIR/default/ssh" ] || { [ ! -e "$ETCDIR/default/ssh" ]; return; }
awk '!/^[[:space:]]*(#|$)/ && !/^SSHD_OPTS=(""|\047\047)?$/ { exit 1 }' "$ETCDIR/default/ssh"
}
ssh_running_args() {
pid=$(systemctl show -p MainPID --value "$1") || return 1
case $pid in '' | 0* | *[!0-9]*) return 1 ;; esac
args=$(tr '\000' ' ' < "$PROCDIR/$pid/cmdline")
}
ssh_session_listener() (
[ "$pid" != 0 ] && [ "$PROCDIR/$1/exe" -ef "$PROCDIR/$pid/exe" ] || return 1
parent=$(awk '/^PPid:/ { print $2 }' "$PROCDIR/$1/status") || return 1
case $parent in '' | 0* | *[!0-9]*) return 1 ;; esac
[ "$parent" != "$pid" ] || return 0
session=$1
if [ "$parent" != 1 ]; then
# Bei Privilegientrennung ist der root-eigene Sitzungsprozess der direkte Elternprozess.
[ "$PROCDIR/$parent/exe" -ef "$PROCDIR/$pid/exe" ] || return 1
session=$parent
fi
parent=$(awk '
/^PPid:/ { parent = $2 }
/^Uid:/ { root = ($2 == 0 && $3 == 0) }
END { if (root) print parent }
' "$PROCDIR/$session/status") || return 1
[ "$parent" != "$pid" ] || return 0
# Nach einem Neustart des Dienstes haengen aeltere Sitzungen an PID 1. Ein zweiter sshd nennt sich dort [listener].
[ "$parent" = 1 ] || return 1
case $(tr '\000' ' ' < "$PROCDIR/$session/cmdline") in *'[listener]'*) ;; 'sshd: '*) return 0 ;; esac
return 1
)
ssh_prepare_apply() {
[ -d "$SDMARK" ] || return 1
ssh_socket_target apply || return 1
socket_service=$service
if [ "$op" = apply ] && [ -n "$service" ]; then
[ ! -e "$ETCDIR/ssh/sshd_not_to_be_run" ] || return 1
[ "$(systemctl show -p KillMode --value "$service")" = process ] || {
# Die Marke heisst: abgelehnt, bevor etwas geaendert ist.
[ -e "$conf" ] || echo @@unsafe-kill-mode=yes
return 1
}
fi
seen=$service
others=$(ssh_active_services) || return 1
for other in $others; do
[ "$other" != "$seen" ] || continue
ssh_unit_id "$other" || return 1
[ "${seen:-$id}" = "$id" ] || return 1
seen=$id
done
service=$seen
[ -n "$service" ] && ssh_standard_start && ssh_service_status "$service" || return 1
case $service_state in failed | activating) return 1 ;; esac
if [ "$service_state" = inactive ]; then
[ -n "$socket_service" ] || return 1
pid=0
else
ssh_running_args "$service" || return 1
case $args in
'/usr/sbin/sshd -D ' | 'sshd: /usr/sbin/sshd -D [listener] '*) ;;
*) return 1 ;;
esac
fi
listeners=$(ss -H -ltnp) || return 1
listener_owners=$(printf '%s\n' "$listeners" | awk '
{
while (match($0, /\("(sshd|dropbear)",/)) {
name = substr($0, RSTART + 2, RLENGTH - 4)
$0 = substr($0, RSTART + RLENGTH)
if ($0 !~ /^pid=[0-9]+,/) exit 1
print name, substr($0, 5, index($0, ",") - 5)
}
}') || return 1
[ -n "$listener_owners" ] || return 0
while read -r owner owner_pid; do
[ "$owner" = sshd ] || return 1
[ "$owner_pid" = "$pid" ] || ssh_session_listener "$owner_pid" || return 1
done <<EOF
$listener_owners
EOF
}
ssh_unchanged_path() (
# Auch Verzeichnisse erfassen, damit entfernte Dateien und ausgetauschte Pfade auffallen.
[ "$(readlink -f -- "$1")" = "$1" ] || return 1
path=$1
while [ "$path" != / ]; do
path=${path%/*}
path=${path:-/}
set -- "$@" "$path"
done
times=$(stat -c %Z -- "$@") && [ -n "$times" ] || return 1
for changed in $times; do
[ "$changed" -lt "$started" ] || return 1
done
)
ssh_independent_config() (
[ "$2" -le 16 ] && [ "$1" != "$conf" ] && [ -f "$1" ] && ssh_unchanged_path "$1" || return 1
includes=$(awk '
/^[[:space:]]*(#|$)/ { next }
{
if (!match($0, /^[ \t]*[a-zA-Z][a-zA-Z0-9]*([ \t=]|$)/)) exit 1
key = substr($0, 1, RLENGTH)
gsub(/[ \t=]/, "", key)
if (tolower(key) != "include") next
sub(/^[ \t]*[a-zA-Z]+[ \t]*=?[ \t]*/, "")
sub(/[ \t]+#.*/, "")
if (!NF) exit 1
for (i = 1; i <= NF; i++) {
path = $i
if (path ~ /^"[^"]+"$/) path = substr(path, 2, length(path) - 2)
if (path !~ /^[a-zA-Z0-9_.\/*?+-]+$/) exit 1
print path
}
}' "$1") || return 1
while IFS= read -r pattern; do
[ -n "$pattern" ] || continue
case $pattern in /*) ;; *) pattern=$ETCDIR/ssh/$pattern ;; esac
parent=${pattern%/*}
if [ "$parent" = "$dir" ]; then
case ${conf##*/} in ${pattern##*/}) return 1 ;; esac
fi
case $parent in *'*'* | *'?'*) return 1 ;; esac
[ -d "${parent:-/}" ] || return 1
for file in $pattern; do
[ -e "$file" ] || [ -L "$file" ] || continue
ssh_independent_config "$file" "$(($2 + 1))" || return 1
done
ssh_unchanged_path "${parent:-/}" || return 1
done <<SHIELD_SSH_INCLUDES
$includes
SHIELD_SSH_INCLUDES
ssh_unchanged_path "$1"
)
ssh_independent_service() (
ssh_running_args "$1" || return 1
case $args in
'sshd: /usr/sbin/sshd -D -f'*' [listener] '*)
custom=${args#'sshd: /usr/sbin/sshd -D -f'}
custom=${custom%%' [listener] '*}
;;
'/usr/sbin/sshd -D -f'*' ')
custom=${args#'/usr/sbin/sshd -D -f'}
custom=${custom% }
;;
*) return 1 ;;
esac
custom=${custom# }
case $custom in
*[!a-zA-Z0-9_./-]*) return 1 ;;
/*) ;;
*) return 1 ;;
esac
[ "$PROCDIR/$pid/root" -ef "$PROCDIR/self/root" ] &&
[ "$PROCDIR/$pid/ns/mnt" -ef "$PROCDIR/self/ns/mnt" ] || return 1
checked_pid=$pid
checked_args=$args
# Der Prozessstart ist die Untergrenze der letzten Ladezeit.
start=$(TZ=UTC0 ps -p "$pid" -o lstart=) && [ -n "$start" ] &&
started=$(TZ=UTC0 date -d "$start" +%s) || return 1
ssh_independent_config "$custom" 0 &&
ssh_running_args "$1" && [ "$pid:$args" = "$checked_pid:$checked_args" ]
)
ssh_reload_service() {
ssh_service_status "$1" && ssh_reload_active "$1"
}
ssh_kill_mode() { systemctl show -p KillMode --value "$1"; }
# Nur mit KillMode=process ueberleben offene Sitzungen einen Neustart. Ist etwas anderes eingestellt,
# gilt process fuer die Dauer des Neustarts. Laesst sich das nicht setzen, bleibt SSH unangetastet.
ssh_keep_sessions() {
keep=$TMPRUN/systemd/system/$1.d/zzz-nodvard-killmode.conf
if [ -e "$keep" ]; then
# Rest eines abgebrochenen Laufs.
rm -f "$keep" && systemctl daemon-reload || return 1
fi
kill_mode=$(ssh_kill_mode "$1") && [ -n "$kill_mode" ] || return 1
if [ "$kill_mode" = process ]; then
keep=
return
fi
mkdir -p "${keep%/*}" && printf '[Service]\nKillMode=process\n' > "$keep" && systemctl daemon-reload &&
[ "$(ssh_kill_mode "$1")" = process ] && return
ssh_keep_done "$1"
return 1
}
ssh_keep_done() {
[ -n "$keep" ] || return 0
rm -f "$keep"
rmdir "${keep%/*}" 2>/dev/null || :
# Ist die Einstellung des Servers danach nicht nachweislich zurueck, weist Deck darauf hin.
systemctl daemon-reload && [ ! -e "$keep" ] && [ "$(ssh_kill_mode "$1")" = "$kill_mode" ] || echo @@kill-mode=process
}
# Kennt systemd einen laufenden sshd nicht mehr, haelt er den SSH-Socket neben systemd und nutzt die alten Werte.
# Erfolg nur, wenn systemd die Adressen von ssh.socket nachweislich allein haelt. Andere Listener zaehlen nicht.
ssh_socket_alone() {
listen=$(systemctl show -p Listen --value ssh.socket) && device=$(systemctl show -p BindToDevice --value ssh.socket) &&
listeners=$(ss -H -ltnp) || return 1
printf '%s\n' "$device" "$listen" @@ "$listeners" | awk '
NR == 1 { device = $0; next }
$0 == "@@" { second = 1; next }
!second {
if (sub(/ \(Stream\)$/, "")) {
# Eine Schnittstelle nennt systemd hinter dem Port oder einzeln, ss hinter der Adresse.
split($0 "%" device, part, "%")
local = part[1]
if (part[2] != "") sub(/:[0-9]+$/, "%" part[2] "&", local)
own[local] = 1
# ss schreibt einen Socket fuer IPv4 und IPv6 als *.
if (sub(/^\[::\]/, "*", local)) own[local] = 1
}
next
}
($4 in own) && index($0, "\"systemd\"") {
if (index($0, "\"sshd\"")) exit bad = 1
alone = 1
}
END { exit bad || !alone }'
}
ssh_restart() {
ssh_keep_sessions "$1" || return 1
restarted=yes
ssh_restart_kept "$1" || restarted=no
ssh_keep_done "$1"
[ "$restarted" = yes ]
}
ssh_restart_kept() {
# Mit Startsperre, falschem Startbefehl oder falschen Startoptionen bliebe SSH nach dem Stoppen aus.
# ssh_keep_sessions kann die Dienstdatei neu geladen haben, deshalb erst hier. Laeuft SSH nicht, den Neustart immer versuchen.
case $service_state in active | reloading)
start=$(systemctl show -p ExecStart --value "$1") || return 1
program=${start#*path=}
program=${program%% ;*}
[ ! -e "$ETCDIR/ssh/sshd_not_to_be_run" ] && { [ "$program" = /usr/sbin/sshd ] || [ -x "$program" ]; } &&
sshd -t $(printf '%s\n' "$start" |
sed -n 's|\$[^ ]*||g;s|.* argv\[]=/usr/sbin/sshd \([^;]*\);.*|\1|p') \
$(sed -n 's/^[ \t]*SSHD_OPTS[ \t]*=[ \t]*//p' "$ETCDIR/default/ssh" 2>/dev/null | tail -n 1 |
sed "s/^\([\"']\)\(.*\)\1[[:space:]]*$/\2/") || {
echo 'shield-root: sshd_not_to_be_run, SSHD_OPTS or ExecStart blocks SSH' >&2
return 1
}
;; esac
touch "$state/restart-$1" || return 1
if [ "$1" = "$socket_service" ] && [ "$socket" = failed ]; then
systemctl reset-failed "$1" ssh.socket || :
# Startet der Socket nicht, laeuft SSH ohne ihn.
systemctl $job start ssh.socket || socket_service=
else
systemctl reset-failed "$1" || :
fi
systemctl $job restart "$1" && sleep 1 && ssh_service_status "$1" &&
[ "$service_state" = active ] || {
# Nach einem gescheiterten Start raeumt systemd /run/sshd ab. Ein sshd ohne Dienst braucht es weiter.
ssh_runtime
return 1
}
[ "$1" != "$socket_service" ] || systemctl is-active --quiet ssh.socket || return 1
rm -f "$state/restart-$1"
}
ssh_reload_active() {
if [ "$service_state" = inactive ] && [ ! -f "$state/restart-$1" ]; then
[ "$1" = "$socket_service" ] || return 0
if [ "$socket" = active ]; then
ssh_socket_alone && systemctl is-active --quiet ssh.socket
return
fi
fi
# Laeuft SSH ohne den ausgefallenen Socket, genuegt reload.
if [ "$socket:$service_state" = failed:active ]; then
systemctl reset-failed ssh.socket || :
socket_service=
fi
reloads="${reloads:-} $1"
if [ "$1" = "$socket_service" ] || [ -f "$state/restart-$1" ] || [ "$service_state" = failed ] ||
[ "$service_state" = activating ]; then
ssh_restart "$1"
return
fi
systemctl $job reload "$1" && sleep 1 && ssh_service_status "$1" &&
[ "$service_state" = active ] && return 0
[ "$op" != apply ] && ssh_service_status "$1" &&
[ "$service_state" != active ] && ssh_restart "$1"
}
ssh_reload_removed() {
reloads=
[ -d "$SDMARK" ] || { service sshd reload 2>/dev/null || service ssh reload; return; }
saved=
if [ -f "$target" ]; then
saved=$(cat "$target") && ssh_service_name "$saved" || return 1
fi
mode=configured
[ -n "$saved" ] || mode=active
rc=0
ssh_socket_target "$mode" || { service=$saved; rc=1; }
socket_before=$socket
socket_service=$service
[ "$socket" != inactive ] || socket_service=
live=no
[ "$socket:$service" != active: ] || live=yes
others=$(ssh_active_services) || rc=1
[ -n "$saved$service$others" ] || others="ssh.service sshd.service"
for other in $saved $service $others; do
ssh_service_status "$other" || { rc=1; continue; }
# Gestartet wird nur, was zur Haertung gehoert: das gespeicherte Ziel, der Dienst des Sockets oder ein vermerkter Neustart.
case $service_state in
active | reloading) ;;
inactive) [ "$other" = "$socket_service" ] || [ -f "$state/restart-$other" ] || continue ;;
*) [ "$other" = "$saved" ] || [ "$other" = "$socket_service" ] || [ -f "$state/restart-$other" ] || continue ;;
esac
ssh_unit_id "$other" || { rc=1; continue; }
case "$reloads " in *" $id "*) continue ;; esac
[ "$service_state" != active ] || ! ssh_independent_service "$id" || { live=yes; continue; }
ssh_reload_active "$id" || rc=1
live=yes
done
[ "$op" = boot-revert ] || [ "$live" = yes ] || return 1
# SSH laeuft, der ausgefallene Socket aber nicht. Deck weist darauf hin. Nach einem Fehler versucht es Deck noch einmal.
[ "$rc:$socket_before" != 0:failed ] || systemctl is-active --quiet ssh.socket || echo @@socket=inactive
return "$rc"
}
ssh_confirm_target() {
[ ! -f "$state/unknown" ] || return 2
ssh_prepare_apply || return 2
if [ -f "$target" ]; then
expected=$(cat "$target") && [ "$expected" = "$service" ] || return 2
fi
ssh_effective
}
ssh_effective() {
output=$(sshd -T -ddd 2>&1) || return 2
printf '%s\n' "$output" | grep -q '^debug[123]:' || return 2
if printf '%s\n' "$output" | grep -qi "^debug3: checking syntax for 'Match[[:space:]]"; then return 1; fi
for setting in 'passwordauthentication no' 'kbdinteractiveauthentication no' 'maxauthtries 3' "permitrootlogin $root"; do
printf '%s\n' "$output" | grep -qxE "$setting" || return 1
done
}
ssh_root_keys() {
root_home=$(getent passwd root | cut -d: -f6)
case $root_home in /*) ;; *) return 1 ;; esac
for keys in "$root_home/.ssh/authorized_keys" "$root_home/.ssh/authorized_keys2"; do
[ -f "$keys" ] || continue
grep -Eq '^[^#]*(^|[[:space:]])(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)(-cert-v01@openssh\.com)?[[:space:]]+[A-Za-z0-9+/]' "$keys" && return 0
done
return 1
}
ssh_two_factor() {
grep -rqsEi '^[[:space:]]*AuthenticationMethods[[:space:]].*keyboard-interactive' "$ETCDIR/ssh/sshd_config" "$ETCDIR/ssh/sshd_config.d" && return 0
grep -qsE '^[^#]*pam_(google_authenticator|oath|duo|yubico|radius_auth)' "$ETCDIR/pam.d/sshd"
}
ssh_pending() {
[ -f "$state/pending" ] || [ -f "$mark" ]
}
ssh_remove() {
backup=
if [ -f "$conf" ] && ! ssh_pending; then
backup=$(mktemp "$state/ssh-conf.XXXXXX") || return 1
if ! cp -p "$conf" "$backup"; then
rm -f "$backup"
return 1
fi
fi
if ! rm -f "$conf"; then
[ -z "$backup" ] || rm -f "$backup"
return 1
fi
if ! ssh_validate; then
if [ -n "$backup" ]; then
if mv -f "$backup" "$conf"; then
printf '@@restored=hardening\n@@reload=skipped\n'
echo 'shield-root: original configuration failed validation; hardening kept' >&2
fi
return 1
fi
printf '@@restored=yes\n@@reload=skipped\n'
echo 'shield-root: original configuration restored' >&2
return 1
fi
if ssh_reload_removed; then
[ -z "$backup" ] || rm -f "$backup"
rm -f "$target" "$state/unknown" "$state"/restart-*
return
fi
if [ -n "$backup" ] && mv -f "$backup" "$conf"; then
for unit in $reloads; do
ssh_validate && ssh_reload_service "$unit" || touch "$state/unknown"
done
fi
echo 'shield-root: SSH reload not confirmed' >&2
return 1
}
ssh_pending_set() {
echo "$1" > "$state/pending" && echo "$1" > "$mark" || return 1
if [ -d "$SDMARK" ]; then
wants=$unit_dir/multi-user.target.wants
mkdir -p "$wants" || return 1
boot_before='ssh.socket ssh.service sshd.service shutdown.target'
case $apply_service in
'' | ssh.service | sshd.service) ;;
*) boot_before="$boot_before $apply_service" ;;
esac
# Start vor sockets.target.
printf '%s\n' '[Unit]' 'Description=Nodvard Shield: unbestaetigte SSH-Haertung zuruecknehmen' \
'DefaultDependencies=no' 'After=local-fs.target' "Before=$boot_before" 'Conflicts=shutdown.target' \
'' '[Service]' 'Type=oneshot' "ExecStart=$SELF ssh-hardening boot-revert root" \
'' '[Install]' 'WantedBy=multi-user.target' > "$unit_dir/nodvard-ssh-revert.service" || return 1
ln -sf ../nodvard-ssh-revert.service "$wants/nodvard-ssh-revert.service"
fi
}
ssh_pending_clear() {
rm -f "$state/pending" "$mark" "$unit_dir/nodvard-ssh-revert.service" "$unit_dir/multi-user.target.wants/nodvard-ssh-revert.service"
}
ssh_expire_start() {
if [ -d "$SDMARK" ] && command -v systemd-run >/dev/null 2>&1 &&
systemd-run --unit="nodvard-ssh-expire-$1" --collect --quiet /bin/sh "$SELF" ssh-hardening expire "$user" "$1" </dev/null >/dev/null 2>&1 9>&-; then
return 0
fi
runner=
if command -v setsid >/dev/null; then runner=setsid; fi
nohup $runner "$SELF" ssh-hardening expire "$user" "$1" </dev/null >/dev/null 2>&1 9>&- &
}
ssh_hardening() {
[ "$#" -ge 2 ] || die "ssh-hardening: operation user"
op=$1
user=$2
shift 2
case $user in '' | -* | *[!a-zA-Z0-9_.-]*) die "invalid user" ;; esac
[ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = root ] || [ "$SUDO_USER" = "$user" ] || die "wrong user"
case $op in
status) [ "$#" -eq 0 ] || [ "$#" -eq 2 ] || die "status: optional public key" ;;
add-key) [ "$#" -eq 2 ] || die "add-key: public key" ;;
apply | confirm | rollback | expire)
[ "$#" -eq 1 ] || die "missing token"
case $1 in *[!0-9a-f]* | '') die "invalid token" ;; esac
[ "${#1}" -eq 32 ] || die "invalid token"
;;
off | boot-revert) [ "$#" -eq 0 ] || die "$op: no arguments" ;;
*) die "invalid operation" ;;
esac
if [ "$op" = expire ]; then
sleep 60
for retry in 1 2 3 4 5; do
(ssh_locked "$@") && return 0
sleep 10
done
fi
ssh_locked "$@"
}
ssh_locked() {
job=
[ "$op" != boot-revert ] || job=--job-mode=ignore-dependencies
dir=$ETCDIR/ssh/sshd_config.d
conf=$dir/nodvard-haertung.conf
state=$TMPRUN/nodvard-shield-ssh
mark=$ETCDIR/ssh/nodvard-haertung.pending
target=$ETCDIR/ssh/nodvard-haertung.reload-target
unit_dir=$ETCDIR/systemd/system
[ ! -L "$ETCDIR/ssh" ] && [ ! -L "$dir" ] && [ ! -L "$conf" ] && [ ! -L "$state" ] &&
[ ! -L "$target" ] || die "unsafe path"
if [ "$op" = status ]; then
if [ -f "$state/lock" ]; then
exec 9< "$state/lock"
flock -s -w 10 9 || die "busy"
fi
else
mkdir -p "$state"
chmod 700 "$state"
exec 9> "$state/lock"
flock -w 10 9 || die "busy"
fi
if [ "$op" = boot-revert ]; then
if [ -f "$mark" ] && [ ! -f "$state/pending" ]; then
ssh_remove || return 1
ssh_pending_clear
fi
return 0
fi
root_config=no
if [ "$user" = root ]; then
root_config=prohibit-password
elif [ "$op" = apply ]; then
! ssh_root_keys || root_config=prohibit-password
elif [ -f "$conf" ] && grep -qx 'PermitRootLogin prohibit-password' "$conf"; then
root_config=prohibit-password
fi
root=no
[ "$root_config" = no ] || root='(without-password|prohibit-password)'
if [ "$op" = status ] || [ "$op" = add-key ]; then
if [ "$#" -eq 2 ]; then
case $1 in ssh-ed25519 | ssh-rsa | ecdsa-sha2-nistp256 | ecdsa-sha2-nistp384 | ecdsa-sha2-nistp521) ;; *) die "invalid key" ;; esac
case $2 in '' | *[!A-Za-z0-9+/=]*) die "invalid public key" ;; esac
[ "${#2}" -le 16384 ] || die "key too long"
echo "$1 $2" | ssh-keygen -l -f /dev/stdin >/dev/null || die "invalid public key"
home=$(getent passwd "$user" | cut -d: -f6)
case $home in /*) ;; *) die "missing home" ;; esac
runuser -u "$user" -- sh -s -- "$home" "$op" "$1" "$2" "$user" <<'SHIELD_AUTHORIZED_KEYS' || die "authorized_keys failed"
cd "$1" || exit 1
if [ "$2" = add-key ]; then
umask 077
[ ! -L .ssh ] || exit 1
[ "$5" = root ] || [ ! -L .ssh/authorized_keys ] || exit 1
mkdir -p .ssh && chmod 700 .ssh || exit 1
[ -e .ssh/authorized_keys ] || touch .ssh/authorized_keys || exit 1
[ -L .ssh/authorized_keys ] || chmod 600 .ssh/authorized_keys || exit 1
fi
if awk -v t="$3" -v k="$4" '!/^ *#/ {for(i=1;i<NF;i++) if($i == t && $(i+1) == k) found=1} END {exit !found}' .ssh/authorized_keys 2>/dev/null; then
echo "@@authorized=yes"
elif [ "$2" = add-key ]; then
printf "\n%s %s\n" "$3" "$4" >> .ssh/authorized_keys || exit 1
echo "@@authorized=yes"
else
echo "@@authorized=no"
fi
SHIELD_AUTHORIZED_KEYS
fi
if [ ! -f "$conf" ] || ssh_pending; then
echo @@hardened=no
elif ssh_confirm_target; then
echo @@hardened=yes
elif [ "$?" -eq 2 ]; then
echo @@hardened=unknown
else
echo @@hardened=no
fi
if [ -f "$conf" ] || ssh_pending; then echo '@@managed=yes'; fi
if [ ! -f "$conf" ] && ssh_pending; then
printf '@@reload=pending\n@@unconfirmed=yes\n'
elif [ -f "$mark" ] && [ ! -f "$state/pending" ]; then
echo '@@unconfirmed=yes'
fi
[ "$user" = root ] || ! ssh_root_keys || echo '@@root_keys=yes'
! ssh_two_factor || echo '@@two_factor=yes'
[ -d "$SDMARK" ] || echo '@@systemd=no'
return
fi
case $op in
apply)
[ ! -e "$conf" ] && ! ssh_pending || die "already configured"
[ -x "$SELF" ] && { command -v nohup >/dev/null || { [ -d "$SDMARK" ] && command -v systemd-run >/dev/null; }; } || die "rollback unavailable"
! ssh_two_factor || { echo 'shield-root: two-factor login' >&2; return 1; }
ssh_prepare_apply || { echo 'shield-root: cannot verify SSH service' >&2; return 1; }
ssh_validate || { echo 'shield-root: invalid current configuration' >&2; return 1; }
mkdir -p "$dir"
apply_service=$service
echo "$apply_service" > "$target"
if ! ssh_pending_set "$1"; then
ssh_pending_clear
rm -f "$target"
die "cannot schedule boot rollback"
fi
ssh_expire_start "$1"
printf 'PasswordAuthentication no\nPermitRootLogin %s\nKbdInteractiveAuthentication no\nMaxAuthTries 3\n' "$root_config" > "$conf"
if ! ssh_validate || ! ssh_effective; then
echo 'shield-root: validation failed' >&2
elif ! ssh_prepare_apply || [ "$service" != "$apply_service" ]; then
echo 'shield-root: cannot verify SSH service' >&2
elif ! ssh_reload_service "$service"; then
echo 'shield-root: reload failed' >&2
else
echo '@@pending=yes'
return 0
fi
ssh_remove && ssh_pending_clear
return 1
;;
confirm)
[ -f "$state/pending" ] && [ "$(cat "$state/pending")" = "$1" ] || die "confirmation expired"
[ -f "$conf" ] && ssh_confirm_target || die "configuration changed"
ssh_pending_clear
echo '@@hardened=yes'
;;
rollback | expire)
if [ -f "$state/pending" ] && [ "$(cat "$state/pending")" = "$1" ]; then
ssh_remove || return 1
ssh_pending_clear
elif [ "$op" = expire ]; then
return
elif [ -e "$conf" ] || ssh_pending; then
die "rollback not confirmed"
fi
echo '@@rollback=yes'
;;
off)
ssh_remove || return 1
ssh_pending_clear
echo '@@hardened=no'
;;
esac
}
[ "$#" -ge 1 ]||die "Unterbefehl fehlt"
cmd=$1
shift
case $cmd in
ssh-hardening) ssh_hardening "$@";;
version)
[ "$#" -eq 0 ]||die "version erwartet keine Argumente"
printf '%s\n' "$HELPER_VERSION"
;;
guard) guard "$@";;
detect-templates) detect_templates "$@";;
refresh-packages) refresh_packages "$@";;
package-inventory) package_inventory "$@";;
quarantine) quarantine "$@";;
restore) restore "$@";;
delete) delete "$@";;
quarantine-state) quarantine_state "$@";;
original-path-state) original_path_state "$@";;
ban) fail2ban_set banip "$@";;
unban) fail2ban_set unbanip "$@";;
fail2ban-config-read) fail2ban_config_read "$@";;
fail2ban-config-write) fail2ban_config_write "$@";;
install) install_package "$@";;
reboot) reboot_host "$@";;
upgrade-start)
check_upgrade "$@"
start_job upgrade "$1" upgrade-run "$@"
;;
upgrade-run)
check_upgrade "$@"
rid=$1
shift
run_job upgrade "$rid" run_upgrade "$@"
;;
upgrade-poll|audit-poll) job_poll "${cmd%-poll}" "$@";;
audit-start)
one_rid audit audit-start "$@"
start_job audit "$1" audit-run "$1"
;;
audit-run)
one_rid audit audit-run "$@"
run_job audit "$1" lynis_audit "$1"
;;
audit-stop) audit_stop "$@";;
scan|scan-clamd|watch)
[ "$#" -ge 6 ]||die "scan/watch"
check_mark "$1"
check_num "$2"
check_num "$3"
check_num "$4"
if [ "$cmd" = watch ];then
check_clamd "$5"
check_watch_lists "$@"
mark=$1
limit_s=$2
shift 2
guarded watch-run "$mark" "$limit_s" n "$@"
else
check_lists ^ 4 "$@"
guarded "${cmd}-run" "$@"
fi
;;
scan-run|scan-clamd-run|watch-run)
[ "$#" -ge 5 ]||die "scan/watch-run"
check_take "$1"
check_mark "$2"
check_num "$3"
if [ "$cmd" = watch-run ];then
[ "$#" -ge 7 ]||die "watch-run: Minuten, 0/1"
check_num "$4"
check_clamd "$5"
check_watch_lists "$@"
watch_run "$@"
else
check_lists ^ 3 "$@"
[ "$cmd" != scan-clamd-run ]||SCAN_CLAMD=1
scan_run "$@"
fi
;;
clamd-batch) clamd_batch "$@";;
odd-scan) odd_scan "$@";;
realtime-on)
[ "$#" -ge 3 ]||die "realtime-on erwartet Groesse, Ausnahmen, -- und Ordner"
check_num "$1"
[ "$1" -le 1000 ]||die "ungueltige Zahl"
realtime_on "$@"
;;
realtime-off)
[ "$#" -eq 0 ]||die "realtime-off erwartet keine Argumente"
realtime_off
;;
realtime-log)
[ "$#" -eq 1 ]||die "realtime-log erwartet eine Zeile"
check_line "$1"
realtime_log "$1"
;;
realtime-confirm) realtime_confirm "$@";;
*) die "unbekannter Unterbefehl";;
esac
