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
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, mock_open, patch

import aiohttp
import pytest
import pytest_asyncio
from pydantic import ValidationError

from gns3server.compute.compute_error import ComputeError
from gns3server.compute.docker import Docker
from gns3server.compute.docker.docker_error import DockerError, DockerHttp404Error
from gns3server.compute.docker.docker_vm import _SEED_EMPTY, _SEED_NOT_IN_IMAGE, _SEED_SEEDED, DockerVM
from gns3server.compute.docker.vendor_docker_vm import VendorDockerVM
from gns3server.compute.error import ImageMissingError
from gns3server.compute.ubridge.ubridge_error import UbridgeNamespaceError
from gns3server.config import Config
from gns3server.schemas.config import DockerSettings
from gns3server.schemas.controller.projects import Variable
from tests.utils import AsyncioMagicMock, asyncio_patch


@pytest_asyncio.fixture
async def manager(port_manager):

    m = Docker.instance()
    m.port_manager = port_manager
    # The daemon events feed has its own tests in test_docker.py; keep the
    # node-level lifecycle tests from spawning the real stream task.
    m.ensure_events_monitor = MagicMock()
    return m


@pytest_asyncio.fixture(scope="function")
async def vm(compute_project, manager):

    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", aux_type="none")
    vm._cid = "e90e34656842"
    vm.mac_address = "02:42:3d:b7:93:00"
    # Interface monitoring has its own focused tests below. Keep unrelated
    # lifecycle tests isolated from a real Docker exec stream.
    vm._start_interface_monitor = AsyncioMagicMock()
    vm._stop_interface_monitor = AsyncioMagicMock()
    return vm


@pytest_asyncio.fixture(autouse=True)
async def mock_volume_seeding():
    """
    create() seeds persistent volumes with real `docker create`/`docker cp`
    subprocess calls. Every create-path test must stay off the real Docker
    CLI; the seeding test below consumes the yielded mock to assert on the
    seeded volumes.
    """

    with (
        patch.object(DockerVM, "_create_seed_container", AsyncMock(return_value="seedcid")),
        patch.object(DockerVM, "_seed_volume_from_container", AsyncMock()) as seed_mock,
        patch.object(DockerVM, "_remove_seed_container", AsyncMock()),
        patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)),
    ):
        yield seed_mock


# The autouse fixture above replaces the seeding helpers; tests that exercise
# the real seeding code re-bind this capture over the mock.
_real_create_seed_container = DockerVM._create_seed_container
_real_seed_volume_from_container = DockerVM._seed_volume_from_container


# --- vendor-only GNS3_* knobs are refused on standard nodes ---


@pytest.mark.asyncio
async def test_standard_node_refuses_vendor_only_knobs(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                environment="FOO=bar\nGNS3_DEVICES=/dev/fuse\nGNS3_SHM_SIZE=1024",
            )
            with pytest.raises(DockerError, match="vendor-only knobs"):
                await vm.create()


@pytest.mark.asyncio
async def test_standard_node_refuses_skip_init(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", environment="GNS3_SKIP_INIT=1"
            )
            with pytest.raises(DockerError, match="GNS3_SKIP_INIT"):
                await vm.create()


def test_json(vm, compute_project):

    assert vm.asdict() == {
        "container_id": "e90e34656842",
        "image": "ubuntu:latest",
        "name": "test",
        "project_id": compute_project.id,
        "node_id": vm.id,
        "adapters": 1,
        "mac_address": "02:42:3d:b7:93:00",
        "console": vm.console,
        "console_type": "telnet",
        "aux_type": "none",
        "console_resolution": "1024x768",
        "console_http_port": 80,
        "console_http_path": "/",
        "extra_hosts": None,
        "extra_volumes": [],
        "extra_configs": [],
        "memory": 0,
        "cpus": 0,
        "privileged": None,
        "aux": vm.aux,
        "start_command": vm.start_command,
        "environment": vm.environment,
        "node_directory": vm.working_dir,
        "status": "stopped",
        "usage": "",
    }


def test_start_command(vm):

    vm.start_command = "hello"
    assert vm.start_command == "hello"
    vm.start_command = " "
    assert vm.start_command is None


@pytest.mark.asyncio
async def test_create(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_tag(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:16.04")
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:16.04",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_vnc(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu", console_type="vnc", console=5900
            )
            vm._start_vnc = MagicMock()
            vm._display = 42
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": f"/tmp/.X11-unix/X{vm._display}",
                                "Target": f"/tmp/.X11-unix/X{vm._display}",
                                "ReadOnly": True,
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": [
                        "container=docker",
                        "GNS3_VOLUMES=/etc/network",
                        "GNS3_MAX_ETHERNET=eth0",
                        "QT_GRAPHICSSYSTEM=native",
                        "DISPLAY=:42",
                    ],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._start_vnc.called
        assert vm._cid == "e90e34656806"
        assert vm._console_type == "vnc"


@pytest.mark.asyncio
async def test_create_with_extra_hosts(compute_project, manager):

    extra_hosts = "test:199.199.199.1\ntest2:199.199.199.1"
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_hosts=extra_hosts)
            await vm.create()
            called_kwargs = mock.call_args[1]
            assert "GNS3_EXTRA_HOSTS=199.199.199.1\ttest\n199.199.199.1\ttest2" in called_kwargs["data"]["Env"]
        assert vm._extra_hosts == extra_hosts


@pytest.mark.asyncio
async def test_create_applies_env_host_config(compute_project, manager):
    """
    GNS3_SHM_SIZE / GNS3_DEVICES are applied as native Docker HostConfig keys
    (ShmSize, Devices) at create time -- not forwarded as container env vars --
    so they work even for vendor nodes that skip init.sh. Other GNS3_-prefixed
    vars stay dropped from the container environment.
    """

    environment = (
        "GNS3_SHM_SIZE=1024\n"
        "GNS3_DEVICES=/dev/fuse\n"
        "GNS3_EVIL=should-be-dropped\n"  # GNS3_ -> never forwarded as env
        "FOO=bar"  # normal var -> forwarded
    )
    # the knobs are vendor-class-only: run the HostConfig plumbing on a
    # vendor node (XRd consumes them exactly this way)
    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {"Entrypoint": None, "Cmd": [], "Volumes": None},
    }

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = VendorDockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                console_type="docker_exec",
                environment=environment,
            )
            await vm.create()
            data = mock.call_args[1]["data"]
            host_config = data["HostConfig"]
            assert host_config["ShmSize"] == 1024 * 1024 * 1024
            assert host_config["Devices"] == [
                {"PathOnHost": "/dev/fuse", "PathInContainer": "/dev/fuse", "CgroupPermissions": "rwm"}
            ]
            env = data["Env"]
            assert "FOO=bar" in env
            assert not any(e.startswith(("GNS3_SHM_SIZE=", "GNS3_DEVICES=", "GNS3_EVIL=")) for e in env), (
                "GNS3_ user vars must not leak into the container environment"
            )


@pytest.mark.asyncio
async def test_create_applies_env_sysctls(compute_project, manager):
    """
    GNS3_SYSCTLS entries are applied as native Docker HostConfig Sysctls at
    create time: the runtime sets namespaced sysctls host-side when the netns
    is created, so forwarding works even where the container cannot write
    /proc/sys (read-only mount, LSM) and no privileged flag is needed.
    Multiple lines merge; malformed entries are dropped; the knob is never
    forwarded as a container env var.
    """

    environment = (
        "GNS3_SYSCTLS=net.ipv4.ip_forward=1, net.ipv6.conf.all.forwarding=1;\n"
        "GNS3_SYSCTLS=net.ipv4.conf.all.rp_filter=0\n"
        "GNS3_SYSCTLS=net.ipv4.ip_forward\n"  # no '=' -> dropped
        "GNS3_SYSCTLS=kernel.something=1\n"  # non-namespaced key passes the parser; the daemon rejects it at create
        "GNS3_EVIL=should-be-dropped"  # normal GNS3_ drop still applies
    )
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", environment=environment)
            await vm.create()
            data = mock.call_args[1]["data"]
            assert data["HostConfig"]["Sysctls"] == {
                "net.ipv4.ip_forward": "1",
                "net.ipv6.conf.all.forwarding": "1",
                "net.ipv4.conf.all.rp_filter": "0",
                "kernel.something": "1",
            }
            assert not any(e.startswith("GNS3_SYSCTLS=") for e in data["Env"]), (
                "GNS3_ user vars must not leak into the container environment"
            )


@pytest.mark.asyncio
async def test_create_masks_systemd_units(compute_project, manager):
    """
    GNS3_MASK_UDEV=1 binds /dev/null over the udev units, and GNS3_MASK_SYSTEMD
    does the same for arbitrary units -- stopping a privileged systemd container
    from udev-coldplugging host devices.
    """

    environment = "GNS3_MASK_UDEV=1\nGNS3_MASK_SYSTEMD=foo.service,bar.socket"
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", environment=environment)
            await vm.create()
            masked = {
                m["Target"] for m in mock.call_args[1]["data"]["HostConfig"]["Mounts"] if m.get("Source") == "/dev/null"
            }
            for unit in DockerVM._UDEV_UNITS:
                assert f"/etc/systemd/system/{unit}" in masked
            for path in DockerVM._UDEVADM_PATHS:
                assert path in masked
            assert "/etc/systemd/system/foo.service" in masked
            assert "/etc/systemd/system/bar.socket" in masked


@pytest.mark.asyncio
async def test_create_with_extra_configs(compute_project, manager):
    """
    extra_configs entries are written to the node working directory and
    bind-mounted read-only at their target path inside the container.
    """

    extra_configs = [{"target": "/firstboot.cfg", "content": "username clab\n!\nend"}]
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_configs=extra_configs)
            await vm.create()
            mounts = mock.call_args[1]["data"]["HostConfig"]["Mounts"]
            injected = [m for m in mounts if m.get("Target") == "/firstboot.cfg"]
            assert len(injected) == 1
            assert injected[0]["ReadOnly"] is True
            with open(injected[0]["Source"]) as f:
                assert f.read() == "username clab\n!\nend"
            # injected files may be scripts the image's entrypoint executes
            # in place: they must carry the exec bit
            import stat

            assert stat.S_IMODE(os.stat(injected[0]["Source"]).st_mode) == 0o755


@pytest.mark.asyncio
async def test_create_with_extra_configs_invalid_target(compute_project, manager):
    """
    An extra_configs target that is not absolute (or contains '..') is rejected.
    """

    extra_configs = [{"target": "relative/path", "content": "x"}]
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_configs=extra_configs)
            with pytest.raises(DockerError):
                await vm.create()


@pytest.mark.asyncio
async def test_create_with_colon_in_project_name(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            with patch("gns3server.compute.project.Project.node_working_directory", return_value="/tmp/test_:_/"):
                vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
                with pytest.raises(DockerError):
                    await vm.create()


@pytest.mark.asyncio
async def test_create_with_extra_hosts_wrong_format(compute_project, manager):
    extra_hosts = "test"

    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_hosts=extra_hosts)
            with pytest.raises(DockerError):
                await vm.create()


@pytest.mark.asyncio
async def test_create_with_empty_extra_hosts(compute_project, manager):
    extra_hosts = "test:\n"

    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_hosts=extra_hosts)
            await vm.create()
            called_kwargs = mock.call_args[1]
            assert len([e for e in called_kwargs["data"]["Env"] if "GNS3_EXTRA_HOSTS" in e]) == 0


@pytest.mark.asyncio
async def test_create_with_ipv6_extra_hosts(compute_project, manager):
    """IPv6 addresses contain colons themselves: entries are split on the first colon only."""

    extra_hosts = "test:2001:db8::1"
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", extra_hosts=extra_hosts)
            await vm.create()
            called_kwargs = mock.call_args[1]
            assert "GNS3_EXTRA_HOSTS=2001:db8::1\ttest" in called_kwargs["data"]["Env"]
    assert vm._extra_hosts == extra_hosts


@pytest.mark.asyncio
async def test_create_with_project_variables(compute_project, manager):
    response = {"Id": "e90e34656806", "Warnings": []}

    compute_project.variables = [
        {"name": "VAR1"},
        {"name": "VAR2", "value": "VAL1"},
        {"name": "VAR3", "value": "2x${VAR2}"},
    ]

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
            await vm.create()
            called_kwargs = mock.call_args[1]
            assert "VAR1=" in called_kwargs["data"]["Env"]
            assert "VAR2=VAL1" in called_kwargs["data"]["Env"]
            assert "VAR3=2xVAL1" in called_kwargs["data"]["Env"]
    compute_project.variables = None


