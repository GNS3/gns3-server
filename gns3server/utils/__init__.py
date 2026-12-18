#!/usr/bin/env python
#
# Copyright (C) 2015 GNS3 Technologies Inc.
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


import errno
import hashlib
import posixpath
import re
import socket
import textwrap
import uuid


def force_unix_path(path):
    """
    :param path: Path to convert
    """

    path = path.replace("\\", "/")
    return posixpath.normpath(path)


def macaddress_to_int(mac_address):
    """
    Convert a macaddress with the format 00:0c:29:11:b0:0a to a int

    :param mac_address: The mac address

    :returns: Integer
    """
    return int(mac_address.replace(":", ""), 16)


def int_to_macaddress(integer):
    """
    Convert an integer to a mac address
    """
    return ":".join(textwrap.wrap(f"{integer:012x}", width=2))


def switch_port_mac(node_id, port_number):
    """
    The burned-in address of a port of the built-in Ethernet switch. The kernel gives the interfaces
    behind the ports random addresses that change on every start, so the switch has its own: stable,
    locally administered and consecutive, like the addresses of a real switch.

    :param node_id: ID of the switch
    :param port_number: number of the port
    :returns: the address as aa:bb:cc:dd:ee:ff
    """

    base = int.from_bytes(uuid.UUID(str(node_id)).bytes[:6], "big")
    base = (base & 0xFFFFFFFFFF00) | 0x020000000000  # the last byte is for the ports, locally administered
    base &= ~0x010000000000  # unicast
    return int_to_macaddress((base + port_number + 1) & 0xFFFFFFFFFFFF)


def parse_version(version):
    """
    Return a comparable tuple from a version string. We try to force tuple to semver with version like 1.2.0

    Replace pkg_resources.parse_version which now display a warning when use for comparing version with tuple

    :returns: Version string as comparable tuple
    """

    release_type_found = False
    version_infos = re.split(r"(\.|[a-z]+)", version)
    version = []
    for info in version_infos:
        if info == "." or len(info) == 0:
            continue
        try:
            info = int(info)
            # We pad with zero to compare only on string
            # This avoid issue when comparing version with different length
            version.append(f"{info:06d}")
        except ValueError:
            # Force to a version with three number
            if len(version) == 1:
                version.append("00000")
            if len(version) == 2:
                version.append("000000")
            # We want rc to be at lower level than dev version
            if info == "rc":
                info = "c"
            version.append(info)
            release_type_found = True
    if release_type_found is False:
        # Force to a version with three number
        if len(version) == 1:
            version.append("00000")
        if len(version) == 2:
            version.append("000000")
        version.append("final")
    return tuple(version)


def is_ipv6_enabled() -> bool:

    if not socket.has_ipv6:
        return False  # the socket library has no support for IPv6
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
    except OSError as e:
        if e.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            # EADDRNOTAVAIL is the errno if IPv6 modules/drivers are loaded but disabled.
            # EAFNOSUPPORT is the errno if IPv6 modules/drivers are not loaded at all.
            return False
        if e.errno == errno.EADDRINUSE:
            pass
        else:
            raise

    # Applications like SPICE resolve the listen address with AI_ADDRCONFIG,
    # which fails (EAI_ADDRFAMILY) for "::" when the IPv6 stack is loaded but no
    # non-loopback IPv6 address is configured on the host.
    try:
        socket.getaddrinfo(
            "::", None, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE | socket.AI_ADDRCONFIG
        )
    except (socket.gaierror, UnicodeError):
        return False
    return True


def md5sum(filename):
    """
    Calculate the MD5 checksum of a file.
    """

    hash_md5 = hashlib.md5()
    with open(filename, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()
