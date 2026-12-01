#
# Copyright (C) 2020 GNS3 Technologies Inc.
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


"""Tests for the curated Netmiko device type allowlist."""

import re

import pytest

from gns3server.agent.gns3_copilot.utils.netmiko_device_types import (
    NETMIKO_DEVICE_TYPE_ALLOWLIST,
    SUPPORTED_NETMIKO_DEVICE_TYPES,
    is_supported_netmiko_device_type,
    supported_netmiko_device_types_help,
    unsupported_netmiko_device_type_error,
)

# The template/appliance/node schemas only accept lowercase identifiers
NETMIKO_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")


def test_allowlist_names_are_unique_and_well_formed():
    names = [entry.name for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST]
    assert len(names) == len(set(names))
    for name in names:
        assert NETMIKO_NAME_PATTERN.match(name)
        assert not name.endswith("_ssh")
        assert name != "autodetect"
    assert SUPPORTED_NETMIKO_DEVICE_TYPES == frozenset(names)


def test_custom_flag_matches_gns3_prefix():
    for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST:
        assert entry.custom == entry.name.startswith("gns3_")


def test_every_entry_carries_a_note():
    for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST:
        assert entry.note


def test_is_supported_netmiko_device_type():
    assert is_supported_netmiko_device_type("cisco_ios_telnet")
    assert is_supported_netmiko_device_type("gns3_vpcs_telnet")
    # SSH-only platform types cannot work over GNS3 console paths
    assert not is_supported_netmiko_device_type("cisco_ios")
    assert not is_supported_netmiko_device_type("fortinet")
    assert not is_supported_netmiko_device_type("")
    assert not is_supported_netmiko_device_type(None)


def test_unsupported_netmiko_device_type_error_lists_supported_values():
    error = unsupported_netmiko_device_type_error("fortinet", device_name="FW1")
    assert error.startswith("Device 'FW1': ")
    assert "fortinet" in error
    assert "Telnet" in error
    assert "cisco_ios_telnet" in error
    # supported and empty values produce no error
    assert unsupported_netmiko_device_type_error("cisco_ios_telnet") == ""
    assert unsupported_netmiko_device_type_error("gns3_vpcs_telnet", device_name="PC1") == ""


def test_unsupported_netmiko_device_type_error_accepts_empty_values():
    # None and the empty string mean "no device type configured" and are legitimate
    assert unsupported_netmiko_device_type_error(None) == ""
    assert unsupported_netmiko_device_type_error("") == ""


def test_supported_netmiko_device_types_help_matches_allowlist():
    assert supported_netmiko_device_types_help() == ", ".join(entry.name for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST)


def test_allowlist_types_exist_in_installed_netmiko():
    """
    Guard against typos and Netmiko renames: built-in entries must exist in
    the installed CLASS_MAPPER, custom entries must register on import.
    """

    pytest.importorskip("netmiko", reason="netmiko is not installed")

    import importlib

    # "from netmiko import ssh_dispatcher" is shadowed by a function of the
    # same name in netmiko's __init__, so import the module through importlib
    sd = importlib.import_module("netmiko.ssh_dispatcher")

    for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST:
        if not entry.custom:
            assert entry.name in sd.CLASS_MAPPER

    # custom drivers register their 'gns3_*' types on import
    importlib.import_module("gns3server.agent.gns3_copilot.utils.custom_netmiko")
    for entry in NETMIKO_DEVICE_TYPE_ALLOWLIST:
        if entry.custom:
            assert entry.name in sd.CLASS_MAPPER
