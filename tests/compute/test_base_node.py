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

import asyncio
import os
import shutil
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from gns3server.compute.base_node import BaseNode
from gns3server.compute.compute_error import ComputeError
from gns3server.compute.docker.docker_vm import DockerVM
from gns3server.compute.error import NodeError
from gns3server.compute.nios.nio_udp import NIOUDP
from gns3server.compute.vpcs import VPCS
from gns3server.compute.vpcs.vpcs_vm import VPCSVM
from tests.utils import AsyncioMagicMock, asyncio_patch


@pytest_asyncio.fixture(scope="function")
async def manager(port_manager):

    m = VPCS.instance()
    m.port_manager = port_manager
    return m


@pytest.fixture(scope="function")
def node(compute_project, manager):

    return VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)


def test_temporary_directory(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    assert isinstance(node.temporary_directory, str)


def test_console(compute_project, manager, port_manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    # pick a port that is actually free on this host: a hardcoded one may be
    # taken by a running gns3server/qemu on a dev machine, and the setter would
    # silently replace it with the next free port
    console_port = port_manager.get_free_tcp_port(node.project)
    port_manager.release_tcp_port(console_port, node.project)
    node.console = console_port
    assert node.console == console_port
    node.console = None
    assert node.console is None


def test_internal_proxy_ports_stay_out_of_the_console_range():
    """Saved console ports of nodes that are still to be loaded must not be taken."""
    manager = MagicMock()
    manager.port_manager.console_port_range = (5000, 10000)
    node = SimpleNamespace(_manager=manager, _project="p")
    BaseNode._free_internal_port(node)
    manager.port_manager.get_free_tcp_port.assert_called_once_with("p", port_range_start=10001, port_range_end=15000)


def test_change_console_port(node, port_manager):

    port1 = port_manager.get_free_tcp_port(node.project)
    port2 = port_manager.get_free_tcp_port(node.project)
    port_manager.release_tcp_port(port1, node.project)
    port_manager.release_tcp_port(port2, node.project)
    node.console = port1
    node.console = port2
    assert node.console == port2
    port_manager.reserve_tcp_port(port1, node.project)


def test_console_vnc_invalid(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "vnc"
    with pytest.raises(NodeError):
        node.console = 2012


@pytest.mark.asyncio
async def test_close(node, port_manager):

    assert node.console is not None
    aux = port_manager.get_free_tcp_port(node.project)
    port_manager.release_tcp_port(aux, node.project)

    node.aux = aux
    port = node.console
    assert await node.close()
    # Raise an exception if the port is not free
    port_manager.reserve_tcp_port(port, node.project)
    # Raise an exception if the port is not free
    port_manager.reserve_tcp_port(aux, node.project)
    assert node.console is None
    assert node.aux is None

    # Called twice closed should return False
    assert await node.close() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_aux", [False, True])
async def test_console_wrappers_close_every_upstream_even_when_aux_start_fails(node, monkeypatch, fail_aux):
    import asyncio

    writers = [MagicMock(wait_closed=AsyncMock(), drain=AsyncMock()) for _ in range(2)]
    listeners = [MagicMock(wait_closed=AsyncMock()) for _ in range(2)]
    monkeypatch.setattr(
        asyncio, "open_connection", AsyncMock(side_effect=[(MagicMock(), writer) for writer in writers])
    )
    monkeypatch.setattr("gns3server.compute.base_node.AsyncioTelnetServer.write_client_intro", AsyncMock())
    monkeypatch.setattr(
        "gns3server.compute.base_node.AsyncioTelnetServer.start",
        AsyncMock(side_effect=[listeners[0], OSError("aux bind failed") if fail_aux else listeners[1]]),
    )
    node._wrap_console = node._wrap_aux = True
    node._console_type = node._aux_type = "telnet"
    if fail_aux:
        with pytest.raises(OSError, match="aux bind failed"):
            await node.start_wrap_console()
    else:
        await node.start_wrap_console()
        await node.stop_wrap_console()
    for writer in writers:
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
    listeners[0].close.assert_called_once()
    assert node._configuration_console_proxy is None
    assert not node._wrap_console_writers
    assert not node._wrapper_telnet_servers


def test_aux(compute_project, manager, port_manager):

    aux = port_manager.get_free_tcp_port(compute_project)
    port_manager.release_tcp_port(aux, compute_project)

    node = DockerVM(
        "test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, "ubuntu", aux=aux, aux_type="telnet"
    )
    assert node.aux == aux
    node.aux = None
    assert node.aux is None


def test_allocate_aux(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    assert node.aux is None

    # Docker has an aux port by default
    node = DockerVM(
        "test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, "ubuntu", aux_type="telnet"
    )
    assert node.aux is not None


def test_change_aux_port(compute_project, manager, port_manager):

    node = DockerVM(
        "test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, "ubuntu", aux_type="telnet"
    )
    port1 = port_manager.get_free_tcp_port(node.project)
    port2 = port_manager.get_free_tcp_port(node.project)
    port_manager.release_tcp_port(port1, node.project)
    port_manager.release_tcp_port(port2, node.project)
    node.aux = port1
    node.aux = port2
    assert node.aux == port2
    port_manager.reserve_tcp_port(port1, node.project)


@pytest.mark.asyncio
async def test_update_ubridge_udp_connection(node):

    filters = {"latency": [10]}

    snio = NIOUDP(1245, "localhost", 1246)
    dnio = NIOUDP(1245, "localhost", 1244)
    dnio.filters = filters
    with asyncio_patch("gns3server.compute.base_node.BaseNode._ubridge_apply_filters") as mock:
        await node.update_ubridge_udp_connection("VPCS-10", snio, dnio)
    mock.assert_called_with("VPCS-10", filters)


@pytest.mark.asyncio
async def test_ubridge_apply_filters(node):

    filters = OrderedDict((("latency", [10]), ("bpf", ["icmp[icmptype] == 8\ntcp src port 53"])))
    node._ubridge_send = AsyncioMagicMock()
    await node._ubridge_apply_filters("VPCS-10", filters)
    node._ubridge_send.assert_any_call("bridge reset_packet_filters VPCS-10")
    node._ubridge_send.assert_any_call("bridge add_packet_filter VPCS-10 filter0 latency 10")


@pytest.mark.asyncio
async def test_ubridge_apply_filters_rejects_kernel_only(node):
    """
    Netem-extension filters have no relay equivalent: applying them on a
    relay bridge must fail loudly instead of pushing an unknown filter type
    to uBridge.
    """

    node._ubridge_send = AsyncioMagicMock()
    with pytest.raises(NodeError, match="kernel-datapath"):
        await node._ubridge_apply_filters("VPCS-10", {"delay": [100, 10], "rate": ["512kbit"]})
    node._ubridge_send.assert_not_called()


@pytest.mark.asyncio
async def test_ubridge_apply_bpf_filters(node):

    filters = {"bpf": ["icmp[icmptype] == 8\ntcp src port 53"]}
    node._ubridge_send = AsyncioMagicMock()
    await node._ubridge_apply_filters("VPCS-10", filters)
    node._ubridge_send.assert_any_call("bridge reset_packet_filters VPCS-10")
    node._ubridge_send.assert_any_call('bridge add_packet_filter VPCS-10 filter0 bpf "icmp[icmptype] == 8"')
    node._ubridge_send.assert_any_call('bridge add_packet_filter VPCS-10 filter1 bpf "tcp src port 53"')


@pytest.mark.asyncio
async def test_set_marker_filter_state_off(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._marker_filter_bridges["m", "L"] = "VPCS-10"
    await node._ubridge_set_marker_filter_state("m", False)
    node._ubridge_send.assert_called_with("bridge enable_packet_filter VPCS-10 m off")


@pytest.mark.asyncio
async def test_set_marker_filter_state_on(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._marker_filter_bridges["m", "L"] = "VPCS-10"
    await node._ubridge_set_marker_filter_state("m", True)
    node._ubridge_send.assert_called_with("bridge enable_packet_filter VPCS-10 m on")


@pytest.mark.asyncio
async def test_marker_pause_sends_command(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_hypervisor = AsyncioMagicMock()
    await node._ubridge_marker_pause()
    node._ubridge_hypervisor.send.assert_called_with("marker pause")


@pytest.mark.asyncio
async def test_marker_resume_sends_command(compute_project, manager):

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_hypervisor = AsyncioMagicMock()
    await node._ubridge_marker_resume()
    node._ubridge_hypervisor.send.assert_called_with("marker resume")


@pytest.mark.asyncio
async def test_apply_markers_turns_disabled_filter_off(compute_project, manager):
    # Part A: a disabled marker is installed (add_packet_filter) then turned off
    # with enable_packet_filter … off, and its bridge is recorded for toggling.

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {"m": {"bpf": "icmp", "tag": None, "link_id": "L1", "direction": None, "enabled": False}}
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    node._ubridge_send.assert_any_call("bridge enable_packet_filter VPCS-10 m off")
    assert node._marker_filter_bridges["m", "L1"] == "VPCS-10"


def test_marker_linktype_normalizes():
    # Ethernet / unset → None (linktype omitted; uBridge defaults to EN10MB).
    assert VPCSVM._marker_linktype(None) is None
    assert VPCSVM._marker_linktype("") is None
    assert VPCSVM._marker_linktype("DLT_EN10MB") is None
    # Serial DLTs from SerialPort.data_link_types, DLT_ prefix stripped.
    assert VPCSVM._marker_linktype("DLT_C_HDLC") == "C_HDLC"
    assert VPCSVM._marker_linktype("DLT_PPP_SERIAL") == "PPP_SERIAL"
    assert VPCSVM._marker_linktype("DLT_FRELAY") == "FRELAY"
    assert VPCSVM._marker_linktype("DLT_ATM_RFC1483") == "ATM_RFC1483"
    # Case-insensitive input → canonical uppercase (pcap_datalink_name_to_val is
    # case-sensitive and expects the uppercase form). Shared by base_node and IOU.
    assert VPCSVM._marker_linktype("dlt_c_hdlc") == "C_HDLC"


@pytest.mark.asyncio
async def test_apply_markers_appends_linktype_for_serial(compute_project, manager):
    # A serial data_link_type reaches the uBridge mark command as `linktype C_HDLC`
    # so the BPF offsets and pcap decode match the WAN encapsulation.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {
        "m": {
            "bpf": "icmp",
            "tag": None,
            "link_id": "L1",
            "direction": None,
            "data_link_type": "DLT_C_HDLC",
            "enabled": True,
        }
    }
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    sent = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("linktype C_HDLC" in s for s in sent)


@pytest.mark.asyncio
async def test_apply_markers_omits_linktype_for_ethernet(compute_project, manager):
    # Ethernet (DLT_EN10MB) → no linktype keyword; uBridge defaults to EN10MB.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {
        "m": {
            "bpf": "icmp",
            "tag": None,
            "link_id": "L1",
            "direction": None,
            "data_link_type": "DLT_EN10MB",
            "enabled": True,
        }
    }
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    sent = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert not any("linktype" in s for s in sent)


@pytest.mark.asyncio
async def test_delete_marker_capture_removes_pcap_and_entry(compute_project, manager):
    # Deleting a marker's capture removes its pcap and forgets the bridge entry.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    markers_dir = compute_project.markers_working_directory()
    os.makedirs(markers_dir, exist_ok=True)
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"
    pcap = os.path.join(markers_dir, f"{node.id}_L1_m.pcap")
    open(pcap, "wb").write(b"data")

    await node.delete_marker_capture("m", "L1")

    assert not os.path.exists(pcap)
    assert ("m", "L1") not in node._marker_filter_bridges


@pytest.mark.asyncio
async def test_delete_marker_capture_idempotent_when_missing(compute_project, manager):
    # No file on disk → must not raise, and still clears the entry.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"

    await node.delete_marker_capture("m", "L1")

    assert ("m", "L1") not in node._marker_filter_bridges


@pytest.mark.asyncio
async def test_delete_marker_capture_sends_delete_filter(compute_project, manager):
    # With uBridge running, removing a marker issues a fine-grained
    # delete_packet_filter (not a bridge-wide reset) so sibling pcaps stay open.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running.return_value = True
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"

    await node.delete_marker_capture("m", "L1")

    node._ubridge_send.assert_any_call("bridge delete_packet_filter VPCS-10 m")
    assert ("m", "L1") not in node._marker_filter_bridges


@pytest.mark.asyncio
async def test_delete_marker_capture_drops_from_nio_markers(compute_project, manager):
    # The marker spec cached on the port NIO (nio.markers) is what
    # _ubridge_apply_markers reads on node start. delete_marker_capture must drop
    # it, else deleting a marker while the node is stopped leaves the spec in
    # nio.markers and starting the node reinstalls it (empty pcap reappears).
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {"m": {"bpf": "icmp", "tag": None, "link_id": "L1", "direction": None, "enabled": True}}
    await node.delete_marker_capture("m", "L1", nio)
    assert "m" not in nio.markers


@pytest.mark.asyncio
async def test_rebuild_marker_filter_delete_then_add(compute_project, manager):
    # rebuild re-installs a single filter (delete_packet_filter + add) with the
    # new params, no bridge reset; enabled=False turns it off after re-add.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running.return_value = True
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"

    await node.rebuild_marker_filter("m", "L1", "tcp", tag=7, direction="rx", enabled=False)

    cmds = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("delete_packet_filter VPCS-10 m" in c for c in cmds)
    assert any("add_packet_filter VPCS-10 m mark" in c and "tcp" in c for c in cmds)
    assert any("enable_packet_filter VPCS-10 m off" in c for c in cmds)


@pytest.mark.asyncio
async def test_apply_markers_skips_already_installed(compute_project, manager):
    # Incremental apply: a marker already in _marker_filter_bridges is not
    # re-added (uBridge keeps it across reset), so its pcap isn't reopened.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"  # already installed
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {"m": {"bpf": "icmp", "tag": None, "link_id": "L1", "direction": None, "enabled": True}}
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    cmds = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert not any("add_packet_filter" in c for c in cmds)  # skipped, not re-added


@pytest.mark.asyncio
async def test_apply_markers_deletes_removed(compute_project, manager):
    # Reconcile: a marker no longer in nio.markers is deleted from uBridge
    # (filter + registry), not left as an orphan still matching packets.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running.return_value = True
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"
    node._marker_specs["m", "L1"] = {"bpf": "icmp", "enabled": True}
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {}  # marker removed
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.unregister = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    cmds = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("delete_packet_filter VPCS-10 m" in c for c in cmds)
    assert ("m", "L1") not in node._marker_filter_bridges
    assert ("m", "L1") not in node._marker_specs


@pytest.mark.asyncio
async def test_apply_markers_rebuilds_changed_bpf(compute_project, manager):
    # Reconcile: a marker whose bpf changed is rebuilt (delete + re-add), so
    # uBridge ends up with the new expression — not the stale original.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running.return_value = True
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"
    node._marker_specs["m", "L1"] = {
        "bpf": "icmp",
        "tag": None,
        "direction": None,
        "data_link_type": None,
        "enabled": True,
    }
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {"m": {"bpf": "tcp", "tag": None, "link_id": "L1", "direction": None, "enabled": True}}
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    cmds = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("delete_packet_filter VPCS-10 m" in c for c in cmds)  # old removed
    assert any("add_packet_filter VPCS-10 m mark" in c and "tcp" in c for c in cmds)  # new added


@pytest.mark.asyncio
async def test_apply_markers_preserves_markers_on_other_bridges(compute_project, manager):
    # Regression: reconciling one NIO must not delete markers installed on this
    # node's OTHER bridges/NIOs. _marker_filter_bridges is node-wide, but
    # `desired` only carries the current NIO's markers — the delete pass must be
    # scoped to the current bridge, or updating one link wipes every other link's
    # markers + pcaps.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    node._ubridge_hypervisor = MagicMock()
    node._ubridge_hypervisor.is_running.return_value = True
    # Two links, each with a marker on its own bridge:
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"
    node._marker_specs["m", "L1"] = {"bpf": "icmp", "enabled": True}
    node._marker_filter_bridges["m", "L2"] = "VPCS-20"
    node._marker_specs["m", "L2"] = {"bpf": "tcp", "enabled": True}
    # Update only the VPCS-10 NIO; "m" is gone from this link — but the marker
    # on VPCS-20 (L2) must survive untouched.
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {}
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.unregister = MagicMock()
        await node._ubridge_apply_markers("VPCS-10", nio)
    cmds = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("delete_packet_filter VPCS-10 m" in c for c in cmds)  # L1 removed on its bridge
    assert not any("VPCS-20" in c for c in cmds)  # other bridge untouched
    assert ("m", "L1") not in node._marker_filter_bridges
    assert ("m", "L2") in node._marker_filter_bridges  # L2 preserved


@pytest.mark.asyncio
async def test_stop_ubridge_clears_marker_bridges(compute_project, manager):
    # uBridge stopping drops every marker filter — the map must clear so the next
    # apply re-installs them instead of skipping as "already installed".
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._marker_filter_bridges["m", "L1"] = "VPCS-10"
    await node._stop_ubridge()
    assert node._marker_filter_bridges == {}


class _GoneConsoleWebsocket:
    """
    Stand-in for the compute-side WebSocket when the peer (the controller, or a
    browser) is already gone: receive() yields the disconnect message and
    send_bytes raises WebSocketDisconnect — what starlette raises from send
    after the transport reports OSError.
    """

    def __init__(self):
        self.client = SimpleNamespace(host="127.0.0.1", port=5000)

    async def receive(self):
        return {"type": "websocket.disconnect"}

    async def send_bytes(self, data):
        from starlette.websockets import WebSocketDisconnect

        raise WebSocketDisconnect(code=1006)


class _RecordingConsoleWebsocket:
    """
    Stand-in for the compute-side WebSocket that stays connected and records
    what the console pump sends to the peer.
    """

    def __init__(self):
        self.client = SimpleNamespace(host="127.0.0.1", port=5000)
        self.sent = []
        self.closed = None

    async def receive(self):
        # the client never sends anything and never leaves: the pump task
        # stays pending until the teardown cancels it
        await asyncio.sleep(3600)
        return {"type": "websocket.disconnect"}

    async def send_bytes(self, data):
        self.sent.append(data)

    async def close(self, code=1000):
        self.closed = code


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionError, asyncio.CancelledError])
async def test_console_websocket_releases_ssh_connection_when_terminal_setup_fails(node, monkeypatch, failure):
    node._console_type = "ssh"
    node.status = "started"
    connection = MagicMock(create_process=AsyncMock(side_effect=failure), wait_closed=AsyncMock())
    monkeypatch.setattr("gns3server.compute.base_node.asyncssh.connect", AsyncMock(return_value=connection))
    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()

    if failure is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await node.start_websocket_console(websocket)
    else:
        await node.start_websocket_console(websocket)
        websocket.close.assert_awaited_once_with(code=1000)

    connection.close.assert_called_once_with()
    connection.wait_closed.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_console_websocket_client_disconnect_while_node_output_streams(
    compute_project, manager, port_manager, monkeypatch, caplog
):
    # regression test: the client disconnects while the node is still streaming
    # console output. telnet_forward used to let the (empty-str) WebSocketDisconnect
    # from send_bytes escape, logging a message-less WARNING.
    import logging

    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node.status = "started"

    telnet_reader = MagicMock()
    telnet_reader.at_eof.return_value = False
    telnet_reader.read = AsyncioMagicMock(return_value=b"device output")
    telnet_writer = MagicMock()
    telnet_writer.wait_closed = AsyncioMagicMock()

    async def fake_open_connection(*args, **kwargs):
        return telnet_reader, telnet_writer

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    with caplog.at_level(logging.INFO):
        await node.start_websocket_console(_GoneConsoleWebsocket())

    assert telnet_writer.close.called
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("has disconnected from compute console WebSocket while node output" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_aux_websocket_console_uses_aux_port(compute_project, manager, port_manager, monkeypatch):
    # aux=True must open the TCP stream to the auxiliary console port, not the main console port
    node = DockerVM(
        "test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, "ubuntu", aux_type="telnet"
    )
    node.status = "started"
    node._console_type = "telnet"

    connected_ports = []

    telnet_reader = MagicMock()
    telnet_reader.at_eof.return_value = True
    telnet_writer = MagicMock()
    telnet_writer.wait_closed = AsyncioMagicMock()

    async def fake_open_connection(host, port, *args, **kwargs):
        connected_ports.append(port)
        return telnet_reader, telnet_writer

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()

    await node.start_websocket_console(websocket, aux=True)

    assert connected_ports == [node.aux]
    websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_aux_websocket_console_ssh_connects_to_external_aux_port(compute_project, manager, monkeypatch):
    # SSH auxiliary consoles must be reached through an SSH client connecting to the
    # external aux port (the AsyncioSSHServer there), like the main console does.
    node = DockerVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager, "ubuntu", aux_type="ssh")
    node.status = "started"

    connection = MagicMock(create_process=AsyncMock(return_value=MagicMock()), wait_closed=AsyncMock())
    connect_mock = AsyncMock(return_value=connection)
    monkeypatch.setattr("gns3server.compute.base_node.asyncssh.connect", connect_mock)

    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()

    await node.start_websocket_console(websocket, aux=True)

    assert connect_mock.call_args.kwargs["port"] == node.aux
    websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_aux_websocket_console_rejects_when_no_aux_allocated(compute_project, manager, monkeypatch):
    # a node without an auxiliary console (aux_type=none, no port allocated) must be
    # rejected cleanly instead of attempting to connect to port None
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node.status = "started"

    open_mock = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", open_mock)

    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()

    await node.start_websocket_console(websocket, aux=True)

    websocket.close.assert_awaited_once_with(code=1000)
    open_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_node_working_directory(node):

    working_dir = node.working_dir
    with open(os.path.join(working_dir, "test.txt"), "w") as f:
        f.write("TEST")
    await node.delete()
    assert not os.path.exists(working_dir)


@pytest.mark.asyncio
async def test_delete_directory_without_user_permissions(node):
    # regression test: a failed deletion must not chmod the directory to S_IWRITE (0o200),
    # which removes the search permission and makes the directory undeletable
    working_dir = node.working_dir
    with open(os.path.join(working_dir, "test.txt"), "w") as f:
        f.write("TEST")
    os.chmod(working_dir, 0o200)
    try:
        await node.delete()
        assert not os.path.exists(working_dir)
    finally:
        # restore the permissions so a failed test does not leave an undeletable
        # directory behind on the shared project path
        if os.path.exists(working_dir):
            os.chmod(working_dir, 0o700)


@pytest.mark.asyncio
async def test_delete_directory_with_readonly_entries(node):

    working_dir = node.working_dir
    with open(os.path.join(working_dir, "test.txt"), "w") as f:
        f.write("TEST")
    os.chmod(os.path.join(working_dir, "test.txt"), 0o000)
    os.chmod(working_dir, 0o500)  # remove the write permission
    try:
        await node.delete()
        assert not os.path.exists(working_dir)
    finally:
        if os.path.exists(working_dir):
            os.chmod(working_dir, 0o700)


@pytest.mark.asyncio
async def test_delete_directory_with_file_recreated_during_deletion(node, monkeypatch):
    # regression test: a concurrent MD5 checksum computation can cache its result in the
    # node directory while it is being deleted, recreating a file after shutil.rmtree
    # has listed the directory (rmtree then silently gives up on the final rmdir)
    working_dir = node.working_dir
    with open(os.path.join(working_dir, "hda_disk_image.md5sum"), "w") as f:
        f.write("0" * 32)
    real_rmtree = shutil.rmtree
    calls = 0

    def rmtree_recreating_a_file(directory, onerror=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            # delete the entries but leave one behind, as if the final rmdir
            # had failed with ENOTEMPTY after the error handler returned
            for entry in os.listdir(directory):
                os.remove(os.path.join(directory, entry))
            with open(os.path.join(directory, "hda_disk_image.md5sum"), "w") as f:
                f.write("0" * 32)
            return
        real_rmtree(directory, onerror=onerror, **kwargs)

    monkeypatch.setattr("gns3server.compute.base_node.shutil.rmtree", rmtree_recreating_a_file)
    await node.delete()
    assert calls == 2
    assert not os.path.exists(working_dir)


@pytest.mark.asyncio
async def test_delete_directory_failure_raises(node, monkeypatch):

    working_dir = node.working_dir
    with open(os.path.join(working_dir, "test.txt"), "w") as f:
        f.write("TEST")

    def rmtree_not_deleting(directory, onerror=None, **kwargs):
        pass  # simulate a persistent deletion failure

    monkeypatch.setattr("gns3server.compute.base_node.shutil.rmtree", rmtree_not_deleting)
    with pytest.raises(ComputeError):
        await node.delete()
    assert os.path.exists(working_dir)


@pytest.mark.asyncio
async def test_console_target_accessors_default_to_the_console_stream(compute_project, manager):
    # the default accessors must keep every existing node type on the compute
    # console stream: the extraction is a no-op for them
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "telnet"
    assert node._console_target_host() == manager.port_manager.console_host
    assert node._console_target_port() == node.console
    assert node._console_target_kind() == "telnet"


@pytest.mark.asyncio
async def test_console_websocket_connects_to_console_target(compute_project, manager, port_manager, monkeypatch):
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "telnet"
    node.status = "started"

    connected = {}
    telnet_reader = MagicMock()
    telnet_reader.at_eof.return_value = True
    telnet_writer = MagicMock()
    telnet_writer.wait_closed = AsyncioMagicMock()

    async def fake_open_connection(host, port, *args, **kwargs):
        connected["host"] = host
        connected["port"] = port
        return telnet_reader, telnet_writer

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    await node.start_websocket_console(_GoneConsoleWebsocket())

    assert connected["host"] == port_manager.console_host
    assert connected["port"] == node.console


@pytest.mark.asyncio
async def test_console_websocket_closes_when_console_host_is_empty(compute_project, manager, monkeypatch):
    # an empty console host must close the WebSocket with an explicit message:
    # getaddrinfo("") would resolve to the compute's own loopback and silently
    # dial it (e.g. a Cloud node with a remote console type but no host set)
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "telnet"
    node.status = "started"
    monkeypatch.setattr(node, "_console_target_host", lambda: "")
    open_connection = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", open_connection)

    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()
    await node.start_websocket_console(websocket)

    websocket.close.assert_awaited_once_with(code=1000)
    open_connection.assert_not_called()


@pytest.mark.asyncio
async def test_vnc_websocket_closes_when_console_host_is_empty(compute_project, manager, monkeypatch):
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "vnc"
    node.status = "started"
    monkeypatch.setattr(node, "_console_target_host", lambda: "")
    open_connection = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", open_connection)

    websocket = _GoneConsoleWebsocket()
    websocket.close = AsyncMock()
    await node.start_vnc_websocket_console(websocket)

    websocket.close.assert_awaited_once_with(code=1000)
    open_connection.assert_not_called()


@pytest.mark.asyncio
async def test_console_websocket_notifies_when_console_stream_resets(compute_project, manager, monkeypatch):
    # when the console stream dies while the client is still connected (e.g. the
    # remote device behind a cloud node resets the connection), the terminal must
    # be told instead of getting a silent close (issue #3281 smoke testing)
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "telnet"
    node.status = "started"

    telnet_reader = MagicMock()
    telnet_reader.at_eof.return_value = False
    telnet_reader.read = AsyncioMagicMock(side_effect=ConnectionResetError(104, "Connection reset by peer"))
    telnet_writer = MagicMock()
    telnet_writer.wait_closed = AsyncioMagicMock()

    async def fake_open_connection(*args, **kwargs):
        return telnet_reader, telnet_writer

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    websocket = _RecordingConsoleWebsocket()
    await node.start_websocket_console(websocket)

    notification = b"".join(websocket.sent)
    assert manager.port_manager.console_host.encode() in notification
    assert str(node.console).encode() in notification
    assert b"Connection reset by peer" in notification
    assert websocket.closed == 1000


@pytest.mark.asyncio
async def test_vnc_console_websocket_notifies_when_vnc_server_resets(compute_project, manager, monkeypatch):
    # same notification for the VNC pump: the read-side failure is swallowed by
    # the pump's own exception handler, so it must notify there too
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._console_type = "vnc"
    node.status = "started"

    vnc_reader = MagicMock()
    vnc_reader.at_eof.return_value = False
    vnc_reader.read = AsyncioMagicMock(side_effect=ConnectionResetError(104, "Connection reset by peer"))
    vnc_writer = MagicMock()
    vnc_writer.wait_closed = AsyncioMagicMock()

    async def fake_open_connection(*args, **kwargs):
        return vnc_reader, vnc_writer

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

    websocket = _RecordingConsoleWebsocket()
    await node.start_vnc_websocket_console(websocket)

    notification = b"".join(websocket.sent)
    assert b"Connection reset by peer" in notification
    assert websocket.closed == 1000


# ---------------------------------------------------------------------------
# Fine-grained marker ops must stay in sync with the restart state
# ---------------------------------------------------------------------------


def _marker_nio():
    # One port NIO carrying the marker spec the controller pushes (the same
    # dict shape _markers_for_node builds).
    nio = NIOUDP(1234, "127.0.0.1", 4321)
    nio.markers = {"m": {"bpf": "icmp", "tag": None, "link_id": "L1", "direction": None, "enabled": True}}
    return nio


def test_iter_port_nios_covers_node_shapes():
    # The restart-state sync walks every NIO storage shape: IOU's combined
    # adapter list, QEMU/Docker/VPCS's ethernet adapters, Dynamips' slots and
    # the builtin switch/cloud port dict. Unknown shapes yield nothing.
    nio_a, nio_b, nio_c = object(), object(), object()
    iou_like = SimpleNamespace(_adapters=[SimpleNamespace(ports={0: nio_a, 1: None})])
    qemu_like = SimpleNamespace(_ethernet_adapters=[SimpleNamespace(ports={0: nio_b})])
    switch_like = SimpleNamespace(_nios={1: nio_c, 2: None})
    dynamips_like = SimpleNamespace(_slots=[SimpleNamespace(ports={0: nio_c})])
    assert list(BaseNode._iter_port_nios(iou_like)) == [nio_a]
    assert list(BaseNode._iter_port_nios(qemu_like)) == [nio_b]
    assert list(BaseNode._iter_port_nios(switch_like)) == [nio_c]
    assert list(BaseNode._iter_port_nios(dynamips_like)) == [nio_c]
    assert list(BaseNode._iter_port_nios(SimpleNamespace())) == []


@pytest.mark.asyncio
async def test_set_marker_filter_state_syncs_restart_state(compute_project, manager):
    # Toggling a running marker must not only flip uBridge: the specs and the
    # port NIO's markers dict are what a node start re-installs from. Without
    # the sync, a marker enabled while the node runs restarts muted — the UI
    # shows the rule on while uBridge keeps it off.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = _marker_nio()
    node._ethernet_adapter.add_nio(0, nio)
    node._marker_filter_bridges["m", "L1"] = "VPCS-1"
    node._marker_specs["m", "L1"] = nio.markers["m"]

    assert await node.set_marker_filter_state("m", False) is True

    node._ubridge_send.assert_called_with("bridge enable_packet_filter VPCS-1 m off")
    assert nio.markers["m"]["enabled"] is False
    assert node._marker_specs["m", "L1"]["enabled"] is False


@pytest.mark.asyncio
async def test_set_marker_filter_state_with_node_stopped_syncs_nio(compute_project, manager):
    # A toggle on a stopped node finds no uBridge filters — it must still sync
    # the NIO spec, so the next start installs the marker in the toggled state
    # (the marker-definition resume path on a down capture node).
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = _marker_nio()
    nio.markers["m"]["enabled"] = False
    node._ethernet_adapter.add_nio(0, nio)

    assert await node.set_marker_filter_state("m", True) is True

    assert nio.markers["m"]["enabled"] is True
    assert node._ubridge_send.call_count == 0


@pytest.mark.asyncio
async def test_set_marker_filter_state_unknown_marker_returns_false(compute_project, manager):
    # A marker carried nowhere (typo, deleted) is a 404 for the caller.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()

    assert await node.set_marker_filter_state("nope", True) is False
    assert node._ubridge_send.call_count == 0


@pytest.mark.asyncio
async def test_resumed_marker_reinstalls_enabled_after_restart(compute_project, manager):
    # The reported bug, end to end on the compute side: a marker paused and
    # resumed while the node runs, then the node restarts. The reconcile used
    # to re-install the marker from its stale paused spec and immediately mute
    # it; the toggle now syncs the spec, so the restart installs it ON.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = _marker_nio()
    node._ethernet_adapter.add_nio(0, nio)
    node._marker_filter_bridges["m", "L1"] = "VPCS-1"
    node._marker_specs["m", "L1"] = nio.markers["m"]

    await node.set_marker_filter_state("m", False)  # definition paused
    await node.set_marker_filter_state("m", True)  # definition resumed

    # Node restart: the uBridge state is gone, the reconcile starts over from
    # the NIO spec (the same flow _networking/_kernel_attach drive on start).
    node._marker_filter_bridges.clear()
    node._marker_specs.clear()
    node._ubridge_send.reset_mock()
    with patch("gns3server.compute.marker.marker_manager.MarkerManager") as mm:
        mm.instance.return_value.register = MagicMock()
        await node._ubridge_apply_markers("VPCS-1", nio)

    sent = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("add_packet_filter" in cmd and 'mark "icmp"' in cmd for cmd in sent)
    assert not any("enable_packet_filter" in cmd for cmd in sent)  # not muted
    assert ("m", "L1") in node._marker_filter_bridges  # re-registered for toggling


@pytest.mark.asyncio
async def test_rebuild_marker_filter_syncs_specs_and_nio(compute_project, manager):
    # Rebuilding a running marker (new BPF/tag/direction) updates the restart
    # state too: a node restart must not resurrect the pre-rebuild filter.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_hypervisor = AsyncioMagicMock()
    node._ubridge_send = AsyncioMagicMock()
    nio = _marker_nio()
    node._ethernet_adapter.add_nio(0, nio)
    node._marker_filter_bridges["m", "L1"] = "VPCS-1"
    node._marker_specs["m", "L1"] = nio.markers["m"]

    await node.rebuild_marker_filter("m", "L1", "tcp port 1234", tag=7, direction="tx", enabled=True)

    assert nio.markers["m"]["bpf"] == "tcp port 1234"
    assert nio.markers["m"]["tag"] == 7
    assert nio.markers["m"]["direction"] == "tx"
    assert node._marker_specs["m", "L1"]["bpf"] == "tcp port 1234"
    sent = [c.args[0] for c in node._ubridge_send.call_args_list]
    assert any("delete_packet_filter VPCS-1 m" in cmd for cmd in sent)
    assert any('add_packet_filter VPCS-1 m mark "tcp port 1234"' in cmd for cmd in sent)


@pytest.mark.asyncio
async def test_rebuild_marker_filter_when_stopped_syncs_nio_only(compute_project, manager):
    # A rebuild on a stopped node has no uBridge to talk to — the NIO spec is
    # still updated so the next start installs the rebuilt filter.
    node = VPCSVM("test", "00010203-0405-0607-0809-0a0b0c0d0e0f", compute_project, manager)
    node._ubridge_send = AsyncioMagicMock()
    nio = _marker_nio()
    node._ethernet_adapter.add_nio(0, nio)

    await node.rebuild_marker_filter("m", "L1", "tcp port 1234", tag=7, direction="tx", enabled=True)

    assert nio.markers["m"]["bpf"] == "tcp port 1234"
    assert nio.markers["m"]["tag"] == 7
    assert nio.markers["m"]["direction"] == "tx"
    assert node._ubridge_send.call_count == 0
