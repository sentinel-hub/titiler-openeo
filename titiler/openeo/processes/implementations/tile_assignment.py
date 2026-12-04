"""titiler.openeo.processes.implementations tile_assignment."""

from typing import Any, Dict, List, Optional, Tuple

from rio_tiler.models import ImageData

from ...errors import AuthenticationRequired, ProcessParameterInvalid
from ...services.base import TileAssignmentStore, TileNotAssignedError
from .core import process

__all__ = ["tile_assignment", "tiles_summary"]


def _caller_and_service(named_parameters: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """Return the authenticated user id and the id of the rendered service.

    Both come only from the parameters the server injects on an XYZ tile
    request, never from the process graph.
    """
    named_parameters = named_parameters or {}
    user_id = getattr(named_parameters.get("_openeo_user"), "user_id", None)
    if not user_id:
        raise AuthenticationRequired()
    service_id = named_parameters.get("_openeo_service_id")
    if not service_id:
        raise ProcessParameterInvalid(
            "Tile assignment processes only run in the tiles of an XYZ service"
        )
    return user_id, service_id


@process
def tile_assignment(
    zoom: int,
    x_range: Tuple[int, int],
    y_range: Tuple[int, int],
    stage: str,
    store: TileAssignmentStore,
    service_id: Optional[str] = None,
    user_id: Optional[str] = None,
    data: Optional[
        Dict[str, Any]
    ] = None,  # Optional data for updating tile information
    named_parameters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assign XYZ tiles to users.

    Args:
        zoom: Fixed zoom level
        x_range: Range of X values [min, max]
        y_range: Range of Y values [min, max]
        stage: Stage of assignment (claim/release/submit/force-release)
        store: Tile assignment store instance
        service_id: Ignored. Rows belong to the service being rendered
        user_id: Ignored. The assignment always belongs to the authenticated caller
        named_parameters: Injected by the executor; carries the authenticated
            user and the id of the rendered service
        data: Additional information to store with the tile (for update stage)

    Returns:
        Dict containing x, y, z coordinates and stage

    Raises:
        AuthenticationRequired: When the request has no authenticated user
        ProcessParameterInvalid: When not run in the tiles of an XYZ service
        ValueError: When stage is invalid
        NoTileAvailableError: When no tiles are available for claiming
        TileNotAssignedError: When trying to release/submit a non-assigned tile
        TileAlreadyLockedError: When trying to release a submitted tile
    """
    user_id, service_id = _caller_and_service(named_parameters)

    if stage == "claim":
        return store.claim_tile(service_id, user_id, zoom, x_range, y_range)
    elif stage in ["release", "submit", "force-release", "update"]:
        # Get current tile assignment
        current_tile = store.get_user_tile(service_id, user_id)
        if not current_tile:
            raise TileNotAssignedError(service_id=service_id, user_id=user_id)
        # Perform the requested operation
        if stage == "release":
            return store.release_tile(service_id, user_id)
        elif stage == "submit":
            return store.submit_tile(service_id, user_id)
        elif stage == "update":
            if not data:
                data = {}
            if isinstance(data, dict):
                # check tha each value in data is a valid ImageData
                if all(isinstance(v, ImageData) for v in data.values()):
                    # extract each ImageData's metadata
                    data = {
                        k: v.metadata if v.metadata else {} for k, v in data.items()
                    }
            return store.update_tile(service_id, user_id, data)
        else:  # force-release
            # Use the current tile's coordinates for force release
            return store.force_release_tile(
                service_id, current_tile["x"], current_tile["y"], current_tile["z"]
            )
    else:
        raise ValueError(f"Invalid stage: {stage}")


@process
def tiles_summary(
    store: TileAssignmentStore,
    service_id: Optional[str] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Get a summary of all tiles of the service being rendered.

    Args:
        store: Tile assignment store instance
        service_id: Ignored. The summary is of the service being rendered
        named_parameters: Injected by the executor; carries the authenticated
            user and the id of the rendered service

    Returns:
        Dict containing information about all tiles including:
        - claimed: Dict[str, Dict] mapping user_ids to their assigned tile info
        - submitted: List[Dict] of submitted tiles with their metadata
    """
    _, service_id = _caller_and_service(named_parameters)
    return store.get_all_tiles(service_id)