@pytest.mark.asyncio
async def test_create_with_project_variable_without_value(compute_project, manager):
    """A variable with no value (model default None, or explicit null) is passed as an empty string."""

    response = {"Id": "e90e34656806", "Warnings": []}

    compute_project.variables = [
        Variable(name="LAB"),
        {"name": "NULL", "value": None},
        {"name": "REF", "value": "${LAB}x"},
    ]

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
            await vm.create()
            env = mock.call_args[1]["data"]["Env"]
            assert "LAB=" in env
            assert "NULL=" in env
            assert "REF=x" in env
    compute_project.variables = None


@pytest.mark.asyncio
async def test_create_start_cmd(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
            vm._start_command = "/bin/ls"
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/ls"],
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_environment(compute_project, manager):
    """
    Allow user to pass an environment. User can't override our
    internal variables
    """

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
            vm.environment = "YES=1\nNO=0\nGNS3_MAX_ETHERNET=eth2"
            await vm.create()
            assert mock.call_args[1]["data"]["Env"] == [
                "container=docker",
                "GNS3_VOLUMES=/etc/network",
                "GNS3_MAX_ETHERNET=eth0",
                "YES=1",
                "NO=0",
            ]


@pytest.mark.asyncio
async def test_create_environment_with_last_new_line_character(compute_project, manager):
    """
    Allow user to pass an environment. User can't override our
    internal variables
    """

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
            vm.environment = "YES=1\nNO=0\nGNS3_MAX_ETHERNET=eth2\n"
            await vm.create()
            assert mock.call_args[1]["data"]["Env"] == [
                "container=docker",
                "GNS3_VOLUMES=/etc/network",
                "GNS3_MAX_ETHERNET=eth0",
                "YES=1",
                "NO=0",
            ]


@pytest.mark.asyncio
async def test_create_image_not_available(compute_project, manager):

    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
    vm._get_image_information = MagicMock(side_effect=DockerHttp404Error("missing"))
    with asyncio_patch("gns3server.compute.docker.Docker.query") as query_mock:
        with pytest.raises(ImageMissingError, match="ubuntu:latest"):
            await vm.create()
        query_mock.assert_not_called()


@pytest.mark.asyncio
async def test_create_image_digest_match(compute_project, manager):

    response = {"Id": "sha256:" + "a" * 64, "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
        vm = DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", image_digest="sha256:" + "a" * 64
        )
        await vm.create()
        # the last query is the container creation: the digest check let it through
        assert mock.call_args[0] == ("POST", f"containers/create?name={vm.docker_name}")
        assert vm._cid == "sha256:" + "a" * 64


@pytest.mark.asyncio
async def test_create_image_digest_mismatch(compute_project, manager):

    response = {"Id": "sha256:" + "b" * 64, "Warnings": []}
    vm = DockerVM(
        "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", image_digest="sha256:" + "a" * 64
    )
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as query_mock:
        with pytest.raises(ImageMissingError, match="ubuntu:latest"):
            await vm.create()
        # only the image inspect happened: no container was created from the stale image
        query_mock.assert_called_once_with("GET", "images/ubuntu:latest/json")


@pytest.mark.asyncio
async def test_create_image_digest_translated_for_this_daemon(compute_project, manager):
    """
    Image ids are not comparable across image stores: the daemon on the
    controller host may pin the config digest while this daemon reports the
    manifest digest for the same content. An image this compute received from
    the controller is accepted through the translation recorded at load time.
    """

    controller_digest = "sha256:" + "a" * 64
    local_id = "sha256:" + "b" * 64
    manager._image_id_translations["ubuntu:latest"] = (controller_digest, local_id)

    response = {"Id": local_id, "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
        vm = DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", image_digest=controller_digest
        )
        await vm.create()
        # the last query is the container creation: the translated pin let it through
        assert mock.call_args[0] == ("POST", f"containers/create?name={vm.docker_name}")
        assert vm._cid == local_id


@pytest.mark.asyncio
async def test_create_image_digest_translated_only_for_the_synced_content(compute_project, manager):
    """
    A tag that now points to some other image on this daemon stays missing, even
    when this image name was synced from the controller before.
    """

    controller_digest = "sha256:" + "a" * 64
    manager._image_id_translations["ubuntu:latest"] = (controller_digest, "sha256:" + "c" * 64)

    response = {"Id": "sha256:" + "b" * 64, "Warnings": []}
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", image_digest=controller_digest)
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as query_mock:
        with pytest.raises(ImageMissingError, match="ubuntu:latest"):
            await vm.create()
        # only the image inspect happened: no container was created from the stale image
        query_mock.assert_called_once_with("GET", "images/ubuntu:latest/json")


@pytest.mark.asyncio
async def test_create_with_user(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {
            "User": "test",
        },
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "User": "root",
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": [
                        "container=docker",
                        "GNS3_VOLUMES=/etc/network",
                        "GNS3_MAX_ETHERNET=eth0",
                        "GNS3_USER=test",
                    ],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_invalid_format_1(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["vol1"])
            with pytest.raises(DockerError):
                await vm.create()


@pytest.mark.asyncio
async def test_create_with_extra_volumes_invalid_format_2(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol1", ""]
            )
            with pytest.raises(DockerError):
                await vm.create()


@pytest.mark.asyncio
async def test_create_with_extra_volumes_invalid_format_3(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol1/.."]
            )
            with pytest.raises(DockerError):
                await vm.create()


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_1_image(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {
            "Volumes": {"/vol/1": None},
        },
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1"]
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol", "1"),
                                "Target": "/vol/1",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network:/vol/1", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_2_user(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1", "/vol/1"]
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol", "1"),
                                "Target": "/vol/1",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network:/vol/1", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_3_subdir(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1/", "/vol"]
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol"),
                                "Target": "/vol",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network:/vol", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_4_backslash(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol//", "/vol"]
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol"),
                                "Target": "/vol",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network:/vol", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_5_subdir_issue_1595(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/etc"])
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc"),
                                "Target": "/etc",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes_duplicate_6_subdir_issue_1595(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=["/etc/test", "/etc"],
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc"),
                                "Target": "/etc",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_create_with_extra_volumes(compute_project, manager):

    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {
            "Volumes": {"/vol/1": None},
        },
    }

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/2"]
            )
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol", "1"),
                                "Target": "/vol/1",
                            },
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "vol", "2"),
                                "Target": "/vol/2",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network:/vol/1:/vol/2", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


# --- host path binds in extra_volumes ("host:container:rw" or "host:container:ro") ---


@pytest.mark.asyncio
async def test_create_with_host_bind_refused_when_disabled(compute_project, manager):

    # Host binds are off by default: the refusal happens at node creation,
    # before any container exists. Bind-shaped entries (a host:container
    # pair) keep this plain refusal when the gate is off — the stricter
    # syntax rules only apply once the feature is enabled.
    with pytest.raises(DockerError, match="allow_host_binds"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/tmp/share:/data"]
        )


@pytest.mark.asyncio
async def test_create_with_host_bind(compute_project, manager):

    Config.instance().settings.Docker.allow_host_binds = True
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=["/tmp/share:/data:rw"],
            )
            await vm.create()
            sent = mock.call_args.kwargs["data"]
            assert {
                "Type": "bind",
                "Source": "/tmp/share",
                "Target": "/data",
                "ReadOnly": False,
            } in sent["HostConfig"]["Mounts"]
            # host binds stay out of the persistence chain: /data must not
            # appear in GNS3_VOLUMES and no /gns3volumes alias is created
            assert not any(e.startswith("GNS3_VOLUMES=") and "/data" in e for e in sent["Env"])
            assert not any(m["Target"].startswith("/gns3volumes/data") for m in sent["HostConfig"]["Mounts"])
            # raw entries round-trip unchanged
            assert vm.asdict()["extra_volumes"] == ["/tmp/share:/data:rw"]


@pytest.mark.asyncio
async def test_create_with_bare_host_bind_refused(compute_project, manager):

    # No default mount mode: a bare "host:container" pair is refused so a
    # stored entry always shows whether it is mounted :rw or :ro.
    Config.instance().settings.Docker.allow_host_binds = True
    with pytest.raises(DockerError, match="missing its mount mode"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/tmp/share:/data"]
        )


@pytest.mark.asyncio
async def test_create_with_host_bind_unsupported_option_refused(compute_project, manager):

    # Docker-style option suffixes other than :rw/:ro are refused instead of
    # being silently parsed as a container path.
    Config.instance().settings.Docker.allow_host_binds = True
    with pytest.raises(DockerError, match="unsupported mount option"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/tmp/share:/data:z"]
        )


@pytest.mark.asyncio
async def test_bind_shaped_entry_keeps_gate_refusal_when_disabled(compute_project, manager):

    # With the gate off, bind-shaped entries keep the plain "disabled"
    # refusal: the stricter syntax rules do not leak to servers without
    # the feature.
    with pytest.raises(DockerError, match="allow_host_binds"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/tmp/share:/data:z"]
        )


@pytest.mark.asyncio
async def test_create_with_host_bind_to_existing_file(compute_project, manager, tmp_path):

    # A single-file bind (config files are the classic case): the source
    # exists as a FILE, and makedirs(exist_ok=True) does NOT tolerate that —
    # it only tolerates existing directories. The create must not touch the
    # file and must not raise.
    config_file = tmp_path / "myconf"
    config_file.write_text("key=value")
    Config.instance().settings.Docker.allow_host_binds = True
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=[f"{config_file}:/etc/container.conf:ro"],
            )
            await vm.create()
            sent = mock.call_args.kwargs["data"]
            assert {
                "Type": "bind",
                "Source": str(config_file),
                "Target": "/etc/container.conf",
                "ReadOnly": True,
            } in sent["HostConfig"]["Mounts"]
    assert config_file.is_file()


@pytest.mark.asyncio
async def test_create_with_host_bind_creates_missing_source_directory(compute_project, manager, tmp_path):

    # A bind whose host path does not exist yet is created as a DIRECTORY
    # by the GNS3 user (so Docker never creates it as root-owned).
    source = tmp_path / "missing" / "share"
    assert not source.exists()
    Config.instance().settings.Docker.allow_host_binds = True
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=[f"{source}:/data:rw"],
            )
            await vm.create()
    assert source.is_dir()


@pytest.mark.asyncio
async def test_create_with_host_bind_read_only(compute_project, manager):

    Config.instance().settings.Docker.allow_host_binds = True
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=["/tmp/share:/data:ro"],
            )
            await vm.create()
            mounts = mock.call_args.kwargs["data"]["HostConfig"]["Mounts"]
            assert {"Type": "bind", "Source": "/tmp/share", "Target": "/data", "ReadOnly": True} in mounts
            assert vm.host_bind_targets == ["/data"]


@pytest.mark.asyncio
async def test_extra_volume_colonful_container_path_refused(compute_project, manager):

    # A single path carrying a colon ("/data:ro") is refused regardless of
    # the allow_host_binds gate: it is not a valid container path (nothing
    # sensible persists at a path with a colon) and not a bind either (no
    # host path). The old behavior silently persisted a volume literally
    # named "/data:ro".
    for entry in ["/data:ro", "/data:rw", "/data:backup"]:
        with pytest.raises(DockerError, match="':' is not allowed in a container path"):
            DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=[entry])


@pytest.mark.asyncio
async def test_create_with_host_bind_target_reserved_paths(compute_project, manager):

    Config.instance().settings.Docker.allow_host_binds = True
    with pytest.raises(DockerError, match="/gns3"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/tmp/share:/gns3"]
        )
    with pytest.raises(DockerError, match="gns3volumes"):
        DockerVM(
            "test",
            str(uuid.uuid4()),
            compute_project,
            manager,
            "ubuntu:latest",
            extra_volumes=["/tmp/share:/gns3volumes/etc/network"],
        )


@pytest.mark.asyncio
async def test_create_with_host_bind_conflicts(compute_project, manager):

    Config.instance().settings.Docker.allow_host_binds = True
    # a container path and a host bind cannot cover each other
    with pytest.raises(DockerError, match="overlaps"):
        DockerVM(
            "test",
            str(uuid.uuid4()),
            compute_project,
            manager,
            "ubuntu:latest",
            extra_volumes=["/data", "/tmp/share:/data:rw"],
        )
    # two host binds cannot cover each other either
    with pytest.raises(DockerError, match="overlaps"):
        DockerVM(
            "test",
            str(uuid.uuid4()),
            compute_project,
            manager,
            "ubuntu:latest",
            extra_volumes=["/tmp/a:/data:rw", "/tmp/b:/data/sub:rw"],
        )
    # the host path must be absolute and cannot contain '..'
    with pytest.raises(DockerError, match="must be an absolute path"):
        DockerVM(
            "test",
            str(uuid.uuid4()),
            compute_project,
            manager,
            "ubuntu:latest",
            extra_volumes=["/tmp/../etc:/data:rw"],
        )


