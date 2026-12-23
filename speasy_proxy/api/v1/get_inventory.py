import time
from dateutil import parser
from datetime import UTC
from email.utils import formatdate
from fastapi import Response, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from .routes import router
from fastapi import status
from starlette.concurrency import run_in_threadpool

from speasy.core.inventory.indexes import to_json, to_dict, SpeasyIndex
from speasy.inventories import tree
from speasy_proxy.dependencies import get_inventory_manager
from speasy_proxy.backend.inventory_updater import InventoryManager
from speasy import list_providers
import logging
import uuid
from .query_parameters import Provider, ZstdCompression, InventoryFormat, PickleProtocol
from speasy_proxy.api.compression import compress_if_asked, decompressed_size, iter_decompressed

from speasy_proxy.api import pickle_data

log = logging.getLogger(__name__)


def _mime_type(fmt):
    if fmt == "python_dict":
        return f"application/python-pickle"
    elif fmt == 'json':
        return "application/json; charset=utf-8"
    raise ValueError(f"Unknown mime type: {fmt}")


def _decompressing_response(packed: bytes, mime: str) -> Response:
    # Piece by piece: an uncompressed inventory is ~50 MB, and a worker never gives that memory back.
    return StreamingResponse(iter_decompressed(packed), media_type=mime,
                             headers={"Content-Length": str(decompressed_size(packed))})


def _inventory_response(inventory_mgr: InventoryManager, provider: str, fmt, pickle_proto, version, zstd_compression):
    """The response (None if there is no such inventory) and the build date of what it serves."""
    mime = _mime_type(fmt)
    packed, build_date = inventory_mgr.get_inventory_with_build_date(
        provider, fmt=fmt, pickle_proto=pickle_proto, version=version, zstd=True)
    if packed is not None:
        if zstd_compression:
            return Response(media_type="application/x-zstd-compressed", content=packed), build_date
        return _decompressing_response(packed, mime), build_date
    data, build_date = inventory_mgr.get_inventory_with_build_date(
        provider, fmt=fmt, pickle_proto=pickle_proto, version=version)
    if data is None:
        return None, build_date
    encoded, out_mime = compress_if_asked(data, mime, zstd_compression)
    return Response(media_type=out_mime, content=encoded), build_date


@router.get('/get_inventory', response_class=Response, description='Get the inventory of a provider or all providers',
            responses={304: {"description": "Client inventory is up to date"}, 200: {"description": "Inventory data"}})
async def get_inventory(request: Request, provider: Provider = "ssc",
                        format: InventoryFormat = "json", pickle_proto: PickleProtocol = 3,
                        zstd_compression: ZstdCompression = False,
                        version: int = 1,
                        inventory_mgr: InventoryManager = Depends(get_inventory_manager)):
    request_start_time = time.time_ns()
    request_id = uuid.uuid4()
    log.debug(f'New inventory request {request_id}: {provider}')
    if provider not in list_providers() and provider != "all":
        log.debug(f'{request_id}, unknown provider: {provider}')
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"error": "Invalid provider", "detail": f"Unknown or disabled provider: {provider}"})
    if version not in (1, 2):
        log.debug(f'{request_id}, unsupported version: {version}')
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"error": "Invalid version", "detail": f"Unsupported inventory version: {version}"})

    if_modified_since = request.headers.get("If-Modified-Since")
    if if_modified_since and inventory_mgr.is_current(provider, if_modified_since):
        log.debug(f'{request_id}, client inventory is up to date')
        return Response(status_code=status.HTTP_304_NOT_MODIFIED)

    # Offload to a threadpool: the manager lookup may do blocking work (BL-4),
    # and compression must never run on the event loop. build_date is read in the
    # same call as the data (not a separate call after this await) so a concurrent
    # refresh can't pair a stale body with a fresher Last-Modified, or vice versa.
    response, build_date = await run_in_threadpool(_inventory_response, inventory_mgr, provider, format, pickle_proto,
                                                   version, zstd_compression)
    if response is None:
        log.debug(f'{request_id}, inventory not available for requested format/version')
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND,
                            content={"error": "Inventory not available",
                                     "detail": f"No {format} inventory version {version} for {provider}"})

    request_duration = (time.time_ns() - request_start_time) / 1000.
    log.debug(f'{request_id}, duration = {request_duration}us')

    # Advertise our build date so any client can do conditional GETs
    # (If-Modified-Since -> 304 above). Best effort: an unparseable or missing
    # build date just skips the header.
    if build_date:
        try:
            response.headers['Last-Modified'] = formatdate(parser.parse(build_date).timestamp(), usegmt=True)
        except Exception:
            log.debug(f'{request_id}, could not format build date: {build_date}')

    return response
