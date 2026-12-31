#!/usr/bin/env python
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

"""
API routes for symbols.
"""

import logging
import os
from os.path import commonpath
from typing import Dict, List

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import FileResponse

from gns3server import schemas
from gns3server.api.openapi import binary_request_body, binary_response
from gns3server.controller import Controller
from gns3server.controller.controller_error import ControllerError, ControllerForbiddenError, ControllerNotFoundError
from gns3server.utils.get_resource import get_resource

from .dependencies.rbac import has_privilege

log = logging.getLogger(__name__)


router = APIRouter()


@router.get("", response_model=List[schemas.SymbolInfo], dependencies=[Depends(has_privilege("Symbol.Audit"))])
def get_symbols() -> List[dict]:
    """
    Return all symbols.

    Required privilege: Symbol.Audit
    """

    controller = Controller.instance()
    return controller.symbols.list()


@router.get(
    "/{symbol_id:path}/raw",
    response_class=FileResponse,
    responses={
        200: binary_response(description="Symbol file"),
        404: {"model": schemas.ErrorMessage, "description": "Could not find symbol"},
    },
    dependencies=[Depends(has_privilege("Symbol.Audit"))],
)
async def get_symbol(symbol_id: str, request: Request) -> Response:
    """
    Download a symbol file.

    Required privilege: Symbol.Audit
    """

    controller = Controller.instance()
    try:
        symbol = controller.symbols.get_path(symbol_id)
        return FileResponse(
            symbol,
            headers={
                "Access-Control-Allow-Origin": request.headers.get("origin", "*"),
            },
        )
    except (KeyError, OSError) as e:
        raise ControllerNotFoundError(f"Could not get symbol file: {e}")


@router.get(
    "/{symbol_id:path}/dimensions",
    response_model=schemas.SymbolDimensions,
    responses={404: {"model": schemas.ErrorMessage, "description": "Could not find symbol"}},
    dependencies=[Depends(has_privilege("Symbol.Audit"))],
)
async def get_symbol_dimensions(symbol_id: str) -> dict:
    """
    Get a symbol dimensions.

    Required privilege: Symbol.Audit
    """

    controller = Controller.instance()
    try:
        width, height, _ = controller.symbols.get_size(symbol_id)
        symbol_dimensions = {"width": width, "height": height}
        return symbol_dimensions
    except (KeyError, OSError, ValueError) as e:
        raise ControllerNotFoundError(f"Could not get symbol file: {e}")


@router.get(
    "/default_symbols",
    response_model=Dict[str, str],
    dependencies=[Depends(has_privilege("Symbol.Audit"))],
)
def get_default_symbols() -> dict[str, str]:
    """
    Return all default symbols used by templates.

    Required privilege: Symbol.Audit
    """

    controller = Controller.instance()
    return controller.symbols.default_symbols()


@router.post(
    "/{symbol_id:path}/raw",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=binary_request_body(),
    dependencies=[Depends(has_privilege("Symbol.Allocate"))],
)
async def upload_symbol(symbol_id: str, request: Request) -> None:
    """
    Upload a symbol file.

    Required privilege: Symbol.Allocate
    """

    controller = Controller.instance()
    path = os.path.join(controller.symbols.symbols_path(), os.path.basename(symbol_id))

    try:
        with open(path, "wb") as f:
            f.write(await request.body())
    except (UnicodeEncodeError, OSError) as e:
        raise ControllerError(f"Could not write symbol file '{path}': {e}")

    # Reset the symbol list
    controller.symbols.list()


@router.delete(
    "/{symbol_id:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(has_privilege("Symbol.Allocate"))],
)
async def delete_symbol(symbol_id: str) -> None:
    """
    Delete a custom symbol file.

    Required privilege: Symbol.Allocate
    """

    controller = Controller.instance()

    # Cannot delete built-in symbols
    if symbol_id.startswith(":/"):
        raise ControllerForbiddenError("Cannot delete built-in symbols")

    try:
        symbol_path = controller.symbols.get_path(symbol_id)
    except (KeyError, ControllerNotFoundError) as e:
        raise ControllerNotFoundError(f"Symbol '{symbol_id}' not found: {e}")

    # Check if it's a built-in symbol (in resource directory)
    symbols_resource_dir = get_resource("symbols")
    if symbols_resource_dir and commonpath([symbols_resource_dir, symbol_path]) == symbols_resource_dir:
        raise ControllerForbiddenError("Cannot delete built-in symbols")

    # Delete the file
    try:
        os.remove(symbol_path)
        log.info(f"Deleted symbol file '{symbol_path}'")
    except OSError as e:
        raise ControllerError(f"Could not delete symbol file '{symbol_path}': {e}")

    # Clear the symbol size cache
    controller.symbols._symbol_size_cache.pop(symbol_id, None)

    # Reset the symbol list
    controller.symbols.list()