@pytest.mark.asyncio
async def test_create_with_host_bind_conflicts_with_image_volume(compute_project, manager):

    Config.instance().settings.Docker.allow_host_binds = True
    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {
            "Volumes": {"/data": None},
        },
    }
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=["/tmp/share:/data:rw"],
            )
            with pytest.raises(DockerError, match="conflicts with persisted volume"):
                await vm.create()


@pytest.mark.asyncio
async def test_host_bind_refused_outside_configured_roots(compute_project, manager, monkeypatch):

    Config.instance().settings.Docker.allow_host_binds = True
    monkeypatch.setattr(Config.instance().settings.Docker, "host_bind_roots", ["/srv/lab"])
    with pytest.raises(DockerError, match="host_bind_roots"):
        DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/etc:/data:rw"])


@pytest.mark.asyncio
async def test_host_bind_allowed_within_configured_roots(compute_project, manager, monkeypatch, tmp_path):

    Config.instance().settings.Docker.allow_host_binds = True
    root = str(tmp_path / "lab")
    monkeypatch.setattr(Config.instance().settings.Docker, "host_bind_roots", [root])
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            # the root itself and a descendant are both allowed
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=[f"{root}:/data:rw", f"{root}/share:/other:rw"],
            )
            await vm.create()
            mounts = mock.call_args.kwargs["data"]["HostConfig"]["Mounts"]
            assert {"Type": "bind", "Source": root, "Target": "/data", "ReadOnly": False} in mounts
            assert {"Type": "bind", "Source": f"{root}/share", "Target": "/other", "ReadOnly": False} in mounts


@pytest.mark.asyncio
async def test_host_bind_roots_match_by_path_component(compute_project, manager, monkeypatch):

    Config.instance().settings.Docker.allow_host_binds = True
    # "/srv/labc" shares a string prefix with "/srv/lab" but not a path
    # component: it must be refused
    monkeypatch.setattr(Config.instance().settings.Docker, "host_bind_roots", ["/srv/lab"])
    with pytest.raises(DockerError, match="host_bind_roots"):
        DockerVM(
            "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/srv/labc:/data:rw"]
        )


@pytest.mark.asyncio
async def test_host_bind_roots_symlink_escape_refused(compute_project, manager, monkeypatch, tmp_path):

    Config.instance().settings.Docker.allow_host_binds = True
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "escape").symlink_to(outside)
    monkeypatch.setattr(Config.instance().settings.Docker, "host_bind_roots", [str(root)])
    with pytest.raises(DockerError, match="host_bind_roots"):
        DockerVM(
            "test",
            str(uuid.uuid4()),
            compute_project,
            manager,
            "ubuntu:latest",
            extra_volumes=[f"{root / 'escape'}:/data:rw"],
        )


@pytest.mark.asyncio
async def test_host_bind_roots_trailing_slash_normalized(compute_project, manager, monkeypatch, tmp_path):

    Config.instance().settings.Docker.allow_host_binds = True
    root = str(tmp_path / "lab")
    monkeypatch.setattr(Config.instance().settings.Docker, "host_bind_roots", [root + "/"])
    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                extra_volumes=[f"{root}/x:/data:rw"],
            )
            await vm.create()
            assert vm.host_bind_targets == ["/data"]


def test_host_bind_roots_config_validation():

    settings = DockerSettings()
    assert settings.host_bind_roots == []
    # string value from the configuration file is split on ';'
    assert DockerSettings(host_bind_roots="/a;/b").host_bind_roots == ["/a", "/b"]
    # trailing slashes are normalized away, '/' is kept
    assert DockerSettings(host_bind_roots=["/a/", "/"]).host_bind_roots == ["/a", "/"]
    with pytest.raises(ValidationError, match="absolute path"):
        DockerSettings(host_bind_roots=["relative/path"])
    with pytest.raises(ValidationError, match="absolute path"):
        DockerSettings(host_bind_roots=["/a/../b"])


# --- privileged flag ---


@pytest.mark.asyncio
async def test_privileged_resolves_solely_from_explicit_field(compute_project, manager):

    # privileged is judged solely from the explicit field: unset means the
    # auto tier (unprivileged) even for containers that skip init.sh —
    # GNS3_SKIP_INIT no longer implies privileged
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", privileged=None)
    assert vm.privileged is None
    assert vm.effective_privileged is False
    vm._gns3_init = False
    assert vm.effective_privileged is False
    vm.privileged = True
    assert vm.effective_privileged is True
    vm.privileged = False
    assert vm.effective_privileged is False


@pytest.mark.asyncio
async def test_create_with_privilege(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", privileged=True)
            await vm.create()
            sent = mock.call_args.kwargs["data"]
            assert sent["HostConfig"]["CapAdd"] == ["ALL"]
            assert sent["HostConfig"]["Privileged"] is True


@pytest.mark.asyncio
async def test_create_binds_volumes_at_real_paths(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM(
                "test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1"]
            )
            await vm.create()
            mounts = mock.call_args.kwargs["data"]["HostConfig"]["Mounts"]
            assert {"Type": "bind", "Source": os.path.join(vm.working_dir, "vol", "1"), "Target": "/vol/1"} in mounts
            # no /gns3volumes aliasing anywhere: volumes live at their real paths
            assert not any(m["Target"].startswith("/gns3volumes") for m in mounts)


@pytest.mark.asyncio
async def test_prepare_volumes_seeds_unseeded_volumes(compute_project, manager, mock_volume_seeding):

    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1"])
    with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
        await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})
    seeded = [call.args[1] for call in mock_volume_seeding.await_args_list]
    assert "/data" in seeded
    assert "/vol/1" in seeded
    # /etc/network is GNS3-generated server-side, never seeded from the image
    assert "/etc/network" not in seeded
    # ownership establishment happens at the first start, not at create:
    # no helper runs here
    helper.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_without_privilege(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", privileged=False)
            await vm.create()
            sent = mock.call_args.kwargs["data"]
            # explicit false is the strict tier: NET_ADMIN only, no SYS_ADMIN
            assert sent["HostConfig"]["CapAdd"] == ["NET_ADMIN"]
            assert sent["HostConfig"]["Privileged"] is False


@pytest.mark.asyncio
async def test_create_auto_tier_adds_sys_admin(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            # auto tier for an init.sh image: NET_ADMIN + SYS_ADMIN (some
            # daemons raise it at startup, e.g. FRR zebra); mount(2) stays
            # blocked by the default seccomp profile
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", privileged=None)
            await vm.create()
            sent = mock.call_args.kwargs["data"]
            assert sent["HostConfig"]["CapAdd"] == ["NET_ADMIN", "SYS_ADMIN"]
            assert sent["HostConfig"]["Privileged"] is False


@pytest.mark.asyncio
async def test_seed_container_is_created_with_a_command(compute_project, manager, mock_volume_seeding):

    # Images with neither ENTRYPOINT nor CMD (e.g. ceos) are refused by
    # "docker create" without a command. The seed container never starts,
    # so any command satisfies the daemon.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b"seedcid\n", b""))
    with patch.object(DockerVM, "_create_seed_container", _real_create_seed_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(return_value=process)) as mock_exec:
            assert await vm._create_seed_container() == "seedcid"
    assert mock_exec.await_args.args == ("docker", "create", "ubuntu:latest", "/bin/true")


@pytest.mark.asyncio
async def test_seed_volume_copies_directory_when_host_dir_absent(compute_project, manager, mock_volume_seeding):

    # First seed: copy the volume DIRECTORY itself so the image-native
    # ownership/modes of its root land on the host tree (images running as a
    # non-root USER could not read a server-owned volume root).
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    host_dir = os.path.join(vm.working_dir, "data")
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b"", b""))
    with patch.object(DockerVM, "_seed_volume_from_container", _real_seed_volume_from_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(return_value=process)) as mock_exec:
            await vm._seed_volume_from_container("seedcid", "/data", host_dir)
    assert mock_exec.await_args.args[1:4] == ("cp", "-a", "seedcid:/data")
    assert mock_exec.await_args.args[4] == vm.working_dir + "/"


@pytest.mark.asyncio
async def test_seed_volume_merges_content_into_existing_directory(compute_project, manager, mock_volume_seeding):

    # A directory left behind by an interrupted earlier seed is merged into,
    # never replaced.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    process = MagicMock(returncode=0)
    process.communicate = AsyncMock(return_value=(b"", b""))
    with patch.object(DockerVM, "_seed_volume_from_container", _real_seed_volume_from_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(return_value=process)) as mock_exec:
            await vm._seed_volume_from_container("seedcid", "/data", host_dir)
    assert mock_exec.await_args.args[1:5] == ("cp", "-a", "seedcid:/data/.", host_dir + "/")


@pytest.mark.asyncio
async def test_prepare_volumes_records_pending_ownership_for_seeded_volume(
    compute_project, manager, mock_volume_seeding
):

    # A volume the image provides is recorded server-side as it currently is
    # (server-owned): docker cp extracts as the invoking user and cannot
    # chown. The all-server-uid record is the pending-establishment signal
    # the first start acts on, and the server-owned window keeps staging
    # (startup configs etc.) writable until then.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/vol/1"])
    host_dir = os.path.join(vm.working_dir, "vol", "1")
    os.makedirs(host_dir)

    async def fake_seed(self, seed_cid, volume, host_dir):
        return _SEED_SEEDED

    with patch.object(DockerVM, "_seed_volume_from_container", fake_seed):
        with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
            await vm._prepare_volumes({"Config": {"Volumes": {}}})
    helper.assert_not_awaited()
    uid, gid = os.getuid(), os.getgid()
    with open(os.path.join(host_dir, ".gns3_perms")) as f:
        record = f.read()
    assert any(entry.endswith(f":{uid}:{gid}:/vol/1") for entry in record.split())


@pytest.mark.asyncio
async def test_prepare_volumes_marks_volumes_missing_from_image(compute_project, manager, mock_volume_seeding):

    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    host_dir = os.path.join(vm.working_dir, "data")

    async def failed_seed(self, seed_cid, volume, host_dir):
        return _SEED_NOT_IN_IMAGE  # the image does not provide the volume

    with patch.object(DockerVM, "_seed_volume_from_container", failed_seed):
        with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
            await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})
    # no ownership helper for a volume the image cannot provide an owner for
    helper.assert_not_awaited()
    with open(os.path.join(host_dir, ".gns3_perms")) as f:
        assert "not provided by the image" in f.read()


@pytest.mark.asyncio
async def test_prepare_volumes_reclaims_foreign_tree_hiding_a_record(compute_project, manager, mock_volume_seeding):

    # A session that never closed cleanly (crash, power-off) leaves the
    # volume tree in the native ownership a start established: the record
    # exists on disk but is unreachable from outside the foreign root, so
    # EACCES makes os.path.exists report it missing. The tree must be
    # reclaimed, then the record honored — never re-seeded over.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    perms_path = os.path.join(host_dir, ".gns3_perms")
    with open(perms_path, "w") as f:
        f.write("755:0:0:/data\n")

    # hide the record behind the foreign root until the reclaim restores access
    reclaimed = []
    real_exists = os.path.exists

    def fake_exists(path):
        if path == perms_path:
            return bool(reclaimed)
        return real_exists(path)

    def reclaim_side_effect(directory):
        reclaimed.append(directory)
        return True

    with (
        patch.object(DockerVM, "_volume_tree_is_foreign", AsyncMock(return_value=True)),
        patch.object(DockerVM, "_reclaim_directory_ownership", AsyncMock(side_effect=reclaim_side_effect)) as reclaim,
        patch("os.path.exists", side_effect=fake_exists),
    ):
        await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})

    reclaim.assert_called_once_with(host_dir)
    # the record hides behind the foreign root, it is not absent
    mock_volume_seeding.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_volumes_reclaims_foreign_tree_then_seeds(compute_project, manager, mock_volume_seeding):

    # Same foreign state, but no record at all (the crashed session never
    # got to seed): reclaim first, then the normal seed self-heal applies.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)

    with (
        patch.object(DockerVM, "_volume_tree_is_foreign", AsyncMock(return_value=True)),
        patch.object(DockerVM, "_reclaim_directory_ownership", AsyncioMagicMock(return_value=True)),
    ):
        await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})

    mock_volume_seeding.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_volumes_fails_when_foreign_tree_cannot_be_reclaimed(
    compute_project, manager, mock_volume_seeding
):

    # A tree that cannot be reclaimed fails the create with a reason and a
    # manual command, instead of a raw PermissionError out of the ASGI layer.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)

    with (
        patch.object(DockerVM, "_volume_tree_is_foreign", AsyncMock(return_value=True)),
        patch.object(DockerVM, "_reclaim_directory_ownership", AsyncioMagicMock(return_value=False)),
        pytest.raises(DockerError, match="could not be reclaimed"),
    ):
        await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})
    mock_volume_seeding.assert_not_awaited()


