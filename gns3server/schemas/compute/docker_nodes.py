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

from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from ..common import AuxType, ConsoleType, CustomAdapter, ExtraConfig, NodeStatus, validate_extra_hosts
from ..update import PartialUpdateModel


class DockerBase(BaseModel):
    """
    Common Docker node properties.
    """

    @field_validator("start_command", "environment", "extra_hosts", "startup_config_content", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value):
        # Web clients serialize empty form fields as "" while unset values are
        # stored as None on the node: normalize before the update diff runs,
        # otherwise every full PUT would see a phantom change and recreate
        # the container for nothing.
        return value or None

    @field_validator("console_http_path", mode="before")
    @classmethod
    def _empty_string_to_root_path(cls, value):
        # the canonical "no path" value is "/" (the creation default)
        return value or "/"

    name: Optional[str] = None
    image: Optional[str] = Field(None, description="Docker image name")
    node_id: Optional[UUID] = None
    console: Optional[int] = Field(None, gt=0, le=65535, description="Console TCP port")
    console_type: Optional[ConsoleType] = Field(None, description="Console type")
    console_resolution: Optional[str] = Field(None, pattern="^[0-9]+x[0-9]+$", description="Console resolution for VNC")
    console_http_port: Optional[int] = Field(None, description="Internal port in the container for the HTTP server")
    console_http_path: Optional[str] = Field(None, description="Path of the web interface")
    aux: Optional[int] = Field(None, gt=0, le=65535, description="Auxiliary TCP port")
    aux_type: Optional[AuxType] = Field(None, description="Auxiliary console type")
    usage: Optional[str] = Field(None, description="How to use the Docker container")
    start_command: Optional[str] = Field(None, description="Docker CMD entry")
    adapters: Optional[int] = Field(None, ge=0, le=99, description="Number of adapters")
    mac_address: Optional[str] = Field(
        None, description="Base MAC address", pattern="^([0-9a-fA-F]{2}[:]){5}([0-9a-fA-F]{2})$"
    )
    environment: Optional[str] = Field(None, description="Docker environment variables")
    extra_hosts: Optional[str] = Field(None, description="Docker extra hosts (added to /etc/hosts)")
    extra_volumes: Optional[List[str]] = Field(
        None,
        description="Additional directories to make persistent. An entry of the form host:container:rw or host:container:ro with both paths absolute binds a host path into the container (the mount mode is mandatory: bare host:container entries and paths containing ':' are refused)",
    )
    extra_configs: Optional[List[ExtraConfig]] = Field(
        None, description="Configuration files injected into the container (bind-mounted read-only)"
    )
    startup_config_content: Optional[str] = Field(
        None, description="Startup-config content (IOL runner images: materialized into the node's NVRAM at start)"
    )
    memory: Optional[int] = Field(None, ge=0, description="Maximum amount of memory the container can use in MB")
    cpus: Optional[float] = Field(None, ge=0, description="Maximum amount of CPU resources the container can use")
    privileged: Optional[bool] = Field(
        None,
        description="Run the container in privileged mode. True grants all capabilities (host-root equivalent); unset (the default) runs on the auto tier with NET_ADMIN and SYS_ADMIN (mount(2) blocked by the default seccomp profile); false is the strict NET_ADMIN-only tier (no SYS_ADMIN, so images that need it to boot cannot run)",
    )
    custom_adapters: Optional[List[CustomAdapter]] = Field(None, description="Custom adapters")


class DockerCreate(DockerBase):
    """
    Properties to create a Docker node.
    """

    @field_validator("extra_hosts")
    @classmethod
    def _validate_extra_hosts(cls, value):
        return validate_extra_hosts(value)

    name: str
    image: str = Field(..., description="Docker image name")
    application_id: Optional[int] = Field(
        None, ge=1, le=1022, description="IOL application ID for iol-runner images (allocated by the controller)"
    )
    image_digest: Optional[str] = Field(
        None,
        pattern=r"^sha256:[a-f0-9]{64}$",
        description="Image id the controller expects for 'image' (sha256:<hex>, resolved from the Docker "
        "daemon on the controller host). When set and the compute holds a different image "
        "under the same tag, the image is reported as missing so the controller re-syncs it",
    )


class DockerUpdate(PartialUpdateModel, DockerBase):
    """
    Properties to update a Docker node.
    """

    @field_validator("extra_hosts")
    @classmethod
    def _validate_extra_hosts(cls, value):
        return validate_extra_hosts(value)

    update_excluded_fields = ("node_id",)

    name: Optional[str] = None
    image: Optional[str] = Field(None, description="Docker image name")


class Docker(DockerBase):
    name: str
    image: str = Field(..., description="Docker image name")
    container_id: str = Field(
        ..., min_length=12, max_length=64, pattern="^[a-f0-9]+$", description="Docker container ID (read only)"
    )
    project_id: UUID = Field(..., description="Project ID")
    node_directory: str = Field(..., description="Path to the node working directory (read only)")
    status: NodeStatus = Field(..., description="Container status (read only)")
