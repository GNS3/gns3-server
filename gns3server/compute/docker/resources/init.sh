#!/gns3/bin/busybox sh
#
# Copyright (C) 2016 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

#
# This script is injected into the container and launch before
# the start command of the container
#
OLD_PATH="$PATH"
PATH=/gns3/bin:/tmp/gns3/bin:/sbin:$PATH

# bootstrap busybox commands
if [ ! -d /tmp/gns3/bin ]; then
	busybox mkdir -p /tmp/gns3/bin
	for applet in `busybox --list`
	do
	  case "$applet" in
	    # su/chown dlopen NSS: a static glibc busybox build aborts on images
	    # whose glibc is older than its own. Never shadow the image's own
	    # binaries for them (the image is self-consistent); GNS3's own
	    # invocations use absolute /gns3/bin/busybox paths or probe-and-
	    # fallback (see the su exec at the bottom).
	    su|chown) continue ;;
	  esac
	  ln -s /gns3/bin/busybox "/tmp/gns3/bin/$applet"
	done
fi

# Persistent volumes are bound directly at their real in-container paths by
# the server (seeded host-side before the container is created), so there is
# no volume mount pass here anymore. What remains is ownership: the server's
# runtime pass leaves the volumes owned by the server user (for the file
# browser), and images that run their services as a non-root USER (e.g.
# osixia/openldap's slapadd) must not meet that state. Apply each volume's
# recorded native ownership (.gns3_perms, written at seed time from the
# image's original content) before handing over to the image entrypoint.
#
# chown goes through the image's own binary when it has one (see the su
# note at the bottom about the static-glibc busybox), busybox otherwise.
CHOWN_BIN="chown"
for c in /bin/chown /usr/bin/chown /usr/sbin/chown; do
    [ -x "$c" ] && CHOWN_BIN="$c" && break
done
echo "$GNS3_VOLUMES" | tr ":" "\n" | while read i
do
    [ -n "$i" ] && [ -d "$i" ] && [ -s "$i/.gns3_perms" ] || continue
    while IFS=: read PERMS OWNER GROUP FILE
    do
        [ -L "$FILE" ] || chmod "$PERMS" "$FILE"
        "$CHOWN_BIN" -h "${OWNER}:${GROUP}" "$FILE"
    done < "$i/.gns3_perms"
done

# A startup configuration for FRR is staged by the server and installed once, here: after the first
# start has seeded /etc/frr from the image, which would otherwise overwrite it.
if [ -f /etc/frr/.gns3-startup.conf ]; then
    cat /etc/frr/.gns3-startup.conf > /etc/frr/frr.conf && rm -f /etc/frr/.gns3-startup.conf
    chown frr:frr /etc/frr/frr.conf 2>/dev/null
    chmod 640 /etc/frr/frr.conf
fi


# /etc/hosts
[ -s /etc/hosts ] || cat > /etc/hosts << __EOF__
127.0.1.1	$HOSTNAME
127.0.0.1	localhost
::1	localhost ip6-localhost ip6-loopback
fe00::0	ip6-localnet
ff00::0	ip6-mcastprefix
ff02::1	ip6-allnodes
ff02::2	ip6-allrouters
__EOF__

# imitate docker's `ExtraHosts` behaviour
sed -i '/GNS3_EXTRA_HOSTS_START/,/GNS3_EXTRA_HOSTS_END/d' /etc/hosts
[ -n "$GNS3_EXTRA_HOSTS" ] && cat >> /etc/hosts << __EOF__
# GNS3_EXTRA_HOSTS_START
$GNS3_EXTRA_HOSTS
# GNS3_EXTRA_HOSTS_END
__EOF__

# configure loopback interface
ip link set dev lo up

# Wait for all eth available
while true 
do
    grep $GNS3_MAX_ETHERNET /proc/net/dev > /dev/null && break
    usleep 500000  # wait 0.5 seconds
done  

# activate eth interfaces
sed -n 's/^ *\(eth[0-9]*\):.*/\1/p' < /proc/net/dev | while read dev; do
	ip link set dev $dev up
done

# configure network interfaces
# NOTE: unless the image ships its own ifupdown in /sbin this is BusyBox ifup,
# which only brings up 'auto' stanzas and does NOT understand CIDR notation:
# 'address <ip>' and 'netmask <mask>' must be separate lines, otherwise the
# stanza fails with "don't have all variables for <iface>/inet" and the
# interface comes up unconfigured.
ifup -a -f

# continue normal docker startup
# Docker allows USER user:group and USER uid:gid; su only takes one
# account, so keep the user part (the declared group is ignored).
if [ -n "${GNS3_USER:-}" ]; then
    GNS3_USER=${GNS3_USER%%:*}
fi
case "$GNS3_USER" in
  [0-9]*)
    # numeric UID: resolve it to an account name with an exact match on
    # the UID field (a loose grep could pick a wrong account)
    mapped=$(awk -F: -v u="$GNS3_USER" '$3 == u { print $1; exit }' /etc/passwd)
    if [ -n "$mapped" ]; then
        export GNS3_USER="$mapped"
    else
        # no passwd entry: create one so su can drop to this UID/GID,
        # then su must use that new name (it looks accounts up by name)
        echo "gns3uid${GNS3_USER}:x:${GNS3_USER}:${GNS3_USER}::/tmp:/bin/sh" >> /etc/passwd
        export GNS3_USER="gns3uid${GNS3_USER}"
    fi
    ;;
  *)
    ;;
esac
eval HOME="$(echo ~${GNS3_USER-root})"

# An image may declare a user whose login shell refuses commands,
# e.g. osixia/openldap 2.x declares USER ldap with /sbin/nologin.
# su then exits 1 right away and the container never boots.
# Docker's USER never uses a login shell, so pick a real shell here.
SU_SHELL_ARG=""
if [ -n "${GNS3_USER:-}" ]; then
    user_shell=$(awk -F: -v u="$GNS3_USER" '$1 == u { print $7; exit }' /etc/passwd)
    case "$user_shell" in
        */nologin|*/false|*/true)
            SU_SHELL_ARG="-s /bin/sh"
            ;;
        "")
            # account not in /etc/passwd: let su report its own error
            ;;
        *)
            [ -x "$user_shell" ] || SU_SHELL_ARG="-s /bin/sh"
            ;;
    esac
fi

# The deployed busybox is whatever the server host provided, and a static
# glibc build crashes on images whose glibc is older than its own: its
# su/chown dlopen the container's NSS modules (dl-call-libc-early-init
# assertion, e.g. Ubuntu 16.04/18.04 bases). Probe once: if busybox su
# survives, keep it (identical behavior as before); if it dies, run the
# image's own su -- the image is self-consistent, its libc matches its
# binaries.
SU_BIN="su"
if ! /gns3/bin/busybox su ${GNS3_USER-root} -c true 2>/dev/null; then
    for c in /bin/su /usr/bin/su; do
        [ -x "$c" ] && SU_BIN="$c" && break
    done
fi
exec $SU_BIN ${GNS3_USER-root} ${SU_SHELL_ARG} -p -- /gns3/run-cmd.sh "$OLD_PATH" "$@"