def test_write_volume_perms_record_reports_a_clear_error(vm, tmp_path):

    # A record that cannot be written (the .tmp path blocked by an entry we
    # cannot replace) fails with a reason, not a bare PermissionError.
    directory = tmp_path / "vol"
    directory.mkdir()
    os.makedirs(directory / ".gns3_perms.tmp")  # open("w") cannot replace a directory, whatever the uid
    with pytest.raises(DockerError, match="Could not write the ownership record"):
        vm._write_volume_perms_record("/data", str(directory))


@pytest.mark.asyncio
async def test_seed_volume_follows_symlink_to_target_content(compute_project, manager, mock_volume_seeding):

    # XRd's /xr-storage/config is a symlink into /xr-storage-shadow: docker
    # cp lands the link itself, and the seed must replace it with the
    # target's content (the bind mounted at start would shadow the link
    # with an empty directory anyway).
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    host_dir = os.path.join(vm.working_dir, "xr-storage", "config")
    os.makedirs(os.path.dirname(host_dir))  # normally done by _prepare_volumes

    def fake_cp(*args, **kwargs):
        source = args[3]
        if source == "seedcid:/xr-storage/config":
            os.symlink("/xr-storage-shadow/config", host_dir)  # what docker cp lands
        else:
            with open(os.path.join(host_dir, "config.db"), "w"):
                pass  # the target's content
        process = MagicMock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"", b""))
        return process

    with patch.object(DockerVM, "_seed_volume_from_container", _real_seed_volume_from_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(side_effect=fake_cp)) as mock_exec:
            seeded = await vm._seed_volume_from_container("seedcid", "/xr-storage/config", host_dir)
    assert seeded == _SEED_SEEDED
    assert not os.path.islink(host_dir)
    assert os.path.isfile(os.path.join(host_dir, "config.db"))
    second = mock_exec.await_args_list[1].args
    assert second[3] == "seedcid:/xr-storage-shadow/config/."
    assert second[4] == host_dir + "/"


@pytest.mark.asyncio
async def test_seed_volume_resolves_relative_symlink_against_volume_parent(
    compute_project, manager, mock_volume_seeding
):

    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    host_dir = os.path.join(vm.working_dir, "data", "cfg")
    os.makedirs(os.path.dirname(host_dir))  # normally done by _prepare_volumes
    copied_sources = []

    def fake_cp(*args, **kwargs):
        source = args[3]
        copied_sources.append(source)
        if source == "seedcid:/data/cfg":
            os.symlink("shadow/cfg", host_dir)  # relative link
        else:
            with open(os.path.join(host_dir, "content"), "w"):
                pass
        process = MagicMock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"", b""))
        return process

    with patch.object(DockerVM, "_seed_volume_from_container", _real_seed_volume_from_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(side_effect=fake_cp)):
            seeded = await vm._seed_volume_from_container("seedcid", "/data/cfg", host_dir)
    assert seeded == _SEED_SEEDED
    assert os.path.isfile(os.path.join(host_dir, "content"))
    # resolved against the volume's parent directory inside the container
    assert copied_sources[1] == "seedcid:/data/shadow/cfg/."


@pytest.mark.asyncio
async def test_seed_volume_symlink_target_not_in_image_starts_empty(compute_project, manager, mock_volume_seeding):

    # A symlink whose target the image does not provide (dangling inside the
    # image too): the volume starts as an empty directory. The outcome is
    # _SEED_EMPTY, not _SEED_NOT_IN_IMAGE: the image demonstrably provides
    # something at the volume path (the link itself was copied), so the
    # caller leaves no record and the next create() re-seeds.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest")
    host_dir = os.path.join(vm.working_dir, "data")

    def fake_cp(*args, **kwargs):
        source = args[3]
        if source == "seedcid:/data":
            os.symlink("/nowhere/data", host_dir)
        process = MagicMock(returncode=0 if source == "seedcid:/data" else 1)
        process.communicate = AsyncMock(return_value=(b"", b"no such file or directory"))
        return process

    with patch.object(DockerVM, "_seed_volume_from_container", _real_seed_volume_from_container):
        with patch("asyncio.subprocess.create_subprocess_exec", AsyncMock(side_effect=fake_cp)):
            seeded = await vm._seed_volume_from_container("seedcid", "/data", host_dir)
    assert seeded == _SEED_EMPTY
    assert os.path.isdir(host_dir)
    assert not os.path.islink(host_dir)
    assert os.listdir(host_dir) == []


@pytest.mark.asyncio
async def test_prepare_volumes_empty_outcome_leaves_no_record(compute_project, manager, mock_volume_seeding):

    # An _SEED_EMPTY volume (symlink chain too deep, target copy failed) is
    # record-less on purpose: a record would permanently claim the image
    # cannot provide the volume, killing the re-seed self-heal.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    host_dir = os.path.join(vm.working_dir, "data")

    async def empty_seed(self, seed_cid, volume, host_dir):
        return _SEED_EMPTY

    with patch.object(DockerVM, "_seed_volume_from_container", empty_seed):
        with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
            await vm._prepare_volumes({"Config": {"Volumes": {"/data": None}}})
    helper.assert_not_awaited()
    assert not os.path.exists(os.path.join(host_dir, ".gns3_perms"))


@pytest.mark.asyncio
async def test_ensure_native_ownership_repairs_poisoned_record(compute_project, manager, mock_volume_seeding):

    # A fix-permissions pass that ran on an already server-owned tree poisons
    # the record (all entries server-uid): the repair re-owns the tree from
    # the image's own directory owner and rewrites the record, all inside
    # the root helper (the server cannot write into the re-owned tree).
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    vm._volumes = ["/etc/network", "/data"]
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    uid, gid = os.getuid(), os.getgid()
    with open(os.path.join(host_dir, "file"), "w") as f:
        f.write("x")
    with open(os.path.join(host_dir, ".gns3_perms"), "w") as f:
        f.write(f"644:{uid}:{gid}:/data/file\n755:{uid}:{gid}:/data\n")
    with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
        await vm._ensure_native_volume_ownership()
    assert helper.await_count == 1
    script = helper.await_args.args[0]
    assert 'stat -c "%u:%g" "/data"' in script
    # the record's path rewrite must not anchor at line start: the stat
    # lines begin with the mode, /hostvol sits at the tail
    assert "s|/hostvol|/data|" in script
    assert "s|^/hostvol" not in script
    assert "/gns3/bin/busybox chown -h" in script
    assert helper.await_args.args[1] == [(host_dir, "/hostvol")]


@pytest.mark.asyncio
async def test_ensure_native_ownership_applies_record_for_skip_init(compute_project, manager, mock_volume_seeding):

    # Images that skip init.sh never restore ownership in-container: the
    # host-side helper applies the record (mounted at the real volume path
    # so the recorded paths resolve).
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    vm._volumes = ["/data"]
    vm._gns3_init = False
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    with open(os.path.join(host_dir, ".gns3_perms"), "w") as f:
        f.write("# gns3: volume not provided by the image\n700:911:911:/data\n644:911:911:/data/file\n")
    with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
        await vm._ensure_native_volume_ownership()
    assert helper.await_count == 1
    # comment lines (e.g. the not-in-image marker) must be skipped, not fed
    # to chmod/chown as garbage mode/user pairs
    assert 'case "$PERMS" in "#"*) continue ;; esac' in helper.await_args.args[0]
    assert 'done < "/data/.gns3_perms"' in helper.await_args.args[0]
    assert helper.await_args.args[1] == [(host_dir, "/data")]


@pytest.mark.asyncio
async def test_ensure_native_ownership_failure_fails_the_start(compute_project, manager, mock_volume_seeding):

    # The restore is a precondition of the start: a failing helper fails
    # the start with the reason instead of silently booting the image
    # against server-owned volumes. The poisoned record (all entries
    # server-uid) routes to the repair path, which is where it fails.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    vm._volumes = ["/data"]
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    uid, gid = os.getuid(), os.getgid()
    with open(os.path.join(host_dir, ".gns3_perms"), "w") as f:
        f.write(f"700:{uid}:{gid}:/data\n")
    with patch.object(
        DockerVM, "_run_ownership_helper", AsyncMock(side_effect=DockerError("Ownership helper for 'test' failed"))
    ):
        with pytest.raises(DockerError, match="Ownership helper"):
            await vm._ensure_native_volume_ownership()


@pytest.mark.asyncio
async def test_ensure_native_ownership_skips_standard_images(compute_project, manager, mock_volume_seeding):

    # Standard images restore ownership in init.sh, before the entrypoint:
    # no helper container on the start path.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    vm._volumes = ["/data"]
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    with open(os.path.join(host_dir, ".gns3_perms"), "w") as f:
        f.write("700:911:911:/data\n")
    with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
        await vm._ensure_native_volume_ownership()
    helper.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_native_ownership_respects_opt_out(compute_project, manager, mock_volume_seeding):

    # Subclasses that manage ownership themselves (IOL's runner maps the
    # server uid; the image has no shell) stay out of the machinery.
    vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", extra_volumes=["/data"])
    vm._volumes = ["/data"]
    vm._MANAGES_VOLUME_OWNERSHIP = False
    host_dir = os.path.join(vm.working_dir, "data")
    os.makedirs(host_dir)
    with patch.object(DockerVM, "_run_ownership_helper", AsyncMock(return_value=True)) as helper:
        await vm._ensure_native_volume_ownership()
    helper.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_node_creation_removes_empty_working_dir(compute_project, manager):

    async def fail_create(self):
        _ = self.working_dir  # the eager mkdir any staging step performs
        raise DockerError("boom")

    # compare against what older tests may already have left under the
    # shared project-files directory: only new leftovers are ours
    docker_files_dir = os.path.join(compute_project.path, "project-files", "docker")
    before = set(os.listdir(docker_files_dir)) if os.path.isdir(docker_files_dir) else set()

    with patch.object(DockerVM, "create", fail_create):
        with pytest.raises(DockerError):
            await manager.create_node("test", str(compute_project.id), None, image="ubuntu")

    after = set(os.listdir(docker_files_dir)) if os.path.isdir(docker_files_dir) else set()
    assert after == before


@pytest.mark.asyncio
async def test_get_container_state(vm):

    response = {
        "State": {
            "Error": "",
            "ExitCode": 9,
            "FinishedAt": "2015-01-06T15:47:32.080254511Z",
            "OOMKilled": False,
            "Paused": False,
            "Pid": 0,
            "Restarting": False,
            "Running": True,
            "StartedAt": "2015-01-06T15:47:32.072697474Z",
        }
    }
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
        assert await vm._get_container_state() == "running"

    response["State"]["Running"] = False
    response["State"]["Paused"] = True
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
        assert await vm._get_container_state() == "paused"

    response["State"]["Running"] = False
    response["State"]["Paused"] = False
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
        assert await vm._get_container_state() == "exited"


@pytest.mark.asyncio
async def test_is_running(vm):

    response = {"State": {"Running": False, "Paused": False}}
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
        assert await vm.is_running() is False

    response["State"]["Running"] = True
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
        assert await vm.is_running() is True


@pytest.mark.asyncio
async def test_pause(vm):

    with asyncio_patch("gns3server.compute.docker.Docker.query") as mock:
        await vm.pause()

    mock.assert_called_with("POST", "containers/e90e34656842/pause")
    assert vm.status == "suspended"


@pytest.mark.asyncio
async def test_unpause(vm):

    with asyncio_patch("gns3server.compute.docker.Docker.query") as mock:
        await vm.unpause()
    mock.assert_called_with("POST", "containers/e90e34656842/unpause")


