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

from enum import StrEnum
from typing import List, Optional, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator

from ..common import ConsoleType, CustomAdapter, ErrorMessage, NodeStatus
from ..configurations import ConfigPlatform, NodeConfiguration
from ..update import PartialUpdateModel
from .labels import Label


class NodeType(StrEnum):
    """
    Supported node types.
    """

    cloud = "cloud"
    nat = "nat"
    ethernet_hub = "ethernet_hub"
    ethernet_switch = "ethernet_switch"
    frame_relay_switch = "frame_relay_switch"
    atm_switch = "atm_switch"
    docker = "docker"
    dynamips = "dynamips"
    vpcs = "vpcs"
    iou = "iou"
    qemu = "qemu"


class Image(BaseModel):
    """
    Image data.
    """

    filename: str
    path: str
    md5sum: Optional[str] = None
    filesize: Optional[int] = None


class LinkType(StrEnum):
    """
    Supported link types.
    """

    ethernet = "ethernet"
    serial = "serial"


class DataLinkType(StrEnum):
    """
    Supported data link types.
    """

    atm = "DLT_ATM_RFC1483"
    ethernet = "DLT_EN10MB"
    frame_relay = "DLT_FRELAY"
    cisco_hdlc = "DLT_C_HDLC"
    ppp = "DLT_PPP_SERIAL"


class NodeCapture(BaseModel):
    """
    Node capture data.
    """

    capture_file_name: str
    data_link_type: Optional[DataLinkType] = None

    @field_validator("capture_file_name")
    @classmethod
    def validate_capture_file_name(cls, v: str) -> str:
        # the file is written in the project captures directory
        if "/" in v or "\\" in v or v in ("", ".", ".."):
            raise ValueError("must be a file name, not a path")
        return v


class NodePort(BaseModel):
    """
    Node port data.
    """

    name: str = Field(..., description="Port name")
    short_name: str = Field(..., description="Port name")
    adapter_number: int = Field(..., description="Adapter slot")
    adapter_type: Optional[str] = Field(None, description="Adapter type")
    port_number: int = Field(..., description="Port slot")
    link_type: LinkType = Field(..., description="Type of link")
    data_link_types: dict = Field(..., description="Available PCAP types for capture")
    mac_address: Union[str, None] = Field(None, pattern="^([0-9a-fA-F]{2}[:]){5}([0-9a-fA-F]{2})$")


class MissingImage(BaseModel):
    """
    A missing image referenced by a node.
    """

    property: Optional[str] = Field(None, description="Node property referencing the image")
    image: str = Field(..., description="Requested image filename")
    image_type: Optional[str] = Field(None, description="Type of image (qemu/ios/iou/docker)")


class NodeBase(BaseModel):
    """
    Node data.
    """

    compute_id: Optional[Union[UUID, str]] = None
    name: Optional[str] = None
    node_type: Optional[NodeType] = None

    node_id: Optional[UUID] = None

    console: Optional[int] = Field(None, gt=0, le=65535, description="Console TCP port")

    console_type: Optional[ConsoleType] = None
    console_auto_start: Optional[bool] = Field(
        False, description="Automatically start the console when the node has started"
    )
    netmiko_device_type: Optional[str] = Field(
        None,
        description=(
            "Device type for Netmiko-based automation tools, overrides the template value "
            "(see GET /v3/netmiko/device_types for the supported values)"
        ),
        pattern=r"^[a-z0-9_]+$|^$",
    )
    config_platform: Optional[str] = Field(
        None,
        description=(
            "Platform used for startup configurations and configuration export, overrides the template value "
            "(see GET /v3/startup-configurations/platforms for the supported values)"
        ),
    )
    default_username: Optional[str] = Field(
        None,
        description="Default username to log into the node, seeded from the template appliance metadata",
    )
    default_password: Optional[str] = Field(
        None,
        description="Default password to log into the node, seeded from the template appliance metadata",
    )
    aux: Optional[int] = Field(None, gt=0, le=65535, description="Auxiliary console TCP port")
    aux_type: Optional[ConsoleType] = None
    properties: Optional[dict] = Field(default_factory=dict, description="Properties specific to an emulator")

    label: Optional[Label] = None
    symbol: Optional[str] = None

    x: Optional[int] = 0
    y: Optional[int] = 0
    z: Optional[int] = 1
    locked: Optional[bool] = Field(False, description="Whether the element locked or not")
    port_name_format: Optional[str] = Field(
        None, description="Formatting for port name {0} will be replace by port number"
    )
    port_segment_size: Optional[int] = Field(None, description="Size of the port segment")
    first_port_name: Optional[str] = Field(None, description="Name of the first port")
    custom_adapters: Optional[List[CustomAdapter]] = None
    tags: Optional[List[str]] = Field(
        default_factory=list, description="User-defined metadata tags (e.g. 'vendor:cisco' or 'model:7200')"
    )


class NodeCreate(NodeBase):
    compute_id: Union[UUID, str]
    name: str
    node_type: NodeType
    node_id: UUID = Field(default_factory=uuid4)
    config_platform: Optional[ConfigPlatform] = Field(  # type: ignore[assignment]
        None, description=NodeBase.model_fields["config_platform"].description
    )
    strict_names: bool = Field(
        False,
        description="Return a 409 error instead of renaming the node when the requested name is already used",
    )


class NodeUpdate(PartialUpdateModel, NodeBase):
    """
    Data to update a node.
    """

    update_excluded_fields = ("node_id", "compute_id", "node_type")
    config_platform: Optional[ConfigPlatform] = Field(  # type: ignore[assignment]
        None, description=NodeBase.model_fields["config_platform"].description
    )


class Node(NodeBase):
    compute_id: Union[UUID, str]
    name: str
    node_type: NodeType
    template_id: Optional[UUID] = Field(
        None, description="Template UUID from which the node has been created. Read only"
    )
    project_id: Optional[UUID] = None
    node_directory: Optional[str] = Field(None, description="Working directory of the node. Read only")
    status: Optional[NodeStatus] = Field(None, description="Node status. Read only")
    command_line: Optional[str] = Field(None, description="Command line use to start the node. Read only")
    width: Optional[int] = Field(None, description="Width of the node. Read only")
    height: Optional[int] = Field(None, description="Height of the node. Read only")
    ports: Optional[List[NodePort]] = Field(None, description="List of node ports. Read only")
    console_host: Optional[str] = Field(
        None,
        description="Console host. Warning if the host is 0.0.0.0 or :: (listen on all interfaces) you need to use the same address you use to connect to the controller",
    )
    missing_image: bool = Field(
        False,
        description="True when the node could not be created on its compute because a required image is missing. Read only",
    )
    missing_images: List[MissingImage] = Field(
        default_factory=list, description="List of missing images referenced by the node. Read only"
    )
    configuration: Optional[NodeConfiguration] = Field(
        None,
        description="How configuration management handles the node, null when its type is not supported. Read only",
    )


class NodeBatchResult(BaseModel):
    """
    Outcome of one node of a batch creation request.
    """

    status_code: int = Field(..., description="HTTP status code the same request would have returned on its own")
    node: Optional[Node] = Field(None, description="The created node, set when status_code is 201")
    error: Optional[ErrorMessage] = Field(None, description="The error, set when the node could not be created")


class NodeDuplicate(BaseModel):
    """
    Data to duplicate a node.
    """

    x: int
    y: int
    z: Optional[int] = 0
