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

from pydantic import Field, field_validator

from ...common import AuxType, ConsoleType, CustomAdapter, ExtraConfig, validate_extra_hosts
from ...update import PartialUpdateModel
from . import Category, TemplateBase


class DockerTemplateBase(TemplateBase):
    @field_validator("extra_hosts")
    @classmethod
    def _validate_extra_hosts(cls, value):
        return validate_extra_hosts(value)

    category: Optional[Category] = Category.guest
    default_name_format: Optional[str] = "{name}-{0}"
    symbol: Optional[str] = ":/symbols/docker.svg"
    image: Optional[str] = Field(None, description="Docker image name")
    adapters: Optional[int] = Field(1, ge=0, le=100, description="Number of adapters")
    mac_address: Optional[str] = Field(
        "", description="Base MAC address", pattern="^([0-9a-fA-F]{2}[:]){5}([0-9a-fA-F]{2})$|^$"
    )
    start_command: Optional[str] = Field("", description="Docker CMD entry")
    environment: Optional[str] = Field("", description="Docker environment variables")
    console_type: Optional[ConsoleType] = Field(ConsoleType.telnet, description="Console type")
    aux_type: Optional[AuxType] = Field(AuxType.none, description="Auxiliary console type")
    console_auto_start: Optional[bool] = Field(
        False, description="Automatically start the console when the node has started"
    )
    console_http_port: Optional[int] = Field(
        80, gt=0, le=65535, description="Internal port in the container for the HTTP server"
    )
    console_http_path: Optional[str] = Field(
        "/",
        description="Path of the web interface",
    )
    console_resolution: Optional[str] = Field(
        "1024x768", pattern="^[0-9]+x[0-9]+$", description="Console resolution for VNC"
    )
    extra_hosts: Optional[str] = Field("", description="Docker extra hosts (added to /etc/hosts)")
    extra_volumes: Optional[List] = Field(
        [],
        description="Additional directories to make persistent. An entry of the form host:container:rw or host:container:ro with both paths absolute binds a host path into the container (the mount mode is mandatory: bare host:container entries and paths containing ':' are refused)",
    )
    extra_configs: Optional[List[ExtraConfig]] = Field(
        default_factory=list, description="Configuration files injected into the container (bind-mounted read-only)"
    )
    memory: Optional[int] = Field(0, ge=0, description="Maximum amount of memory the container can use in MB")
    cpus: Optional[float] = Field(0, ge=0, description="Maximum amount of CPU resources the container can use")
    privileged: Optional[bool] = Field(
        None,
        description="Run the container in privileged mode. True grants all capabilities (host-root equivalent); unset (the default) runs on the auto tier with NET_ADMIN and SYS_ADMIN (mount(2) blocked by the default seccomp profile); false is the strict NET_ADMIN-only tier (no SYS_ADMIN, so images that need it to boot cannot run)",
    )
    custom_adapters: Optional[List[CustomAdapter]] = Field(default_factory=list, description="Custom adapters")


class DockerTemplate(DockerTemplateBase):
    image: str = Field(..., description="Docker image name")


class DockerTemplateUpdate(PartialUpdateModel, DockerTemplateBase):
    update_excluded_fields = ("template_id",)