@pytest.mark.asyncio
async def test_start(vm, manager, free_console_port, tmpdir):

    assert vm.status != "started"
    vm.adapters = 1

    vm.aux_type = "telnet"
    vm._start_aux = AsyncioMagicMock()

    vm._get_container_state = AsyncioMagicMock(return_value="stopped")
    vm._start_ubridge = AsyncioMagicMock()
    vm._get_namespace = AsyncioMagicMock(return_value=42)
    vm._add_ubridge_connection = AsyncioMagicMock()
    vm._start_console = AsyncioMagicMock()

    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, nio)

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            await vm.start()

    mock_query.assert_called_with("POST", "containers/e90e34656842/start")
    vm._add_ubridge_connection.assert_called_once_with(nio, 0, 0)
    assert vm._start_ubridge.called
    assert vm._start_console.called
    assert vm._start_aux.called
    assert vm._start_interface_monitor.called
    assert vm.status == "started"


@pytest.mark.asyncio
async def test_resources_installed(vm, manager, tmpdir):

    assert vm.status != "started"
    vm.adapters = 1

    docker_resources_path = os.path.join(tmpdir, "docker", "resources")
    os.makedirs(docker_resources_path, exist_ok=True)
    manager.resources_path = MagicMock(return_value=docker_resources_path)

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query"):
            with asyncio_patch("gns3server.compute.docker.DockerVM._start_ubridge"):
                with asyncio_patch("gns3server.compute.docker.DockerVM._get_namespace", return_value=42):
                    with asyncio_patch("gns3server.compute.docker.DockerVM._add_ubridge_connection"):
                        with asyncio_patch("gns3server.compute.docker.DockerVM._start_console"):
                            with patch(
                                "gns3server.compute.docker.Docker._extract_busybox_from_image",
                                side_effect=lambda dst: open(dst, "wb").write(b"\x7fELF musl fake"),
                            ):
                                await vm.start()

    assert vm.status == "started"
    assert os.path.exists(os.path.join(docker_resources_path, "init.sh"))
    assert os.path.exists(os.path.join(docker_resources_path, "run-cmd.sh"))
    assert os.path.exists(os.path.join(docker_resources_path, "bin", "busybox"))
    assert os.path.exists(os.path.join(docker_resources_path, "bin", "udhcpc"))
    assert os.path.exists(os.path.join(docker_resources_path, "etc", "udhcpc", "default.script"))


@pytest.mark.asyncio
async def test_start_namespace_failed(vm, manager, free_console_port):

    assert vm.status != "started"
    vm.adapters = 1

    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, nio)

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
            with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
                with asyncio_patch("gns3server.compute.docker.DockerVM._start_ubridge") as mock_start_ubridge:
                    with asyncio_patch(
                        "gns3server.compute.docker.DockerVM._get_namespace", return_value=42
                    ) as mock_namespace:
                        with asyncio_patch(
                            "gns3server.compute.docker.DockerVM._add_ubridge_connection",
                            side_effect=UbridgeNamespaceError(),
                        ) as mock_add_ubridge_connection:
                            with asyncio_patch(
                                "gns3server.compute.docker.DockerVM._get_log", return_value="Hello not available"
                            ) as mock_log:
                                with pytest.raises(DockerError):
                                    await vm.start()

    mock_query.assert_any_call("POST", "containers/e90e34656842/start")
    mock_add_ubridge_connection.assert_called_once_with(nio, 0, 0)
    assert mock_start_ubridge.called
    assert vm.status == "stopped"


@pytest.mark.asyncio
async def test_start_without_nio(vm):
    """
    If no nio exists we will create one.
    """

    assert vm.status != "started"
    vm.adapters = 1

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
            with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
                with asyncio_patch("gns3server.compute.docker.DockerVM._start_ubridge") as mock_start_ubridge:
                    with asyncio_patch("gns3server.compute.docker.DockerVM._get_namespace", return_value=42):
                        with asyncio_patch(
                            "gns3server.compute.docker.DockerVM._add_ubridge_connection"
                        ) as mock_add_ubridge_connection:
                            with asyncio_patch(
                                "gns3server.compute.docker.DockerVM._start_console"
                            ) as mock_start_console:
                                await vm.start()

    mock_query.assert_called_with("POST", "containers/e90e34656842/start")
    assert mock_add_ubridge_connection.called
    assert mock_start_ubridge.called
    assert mock_start_console.called
    assert vm.status == "started"


@pytest.mark.asyncio
async def test_start_unpause(vm):

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="paused"):
            with asyncio_patch("gns3server.compute.docker.DockerVM.unpause", return_value="paused") as mock:
                await vm.start()
    assert mock.called
    assert vm.status == "started"


@pytest.mark.asyncio
async def test_start_already_running_starts_interface_monitor(vm):

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="running"):
            await vm.start()

    assert vm.status == "started"
    vm._start_interface_monitor.assert_called_once()


@pytest.mark.asyncio
async def test_restart(vm):

    with asyncio_patch("gns3server.compute.docker.Docker.query") as mock:
        await vm.restart()
    mock.assert_called_with("POST", "containers/e90e34656842/restart")
    vm._stop_interface_monitor.assert_called_once()
    vm._start_interface_monitor.assert_called_once()


@pytest.mark.asyncio
async def test_read_interface_statuses(vm):

    reader = MagicMock()
    reader.readline = AsyncMock(
        side_effect=[
            b"eth0=0x1003\r\n",
            b"eth0=0x1003\r\n",  # duplicate must not emit again
            b"eth0=0x1002\r\n",
            b"unknown=0x1003\r\n",
            b"eth0=invalid\r\n",
            b"",
        ]
    )
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._read_interface_statuses(vm, reader)

    assert emit.call_args_list == [
        call(
            "node.interface_status",
            {
                "project_id": vm.project.id,
                "node_id": vm.id,
                "adapter_number": 0,
                "port_number": 0,
                "status": "started",
            },
        ),
        call(
            "node.interface_status",
            {
                "project_id": vm.project.id,
                "node_id": vm.id,
                "adapter_number": 0,
                "port_number": 0,
                "status": "stopped",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_read_interface_statuses_periodically_resynchronizes(vm):

    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b"eth0=0x1003\n", b"eth0=0x1003\n", b""])
    vm._INTERFACE_STATUS_RESYNC_INTERVAL = 0
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._read_interface_statuses(vm, reader)

    assert emit.call_count == 2


@pytest.mark.asyncio
async def test_start_interface_monitor(vm, manager):

    reader = MagicMock()
    reader.readuntil = AsyncMock(return_value=b"HTTP/1.1 101 UPGRADED\r\n\r\n")
    reader.readline = AsyncMock(return_value=b"")
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    manager._api_version = "1.24"

    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value={"Id": "monitor-exec"}) as query:
        with asyncio_patch("asyncio.open_unix_connection", return_value=(reader, writer)):
            await DockerVM._start_interface_monitor(vm)
            await asyncio.sleep(0)

    request = query.call_args
    assert request.args[:2] == ("POST", "containers/e90e34656842/exec")
    assert request.kwargs["data"]["Cmd"][-1] == "eth0"
    assert vm._interface_monitor_writer is None
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_start_interface_monitor_is_idempotent(vm):

    vm._interface_monitor_task = MagicMock()
    vm._interface_monitor_task.done.return_value = False

    with asyncio_patch("gns3server.compute.docker.Docker.query") as query:
        await DockerVM._start_interface_monitor(vm)

    query.assert_not_called()
    vm._stop_interface_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_start_interface_monitor_failure_does_not_fail_node(vm, manager):

    reader = MagicMock()
    reader.readuntil = AsyncMock(return_value=b"HTTP/1.1 500 Internal Server Error\r\n\r\n")
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    manager._api_version = "1.24"

    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value={"Id": "monitor-exec"}):
        with asyncio_patch("asyncio.open_unix_connection", return_value=(reader, writer)):
            await DockerVM._start_interface_monitor(vm)

    assert vm._interface_monitor_task is None
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_start_interface_monitor_rejects_malformed_exec_response(vm):

    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=None):
        with asyncio_patch("asyncio.open_unix_connection") as open_connection:
            await DockerVM._start_interface_monitor(vm)

    open_connection.assert_not_called()
    assert vm._interface_monitor_task is None


@pytest.mark.asyncio
async def test_read_interface_statuses_eof_warns_when_started(vm, caplog):

    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b"eth0=0x1003\r\n", b""])
    vm.status = "started"
    with caplog.at_level("WARNING"):
        await DockerVM._read_interface_statuses(vm, reader)

    assert any("interface monitor" in message and "lost" in message for message in caplog.messages)


@pytest.mark.asyncio
async def test_read_interface_statuses_eof_is_silent_when_not_started(vm, caplog):

    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b"eth0=0x1003\r\n", b""])
    vm.status = "stopped"
    with caplog.at_level("WARNING"):
        await DockerVM._read_interface_statuses(vm, reader)

    assert not caplog.messages


@pytest.mark.asyncio
async def test_read_interface_statuses_cancellation_does_not_warn(vm, caplog):

    reader = MagicMock()
    reader.readline = AsyncMock(side_effect=[b"eth0=0x1003\r\n", asyncio.CancelledError])
    vm.status = "started"
    with caplog.at_level("WARNING"):
        with pytest.raises(asyncio.CancelledError):
            await DockerVM._read_interface_statuses(vm, reader)

    assert not caplog.messages


def die_event(exit_code="7", container_id="e90e34656842", timeNano=2000):

    return {
        "Type": "container",
        "Action": "die",
        "Actor": {
            "ID": container_id,
            "Attributes": {"exitCode": exit_code, "image": "ubuntu:latest", "name": "test"},
        },
        "timeNano": timeNano,
        "time": timeNano // 10**9,
    }


@pytest.mark.asyncio
async def test_converge_on_die_stops_node_and_reports_exit_code(vm):

    vm.status = "started"
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._converge_on_container_death(vm, die_event())

    vm.stop.assert_called_once()
    emit.assert_called_once_with(
        "log.error",
        {"message": "Docker container 'test' has exited unexpectedly, exit code 7"},
    )


@pytest.mark.asyncio
async def test_converge_on_clean_die_stops_node_without_log_error(vm):

    vm.status = "started"
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._converge_on_container_death(vm, die_event(exit_code="0"))

    vm.stop.assert_called_once()
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_converge_on_destroy_stops_node(vm):

    vm.status = "started"
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    event = die_event()
    event["Action"] = "destroy"
    del event["Actor"]["Attributes"]["exitCode"]
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._converge_on_container_death(vm, event)

    vm.stop.assert_called_once()
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_converge_skips_node_already_stopped(vm):

    vm.status = "stopped"
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._converge_on_container_death(vm, die_event())

    vm.stop.assert_not_called()
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_converge_skips_when_closing(vm):

    vm.status = "started"
    vm._closing = True
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    await DockerVM._converge_on_container_death(vm, die_event())

    vm.stop.assert_not_called()


@pytest.mark.asyncio
async def test_converge_skips_container_of_previous_generation(vm):

    vm.status = "started"
    vm._container_running_since_ns = 1000
    vm.stop = AsyncioMagicMock()
    await DockerVM._converge_on_container_death(vm, die_event(container_id="aaaa56789012"))

    vm.stop.assert_not_called()


@pytest.mark.asyncio
async def test_converge_skips_stale_die_of_previous_run(vm):

    vm.status = "started"
    vm._container_running_since_ns = 5000
    vm.stop = AsyncioMagicMock()
    with patch.object(vm.project, "emit") as emit:
        await DockerVM._converge_on_container_death(vm, die_event(timeNano=4000))

    vm.stop.assert_not_called()
    emit.assert_not_called()


@pytest.mark.asyncio
async def test_stop(vm):

    mock = MagicMock()
    vm._ubridge_hypervisor = mock
    vm._ubridge_hypervisor.is_running.return_value = True
    vm._fix_permissions = MagicMock()

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="running"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            vm._permissions_fixed = False
            await vm.stop()
            mock_query.assert_called_with("POST", "containers/e90e34656842/kill")
    assert mock.stop.called
    assert vm._ubridge_hypervisor is None
    assert vm._fix_permissions.called
    assert vm._stop_interface_monitor.called


@pytest.mark.asyncio
async def test_stop_paused_container(vm):

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="paused"):
        with asyncio_patch("gns3server.compute.docker.DockerVM.unpause") as mock_unpause:
            with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
                await vm.stop()
                mock_query.assert_called_with("POST", "containers/e90e34656842/kill")
                assert mock_unpause.called


@pytest.mark.asyncio
async def test_update(vm):

    response = {"Id": "e90e34656806", "Warnings": []}

    original_console = vm.console
    original_aux = vm.aux

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
            with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock_query:
                await vm.update()

    mock_query.assert_any_call("DELETE", "containers/e90e34656842", params={"force": 1, "v": 1})
    mock_query.assert_any_call(
        "POST",
        f"containers/create?name={vm.docker_name}",
        data={
            "Tty": True,
            "OpenStdin": True,
            "StdinOnce": False,
            "HostConfig": {
                "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                "Mounts": [
                    {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                    {
                        "Type": "bind",
                        "Source": os.path.join(vm.working_dir, "etc", "network"),
                        "Target": "/etc/network",
                    },
                ],
                "Privileged": False,
                "Memory": 0,
                "NanoCpus": 0,
                "UsernsMode": "host",
            },
            "Volumes": {},
            "NetworkDisabled": True,
            "Hostname": "test",
            "Image": "ubuntu:latest",
            "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
            "Entrypoint": ["/gns3/init.sh"],
            "Cmd": ["/bin/sh"],
        },
    )
    assert vm.console == original_console
    assert vm.aux == original_aux


@pytest.mark.asyncio
async def test_update_vnc(vm):

    response = {"Id": "e90e34656806", "Warnings": []}

    vm._console_type = "vnc"
    vm._console = 5900
    vm._display = "display"
    original_console = vm.console
    original_aux = vm.aux

    with asyncio_patch("gns3server.compute.docker.DockerVM._start_vnc"):
        with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
            with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
                with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
                    await vm.update()

    assert vm.console == original_console
    assert vm.aux == original_aux


@pytest.mark.asyncio
async def test_update_running(vm):

    response = {"Id": "e90e34656806", "Warnings": []}

    original_console = vm.console
    vm.start = MagicMock()

    with asyncio_patch(
        "gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]
    ) as mock_list_images:
        with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="running"):
            with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock_query:
                await vm.update()

    mock_query.assert_any_call("DELETE", "containers/e90e34656842", params={"force": 1, "v": 1})
    mock_query.assert_any_call(
        "POST",
        f"containers/create?name={vm.docker_name}",
        data={
            "Tty": True,
            "OpenStdin": True,
            "StdinOnce": False,
            "HostConfig": {
                "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                "Mounts": [
                    {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                    {
                        "Type": "bind",
                        "Source": os.path.join(vm.working_dir, "etc", "network"),
                        "Target": "/etc/network",
                    },
                ],
                "Privileged": False,
                "Memory": 0,
                "NanoCpus": 0,
                "UsernsMode": "host",
            },
            "Volumes": {},
            "NetworkDisabled": True,
            "Hostname": "test",
            "Image": "ubuntu:latest",
            "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
            "Entrypoint": ["/gns3/init.sh"],
            "Cmd": ["/bin/sh"],
        },
    )

    assert vm.console == original_console
    assert vm.start.called


@pytest.mark.asyncio
async def test_delete(vm):

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            await vm.delete()
        mock_query.assert_called_with("DELETE", "containers/e90e34656842", params={"force": 1, "v": 1})


@pytest.mark.asyncio
async def test_close(vm, port_manager):

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    await vm.adapter_add_nio_binding(0, nio)

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            await vm.close()
        mock_query.assert_called_with("DELETE", "containers/e90e34656842", params={"force": 1, "v": 1})

    assert vm._closed is True
    assert "4242" not in port_manager.udp_ports


@pytest.mark.asyncio
async def test_close_vnc(vm):

    vm._console_type = "vnc"
    vm._vnc_process = MagicMock()

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            await vm.close()
        mock_query.assert_called_with("DELETE", "containers/e90e34656842", params={"force": 1, "v": 1})

    assert vm._closed is True
    assert vm._vnc_process.terminate.called


@pytest.mark.asyncio
async def test_get_namespace(vm):

    response = {"State": {"Pid": 42}}
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock_query:
        assert await vm._get_namespace() == 42
    mock_query.assert_called_with("GET", "containers/e90e34656842/json")


@pytest.mark.asyncio
async def test_add_ubridge_connection(vm):

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    nio.start_packet_capture("/tmp/capture.pcap")
    vm._ubridge_hypervisor = MagicMock()
    vm._namespace = 42
    await vm._add_ubridge_connection(nio, 0)

    host_ifc, guest_ifc = vm._veth_names(0, 0)
    calls = [
        call.send(f'docker create_veth "{host_ifc}" "{guest_ifc}"'),
        call.send(f'link set "{host_ifc}" down'),
        call.send(f"docker move_to_ns {guest_ifc} 42 eth0"),
        call.send("bridge create bridge0"),
        call.send(f'bridge add_nio_ethernet bridge0 "{host_ifc}"'),
        call.send("bridge add_nio_udp bridge0 4242 127.0.0.1 4343"),
        call.send('bridge start_capture bridge0 "/tmp/capture.pcap"'),
        call.send("bridge start bridge0"),
        call.send(f'link set "{host_ifc}" up'),
    ]
    assert "bridge0" in vm._bridges
    # We need to check any_order otherwise mock is confused by asyncio
    vm._ubridge_hypervisor.assert_has_calls(calls, any_order=True)


@pytest.mark.asyncio
async def test_add_ubridge_connections_with_base_mac_address(vm):

    vm._ubridge_hypervisor = MagicMock()
    vm._namespace = 42
    vm.adapters = 2
    vm.mac_address = "02:42:42:42:42:00"

    nio_params = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}

    nio = vm.manager.create_nio(nio_params)
    await vm._add_ubridge_connection(nio, 0)

    nio = vm.manager.create_nio(nio_params)
    await vm._add_ubridge_connection(nio, 1)

    _, guest0 = vm._veth_names(0, 0)
    _, guest1 = vm._veth_names(1, 0)
    calls = [
        call.send("bridge create bridge0"),
        call.send("bridge create bridge1"),
        call.send(f"docker set_mac_addr {guest0} 02:42:42:42:42:00"),
        call.send(f"docker set_mac_addr {guest1} 02:42:42:42:42:01"),
    ]

    # We need to check any_order otherwise mock is confused by asyncio
    vm._ubridge_hypervisor.assert_has_calls(calls, any_order=True)


@pytest.mark.asyncio
async def test_add_ubridge_connection_none_nio(vm):

    nio = None
    vm._ubridge_hypervisor = MagicMock()
    vm._namespace = 42

    await vm._add_ubridge_connection(nio, 0)

    host_ifc, guest_ifc = vm._veth_names(0, 0)
    calls = [
        call.send(f'docker create_veth "{host_ifc}" "{guest_ifc}"'),
        call.send(f'link set "{host_ifc}" down'),
        call.send(f"docker move_to_ns {guest_ifc} 42 eth0"),
    ]
    # unconnected adapter: interface exists (carrier off), no relay bridge
    assert "bridge0" not in vm._bridges
    # We need to check any_order ortherwise mock is confused by asyncio
    vm._ubridge_hypervisor.assert_has_calls(calls, any_order=True)


@pytest.mark.asyncio
async def test_set_adapter_carrier(vm):

    vm._ubridge_send = AsyncioMagicMock()

    await vm._set_adapter_carrier(2, True)
    await vm._set_adapter_carrier(2, False)

    vm._ubridge_send.assert_has_calls(
        [
            call("bridge set_nio_tap_carrier bridge2 on"),
            call("bridge set_nio_tap_carrier bridge2 off"),
        ]
    )


@pytest.mark.asyncio
async def test_add_ubridge_connection_invalid_adapter_number(vm):

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    with pytest.raises(DockerError):
        await vm._add_ubridge_connection(nio, 12)


@pytest.mark.asyncio
async def test_adapter_add_nio_binding_1(vm):

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    await vm.adapter_add_nio_binding(0, nio)
    assert vm._ethernet_adapters[0].get_nio(0) == nio


@pytest.mark.asyncio
async def test_adapter_add_nio_binding_refuses_an_occupied_port(vm):
    """
    The compute-side backstop of the controller's duplicate-port guard: a
    second NIO for a port that already carries one is refused instead of
    silently overwriting the binding the first link's teardown still needs.
    """

    first = vm.manager.create_nio({"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"})
    await vm.adapter_add_nio_binding(0, first)

    second = vm.manager.create_nio({"type": "nio_udp", "lport": 4244, "rport": 4345, "rhost": "127.0.0.1"})
    with pytest.raises(DockerError, match="already has a link"):
        await vm.adapter_add_nio_binding(0, second)

    assert vm._ethernet_adapters[0].get_nio(0) is first


@pytest.mark.asyncio
async def test_adapter_add_nio_binding_sets_carrier(vm):

    nio = vm.manager.create_nio({"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"})
    vm.status = "started"
    vm._ubridge_hypervisor = MagicMock()
    vm._connect_nio = AsyncioMagicMock()
    vm._set_adapter_carrier = AsyncioMagicMock()

    await vm.adapter_add_nio_binding(0, nio)

    vm._set_adapter_carrier.assert_called_once_with(0, True, 0)


@pytest.mark.asyncio
async def test_adapter_udpate_nio_binding_bridge_not_started(vm):

    vm._ubridge_apply_filters = AsyncioMagicMock()
    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="running"):
        await vm.adapter_add_nio_binding(0, nio)
        await vm.adapter_update_nio_binding(0, nio)
    assert vm._ubridge_apply_filters.called is False


@pytest.mark.asyncio
async def test_adapter_update_nio_binding_sets_suspended_carrier(vm):

    nio = vm.manager.create_nio({"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"})
    nio.suspend = True
    vm.status = "started"
    vm._ubridge_hypervisor = MagicMock()
    vm._bridges.add("bridge0")
    vm._ubridge_apply_filters = AsyncioMagicMock()
    vm._set_adapter_carrier = AsyncioMagicMock()

    await vm.adapter_update_nio_binding(0, nio)

    vm._set_adapter_carrier.assert_called_once_with(0, False, 0)


@pytest.mark.asyncio
async def test_adapter_add_nio_binding_invalid_adapter(vm):

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    with pytest.raises(DockerError):
        await vm.adapter_add_nio_binding(12, nio)


@pytest.mark.asyncio
async def test_adapter_remove_nio_binding(vm):

    vm.ubridge = MagicMock()
    vm.ubridge.is_running.return_value = True

    nio = {"type": "nio_udp", "lport": 4242, "rport": 4343, "rhost": "127.0.0.1"}
    nio = vm.manager.create_nio(nio)
    await vm.adapter_add_nio_binding(0, nio)
    vm.status = "started"

    with asyncio_patch("gns3server.compute.docker.DockerVM._ubridge_send") as delete_ubridge_mock:
        await vm.adapter_remove_nio_binding(0)
        assert vm._ethernet_adapters[0].get_nio(0) is None
        delete_ubridge_mock.assert_any_call("bridge stop bridge0")
        delete_ubridge_mock.assert_any_call("bridge remove_nio_udp bridge0 4242 127.0.0.1 4343")
        delete_ubridge_mock.assert_any_call("bridge set_nio_tap_carrier bridge0 off")


@pytest.mark.asyncio
async def test_adapter_remove_nio_binding_invalid_adapter(vm):

    with pytest.raises(DockerError):
        await vm.adapter_remove_nio_binding(12)


@pytest.mark.asyncio
async def test_start_capture(vm, tmpdir, manager, free_console_port):

    output_file = str(tmpdir / "test.pcap")
    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, nio)
    await vm.start_capture(0, output_file)
    assert vm._ethernet_adapters[0].get_nio(0).capturing


@pytest.mark.asyncio
async def test_stop_capture(vm, tmpdir, manager, free_console_port):

    output_file = str(tmpdir / "test.pcap")
    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, nio)
    await vm.start_capture(0, output_file)
    assert vm._ethernet_adapters[0].get_nio(0).capturing
    await vm.stop_capture(0)
    assert vm._ethernet_adapters[0].get_nio(0).capturing is False


@pytest.mark.asyncio
async def test_get_log(vm):

    async def read():
        return b"Hello\nWorld"

    mock_query = MagicMock()
    mock_query.read = read

    with asyncio_patch("gns3server.compute.docker.Docker.http_query", return_value=mock_query) as mock:
        await vm._get_log()
        mock.assert_called_with("GET", "containers/e90e34656842/logs", params={"stderr": 1, "stdout": 1}, data={})


@pytest.mark.asyncio
async def test_get_image_information(compute_project, manager):

    response = {}
    with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
        vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu")
        await vm._get_image_information()
        mock.assert_called_with("GET", "images/ubuntu:latest/json")


@pytest.mark.asyncio
async def test_mount_binds(vm):

    image_infos = {"Config": {"Volumes": {"/test/experimental": {}}}}

    dst = os.path.join(vm.working_dir, "test/experimental")
    assert vm._mount_binds(image_infos) == [
        {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
        {
            "Type": "bind",
            "Source": os.path.join(vm.working_dir, "etc", "network"),
            "Target": "/etc/network",
        },
        {"Type": "bind", "Source": dst, "Target": "/test/experimental"},
    ]

    assert vm._volumes == ["/etc/network", "/test/experimental"]
    assert os.path.exists(dst)


@pytest.mark.asyncio
async def test_start_vnc(vm):

    vm.console_resolution = "1280x1024"
    with patch("shutil.which", return_value="/bin/Xtigervnc"):
        with asyncio_patch("gns3server.compute.docker.docker_vm.wait_for_file_creation") as mock_wait:
            with asyncio_patch("asyncio.create_subprocess_exec") as mock_exec:
                await vm._start_vnc()
    assert vm._display is not None
    assert mock_exec.call_args[0] == (
        "/bin/Xtigervnc",
        "-extension",
        "MIT-SHM",
        "-geometry",
        vm.console_resolution,
        "-depth",
        "16",
        "-interface",
        "127.0.0.1",
        "-rfbport",
        str(vm.console),
        "-AlwaysShared",
        "-SecurityTypes",
        "None",
        "-desktop",
        "test",
        f":{vm._display}",
    )
    mock_wait.assert_called_with(f"/tmp/.X11-unix/X{vm._display}")


@pytest.mark.asyncio
async def test_start_vnc_missing(vm):

    with patch("shutil.which", return_value=None):
        with pytest.raises(DockerError):
            await vm._start_vnc()


@pytest.mark.asyncio
async def test_start_vnc_concurrent_nodes_get_distinct_displays(compute_project, manager, monkeypatch):
    """
    Nodes are created in parallel when a project is opened: the X socket of the
    first node does not exist yet when the second node picks its display.
    """

    monkeypatch.setattr(DockerVM, "_reserved_displays", set())
    vms = [DockerVM(f"PC{i}", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest") for i in range(3)]

    async def wait_for_socket(path):
        await asyncio.sleep(0)  # let the other nodes run, like Xvnc starting

    with patch("shutil.which", return_value="/bin/Xtigervnc"), patch("os.path.exists", return_value=False):
        with (
            asyncio_patch("gns3server.compute.docker.docker_vm.wait_for_file_creation", side_effect=wait_for_socket),
            patch("psutil.pid_exists", return_value=False),
        ):
            with asyncio_patch("asyncio.create_subprocess_exec"):
                with patch("gns3server.compute.docker.docker_vm.monitor_process"):
                    await asyncio.gather(*(vm._start_vnc() for vm in vms))

    assert sorted(vm._display for vm in vms) == [100, 101, 102]


def test_get_free_display_port_skips_live_lock(vm, monkeypatch):

    monkeypatch.setattr(DockerVM, "_reserved_displays", set())

    def fake_open(path, *args, **kwargs):
        if path == "/tmp/.X100-lock":
            return mock_open(read_data=f"{os.getpid():>10}\n")()
        raise FileNotFoundError(path)

    with patch("os.path.exists", return_value=False), patch("builtins.open", side_effect=fake_open):
        assert vm._get_free_display_port() == 101


def test_get_free_display_port_ignores_stale_lock(vm, monkeypatch):

    monkeypatch.setattr(DockerVM, "_reserved_displays", set())
    with patch("os.path.exists", return_value=False):
        with patch("builtins.open", mock_open(read_data="     99999\n")):
            with patch("psutil.pid_exists", return_value=False):
                assert vm._get_free_display_port() == 100


@pytest.mark.asyncio
async def test_close_vnc_crashed_keeps_other_node_socket(vm, monkeypatch):
    """
    When Xvnc failed, the display may belong to another node: its socket must stay.
    """

    monkeypatch.setattr(DockerVM, "_reserved_displays", {100})
    vm._console_type = "vnc"
    vm._display = 100
    vm._vnc_process = None

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query"):
            with patch("os.remove") as mock_remove:
                await vm.close()

    assert not mock_remove.called
    assert vm._display is None
    assert DockerVM._reserved_displays == set()


@pytest.mark.asyncio
async def test_start_restarts_crashed_vnc_on_same_display(vm):
    """
    The container is bound to the X socket of the display it was created with.
    """

    vm._console_type = "vnc"
    vm._display = 105
    vm._vnc_process = None
    vm._get_container_state = AsyncioMagicMock(return_value="stopped")
    vm._start_ubridge = AsyncioMagicMock()
    vm._get_namespace = AsyncioMagicMock(return_value=42)
    vm._start_console = AsyncioMagicMock()
    vm._add_ubridge_connection = AsyncioMagicMock()

    with patch("shutil.which", return_value="/bin/Xtigervnc"), patch("os.remove") as mock_remove:
        with asyncio_patch("gns3server.compute.docker.docker_vm.wait_for_file_creation") as mock_wait:
            with asyncio_patch("asyncio.create_subprocess_exec") as mock_exec:
                with patch("gns3server.compute.docker.docker_vm.monitor_process"):
                    with patch("gns3server.compute.docker.Docker.install_busybox"):
                        with asyncio_patch("gns3server.compute.docker.Docker.query"):
                            await vm.start()

    assert vm._display == 105
    assert mock_exec.call_args[0][-1] == ":105"
    mock_remove.assert_any_call("/tmp/.X11-unix/X105")
    mock_wait.assert_called_with("/tmp/.X11-unix/X105")


@pytest.mark.asyncio
async def test_start_aux(vm):

    vm.aux_type = "telnet"
    with asyncio_patch("asyncio.subprocess.create_subprocess_exec", return_value=MagicMock()) as mock_exec:
        await vm._start_aux()
        mock_exec.assert_called_with(
            "script",
            "-qfc",
            "docker exec -i -t e90e34656842 /gns3/bin/busybox sh -c 'while true; do TERM=vt100 /gns3/bin/busybox sh; done'",
            "/dev/null",
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )


@pytest.mark.asyncio
async def test_create_network_interfaces(vm):

    vm.adapters = 5
    network_config = vm._create_network_config()
    assert os.path.exists(os.path.join(network_config, "interfaces"))
    assert os.path.exists(os.path.join(network_config, "if-up.d"))

    with open(os.path.join(network_config, "interfaces")) as f:
        content = f.read()
    assert "eth0" in content
    assert "eth4" in content
    assert "eth5" not in content


@pytest.mark.asyncio
async def test_fix_permission(vm):

    vm._volumes = ["/etc"]
    vm._get_container_state = AsyncioMagicMock(return_value="running")
    process = MagicMock()
    process.returncode = 0
    with asyncio_patch("asyncio.subprocess.create_subprocess_exec", return_value=process) as mock_exec:
        await vm._fix_permissions()
    expected = (
        f'([ -f "/etc/.gns3_perms" ] && /gns3/bin/busybox grep "^#" "/etc/.gns3_perms";'
        f'/gns3/bin/busybox find "/etc" -depth -print0'
        f" | /gns3/bin/busybox xargs -0 /gns3/bin/busybox stat -c '%a:%u:%g:%n'"
        f') > "/etc/.gns3_perms"'
        f' && /gns3/bin/busybox chmod -R u+rX "/etc"'
        f' && /gns3/bin/busybox chown {os.getuid()}:{os.getgid()} -R "/etc"'
    )
    mock_exec.assert_called_with(
        "docker",
        "exec",
        "e90e34656842",
        "/gns3/bin/busybox",
        "sh",
        "-c",
        expected,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.wait.called


@pytest.mark.asyncio
async def test_fix_permission_not_running(vm):

    vm._volumes = ["/etc"]
    vm._get_container_state = AsyncioMagicMock(return_value="stopped")
    process = MagicMock()
    process.returncode = 0
    with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_start:
        with asyncio_patch("asyncio.subprocess.create_subprocess_exec", return_value=process) as mock_exec:
            await vm._fix_permissions()
    expected = (
        f'([ -f "/etc/.gns3_perms" ] && /gns3/bin/busybox grep "^#" "/etc/.gns3_perms";'
        f'/gns3/bin/busybox find "/etc" -depth -print0'
        f" | /gns3/bin/busybox xargs -0 /gns3/bin/busybox stat -c '%a:%u:%g:%n'"
        f') > "/etc/.gns3_perms"'
        f' && /gns3/bin/busybox chmod -R u+rX "/etc"'
        f' && /gns3/bin/busybox chown {os.getuid()}:{os.getgid()} -R "/etc"'
    )
    mock_exec.assert_called_with(
        "docker",
        "exec",
        "e90e34656842",
        "/gns3/bin/busybox",
        "sh",
        "-c",
        expected,
        stderr=asyncio.subprocess.PIPE,
    )
    assert mock_start.called
    assert process.wait.called


# ---------------------------------------------------------------------------
# Ownership reclaim for files the container left owned by root
# ---------------------------------------------------------------------------


def _reclaim_proc(returncode=0, stderr=b""):

    process = MagicMock()
    process.communicate = AsyncioMagicMock(return_value=(b"", stderr))
    process.returncode = returncode
    process.kill = MagicMock()
    return process


@pytest.mark.asyncio
async def test_reclaim_skips_clean_directory(vm, tmp_path):

    (tmp_path / "file").write_text("owned by the server user")
    with patch("asyncio.subprocess.create_subprocess_exec") as mock_exec:
        assert await vm._reclaim_directory_ownership(str(tmp_path)) is True
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_reclaim_skips_missing_directory(vm):

    with patch("asyncio.subprocess.create_subprocess_exec") as mock_exec:
        assert await vm._reclaim_directory_ownership("/does/not/exist") is True
    mock_exec.assert_not_called()


def test_directory_has_foreign_files_detects_foreign_owner(vm, tmp_path):

    (tmp_path / "root-owned").write_text("written by the container as root")
    assert vm._directory_has_foreign_files(str(tmp_path)) is False

    # A directory the unprivileged server user cannot own: pretend every
    # stat reports another uid (the walk only uses scandir for recursion).
    with patch("os.stat", return_value=SimpleNamespace(st_uid=os.getuid() + 1)):
        assert vm._directory_has_foreign_files(str(tmp_path)) is True


@pytest.mark.asyncio
async def test_volume_tree_is_foreign_checks_the_root_itself(vm, tmp_path):

    # os.walk yields nothing for a directory it cannot list, and the
    # restrictive root a start-time establish writes is exactly that: the
    # root is checked first, or a foreign tree would look clean.
    directory = tmp_path / "vol"
    directory.mkdir()
    assert await vm._volume_tree_is_foreign(str(directory)) is False

    with patch("os.lstat", return_value=SimpleNamespace(st_uid=os.getuid() + 1)):
        assert await vm._volume_tree_is_foreign(str(directory)) is True


@pytest.mark.asyncio
async def test_volume_tree_is_foreign_detects_foreign_entries(vm, tmp_path):

    directory = tmp_path / "vol"
    directory.mkdir()
    (directory / "root-owned").write_text("written by the container as root")
    with patch("os.stat", return_value=SimpleNamespace(st_uid=os.getuid() + 1)):
        assert await vm._volume_tree_is_foreign(str(directory)) is True


@pytest.mark.asyncio
async def test_volume_tree_is_foreign_missing_directory(vm):

    # nothing on disk to reclaim: the seed creates the tree fresh
    assert await vm._volume_tree_is_foreign("/does/not/exist") is False


@pytest.mark.asyncio
async def test_reclaim_runs_helper_container(vm, tmp_path):

    directory = tmp_path / "node"
    directory.mkdir()
    vm._image_id = "sha256:8731fa5e0f0f"

    with patch.object(vm, "_directory_has_foreign_files", return_value=True):
        with patch.object(vm.manager, "resources_path", return_value="/gns3-share"):
            with patch("asyncio.subprocess.create_subprocess_exec", return_value=_reclaim_proc()) as mock_exec:
                assert await vm._reclaim_directory_ownership(str(directory)) is True

    args, _ = mock_exec.call_args
    assert args[:9] == ("docker", "run", "--rm", "--network", "none", "--pull", "never", "--user", "0:0")
    assert args[args.index("--entrypoint") + 1] == "/gns3/bin/busybox"
    assert "/gns3-share:/gns3:ro" in args
    assert f"{directory}:/target" in args
    # The create-time image ID is used as the helper image (immune to retagging)
    # and sits right before the CMD ("sh -c …").
    assert args[args.index("sh") - 1] == "sha256:8731fa5e0f0f"
    script = args[args.index("-c") + 1]
    assert "chown" in script and f"{os.getuid()}:{os.getgid()}" in script
    assert "chmod -R u+rwX" in script


@pytest.mark.asyncio
async def test_reclaim_fails_when_helper_errors(vm, tmp_path):

    directory = tmp_path / "node"
    directory.mkdir()

    with patch.object(vm, "_directory_has_foreign_files", return_value=True):
        with patch.object(vm.manager, "resources_path", return_value="/gns3-share"):
            with patch(
                "asyncio.subprocess.create_subprocess_exec",
                return_value=_reclaim_proc(returncode=1, stderr=b"chown: failed"),
            ):
                assert await vm._reclaim_directory_ownership(str(directory)) is False


@pytest.mark.asyncio
async def test_close_reclaims_node_directory(vm, port_manager):

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="stopped"):
        with asyncio_patch("gns3server.compute.docker.Docker.query"):
            with patch.object(vm, "_reclaim_directory_ownership", new_callable=AsyncioMagicMock) as mock_reclaim:
                await vm.close()
    mock_reclaim.assert_called_once_with(vm.working_dir)


@pytest.mark.asyncio
async def test_delete_retries_after_reclaim(vm):

    real_rmtree = shutil.rmtree
    calls = 0

    def rmtree_first_fails_then_deletes(directory, onerror=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("permission denied")
        real_rmtree(directory, onerror=onerror)

    with patch.object(vm, "close", new_callable=AsyncioMagicMock):
        with patch.object(
            vm, "_reclaim_directory_ownership", new_callable=AsyncioMagicMock, return_value=True
        ) as mock_reclaim:
            # First rmtree hits the root-owned leftovers, the retry (after
            # the reclaim) succeeds and really deletes the directory.
            with patch(
                "gns3server.compute.base_node.shutil.rmtree", side_effect=rmtree_first_fails_then_deletes
            ) as mock_rmtree:
                await vm.delete()
    assert mock_rmtree.call_count == 2
    mock_reclaim.assert_called_once_with(vm.working_dir)


@pytest.mark.asyncio
async def test_delete_reports_root_files_when_reclaim_fails(vm):

    with patch.object(vm, "close", new_callable=AsyncioMagicMock):
        with patch.object(vm, "_reclaim_directory_ownership", new_callable=AsyncioMagicMock, return_value=False):
            with patch("gns3server.compute.base_node.shutil.rmtree", side_effect=OSError("permission denied")):
                with pytest.raises(ComputeError, match="owned by another user"):
                    await vm.delete()


@pytest.mark.asyncio
async def test_read_console_output_with_binary_mode(vm):

    class InputStreamMock:
        def __init__(self):
            self.sent = False

        async def receive(self):
            if not self.sent:
                self.sent = True
                return MagicMock(type=aiohttp.WSMsgType.BINARY, data=b"test")
            else:
                return MagicMock(type=aiohttp.WSMsgType.CLOSE)

        async def close(self):
            pass

    input_stream = InputStreamMock()
    output_stream = MagicMock()

    with asyncio_patch("gns3server.compute.docker.docker_vm.DockerVM.stop"):
        await vm._read_console_output(input_stream, output_stream)
        output_stream.feed_data.assert_called_once_with(b"test")


@pytest.mark.asyncio
async def test_cpus(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", cpus=0.5)
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 0,
                        "NanoCpus": 500000000,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_memory(compute_project, manager):

    response = {"Id": "e90e34656806", "Warnings": []}
    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu:latest", memory=32)
            await vm.create()
            mock.assert_called_with(
                "POST",
                f"containers/create?name={vm.docker_name}",
                data={
                    "Tty": True,
                    "OpenStdin": True,
                    "StdinOnce": False,
                    "HostConfig": {
                        "CapAdd": ["NET_ADMIN", "SYS_ADMIN"],
                        "Mounts": [
                            {"Type": "bind", "Source": Docker.resources_path(), "Target": "/gns3", "ReadOnly": True},
                            {
                                "Type": "bind",
                                "Source": os.path.join(vm.working_dir, "etc", "network"),
                                "Target": "/etc/network",
                            },
                        ],
                        "Privileged": False,
                        "Memory": 33554432,  # 32MB in bytes
                        "NanoCpus": 0,
                        "UsernsMode": "host",
                    },
                    "Volumes": {},
                    "NetworkDisabled": True,
                    "Hostname": "test",
                    "Image": "ubuntu:latest",
                    "Env": ["container=docker", "GNS3_VOLUMES=/etc/network", "GNS3_MAX_ETHERNET=eth0"],
                    "Entrypoint": ["/gns3/init.sh"],
                    "Cmd": ["/bin/sh"],
                },
            )
        assert vm._cid == "e90e34656806"


@pytest.mark.asyncio
async def test_stop_exited_container_no_stop_query(vm):

    vm._ubridge_hypervisor = None
    vm._fix_permissions = MagicMock()

    with asyncio_patch("gns3server.compute.docker.DockerVM._get_container_state", return_value="exited"):
        with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
            vm._permissions_fixed = False
            await vm.stop()
            assert not any(call.args[:2] == ("POST", "containers/e90e34656842/kill") for call in mock_query.mock_calls)
    assert vm.status == "stopped"


@pytest.mark.asyncio
async def test_create_dedups_overlapping_mount_targets(compute_project, manager):
    """
    GNS3_MASK_UDEV overlapping a GNS3_MASK_SYSTEMD entry (or a unit named
    twice) must not produce duplicate bind targets — Docker rejects the
    create outright with "Duplicate mount point".
    """

    environment = "GNS3_MASK_UDEV=1\nGNS3_MASK_SYSTEMD=systemd-udevd.service,foo.service,foo.service"
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = DockerVM("test", str(uuid.uuid4()), compute_project, manager, "ubuntu", environment=environment)
            await vm.create()
            mounts = mock.call_args[1]["data"]["HostConfig"]["Mounts"]
            targets = [m["Target"] for m in mounts]
            assert len(targets) == len(set(targets)), "duplicate bind targets in Mounts"
            # the overlapping unit is present (masked) exactly once
            assert targets.count("/etc/systemd/system/systemd-udevd.service") == 1
            assert targets.count("/etc/systemd/system/foo.service") == 1


@pytest.mark.asyncio
async def test_create_env_trailing_comma_still_parsed(compute_project, manager):
    """
    A trailing comma (environment composed from comma-separated lists) must
    not silently disable the knobs — the base parser strips it like the
    vendor parser does. GNS3_SHM_SIZE is vendor-class-only, so the plumbing
    runs on a vendor node.
    """

    environment = "GNS3_MASK_UDEV=1,\nGNS3_SHM_SIZE=256,"
    response = {
        "Id": "e90e34656806",
        "Warnings": [],
        "Config": {"Entrypoint": None, "Cmd": [], "Volumes": None},
    }

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response) as mock:
            vm = VendorDockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu:latest",
                console_type="docker_exec",
                environment=environment,
            )
            await vm.create()
            host_config = mock.call_args[1]["data"]["HostConfig"]
            assert host_config["ShmSize"] == 256 * 1024 * 1024
            masked = {m["Target"] for m in host_config["Mounts"] if m.get("Source") == "/dev/null"}
            assert "/etc/systemd/system/systemd-udevd.service" in masked


@pytest.mark.asyncio
async def test_create_with_extra_configs_directory_target_rejected(compute_project, manager):
    """
    Directory-form targets ('/', '/etc/', '///') would make the content write
    fail with IsADirectoryError (a raw 500) — they must be rejected as
    DockerError at create time.
    """

    response = {"Id": "e90e34656806", "Warnings": []}
    for bad in ("/", "/etc/", "///"):
        with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
            with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
                vm = DockerVM(
                    "test",
                    str(uuid.uuid4()),
                    compute_project,
                    manager,
                    "ubuntu",
                    extra_configs=[{"target": bad, "content": "x"}],
                )
                with pytest.raises(DockerError):
                    await vm.create()


def test_extra_config_schema_rejects_bad_targets():
    """
    The pydantic model rejects bad targets at template-save time (a 422)
    instead of at node-create time (after a potentially multi-GB image pull).
    """

    from pydantic import ValidationError

    from gns3server.schemas.common import ExtraConfig

    for bad in ("relative/path", "/has/../dots", "/", "/etc/", "no-leading-slash"):
        with pytest.raises(ValidationError):
            ExtraConfig(target=bad, content="x")
    ok = ExtraConfig(target="/firstboot.cfg", content="x")
    assert ok.target == "/firstboot.cfg"


@pytest.mark.asyncio
async def test_create_warns_when_extra_config_under_volume(compute_project, manager, caplog):
    """
    An extra_configs target beneath a persisted volume is covered by the
    volume bind at start — the injection would silently not take effect, so
    warn at create time.
    """

    import logging

    extra_configs = [{"target": "/xr-storage/config/foo.cfg", "content": "x"}]
    response = {"Id": "e90e34656806", "Warnings": []}

    with asyncio_patch("gns3server.compute.docker.Docker.list_images", return_value=[{"image": "ubuntu"}]):
        with asyncio_patch("gns3server.compute.docker.Docker.query", return_value=response):
            vm = DockerVM(
                "test",
                str(uuid.uuid4()),
                compute_project,
                manager,
                "ubuntu",
                extra_configs=extra_configs,
                extra_volumes=["/xr-storage"],
            )
            with caplog.at_level(logging.WARNING, logger="gns3server.compute.docker.docker_vm"):
                await vm.create()

    assert any("shadowed by persisted volume" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_aux_console_denied_on_privileged_container(vm):
    # a privileged container is host-root equivalent and the aux shell bypasses
    # the image's own authentication: denied unless the operator opts in
    vm.privileged = True
    vm.aux_type = "telnet"
    vm.manager.install_resources = AsyncioMagicMock()
    vm._get_container_state = AsyncioMagicMock(return_value="stopped")
    vm._start_ubridge = AsyncioMagicMock()
    vm._add_ubridge_connection = AsyncioMagicMock()
    vm._start_console = AsyncioMagicMock()

    with asyncio_patch("gns3server.compute.docker.Docker.query") as mock_query:
        with pytest.raises(DockerError, match="privileged containers"):
            await vm.start()

    # denied before the container is started: nothing is left running behind
    # the failed start, and enabling the setting afterwards makes the next
    # start a full one (the running-state fast path never starts aux)
    mock_query.assert_not_called()
    assert vm.status != "started"


@pytest.mark.asyncio
async def test_aux_console_allowed_on_privileged_container_when_config_enabled(vm, manager, free_console_port):
    vm.privileged = True
    vm.aux_type = "telnet"
    vm.adapters = 1
    Config.instance().settings.Docker.allow_aux_console_on_privileged_containers = True
    vm._start_aux = AsyncioMagicMock()
    vm.manager.install_resources = AsyncioMagicMock()
    vm._get_container_state = AsyncioMagicMock(return_value="stopped")
    vm._start_ubridge = AsyncioMagicMock()
    vm._get_namespace = AsyncioMagicMock(return_value=42)
    vm._add_ubridge_connection = AsyncioMagicMock()
    vm._start_console = AsyncioMagicMock()

    nio = manager.create_nio(
        {"type": "nio_udp", "lport": free_console_port, "rport": free_console_port, "rhost": "127.0.0.1"}
    )
    await vm.adapter_add_nio_binding(0, nio)

    with patch("gns3server.compute.docker.Docker.install_busybox"):
        with asyncio_patch("gns3server.compute.docker.Docker.query"):
            await vm.start()

    assert vm._start_aux.called
    assert vm.status == "started"


@pytest.mark.asyncio
async def test_aux_console_allowed_on_regular_container(vm):
    # ordinary images run on the auto tier (mount(2) blocked by seccomp): not
    # host-root equivalent, no gate
    assert vm.effective_privileged is False
    vm.aux_type = "telnet"
    process = MagicMock()
    with (
        patch("asyncio.subprocess.create_subprocess_exec", new=AsyncMock(return_value=process)),
        patch("gns3server.compute.docker.docker_vm.AsyncioTelnetServer") as telnet_server_cls,
    ):
        telnet_server_cls.return_value.start = AsyncMock(return_value=MagicMock())
        await vm._start_aux()
    telnet_server_cls.return_value.start.assert_awaited_once()
