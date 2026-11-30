"""tile_assignment acts for the authenticated caller, never for a graph-supplied user_id."""

import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph

from titiler.openeo.auth import User
from titiler.openeo.errors import AuthenticationRequired
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.tile_assignment import tile_assignment
from titiler.openeo.services.base import TileNotAssignedError
from titiler.openeo.services.sqlalchemy_tile import SQLAlchemyTileStore

SERVICE = "svc"
ALICE = User(user_id="alice")
BOB = User(user_id="bob")


@pytest.fixture
def store():
    """In-memory SQLAlchemy tile store."""
    return SQLAlchemyTileStore("sqlite:///:memory:")


def call(store, stage, user, **kwargs):
    """Call tile_assignment as ``user``, the way the executor injects it."""
    return tile_assignment(
        zoom=12,
        x_range=(0, 1),
        y_range=(0, 1),
        stage=stage,
        store=store,
        service_id=SERVICE,
        named_parameters={"_openeo_user": user, "_openeo_service_id": SERVICE},
        **kwargs,
    )


def test_normal_flow(store):
    """Claim, update, submit work for the authenticated caller."""
    assert call(store, "claim", ALICE)["stage"] == "claimed"
    call(store, "update", ALICE, data={"progress": 1})
    assert store.get_user_tile(SERVICE, "alice")["data"] == {"progress": 1}
    assert call(store, "submit", ALICE)["stage"] == "submitted"


def test_release_returns_tile(store):
    """A released tile can be claimed again."""
    call(store, "claim", ALICE)
    assert call(store, "release", ALICE)["stage"] == "released"
    assert store.get_user_tile(SERVICE, "alice") is None


@pytest.mark.parametrize("stage", ["release", "submit", "update", "force-release"])
def test_cannot_act_as_another_user(store, stage):
    """Bob naming alice as user_id leaves alice's row untouched."""
    call(store, "claim", ALICE)
    before = store.get_user_tile(SERVICE, "alice")

    with pytest.raises(TileNotAssignedError):
        call(store, stage, BOB, user_id="alice", data={"progress": 99})

    assert store.get_user_tile(SERVICE, "alice") == before


def test_claim_as_another_user_claims_for_caller(store):
    """A claim naming alice is recorded for the caller, not for alice."""
    call(store, "claim", BOB, user_id="alice")
    assert store.get_user_tile(SERVICE, "alice") is None
    assert store.get_user_tile(SERVICE, "bob") is not None


@pytest.mark.parametrize("params", [{}, {"_openeo_user": None}])
@pytest.mark.parametrize("stage", ["claim", "release", "submit", "update"])
def test_anonymous_refused(store, stage, params):
    """No authenticated user: refused with 401, nothing written."""
    with pytest.raises(AuthenticationRequired) as exc:
        tile_assignment(
            zoom=12,
            x_range=(0, 1),
            y_range=(0, 1),
            stage=stage,
            store=store,
            service_id=SERVICE,
            user_id="alice",
            named_parameters=params,
        )
    assert exc.value.status_code == 401
    assert store.get_all_tiles(SERVICE) == []


def test_graph_user_id_is_ignored(store):
    """A graph literal user_id cannot impersonate."""
    store.claim_tile(SERVICE, "alice", 12, (0, 1), (0, 1))
    pg = {
        "ta": {
            "process_id": "tile_assignment",
            "arguments": {
                "zoom": 12,
                "x_range": [0, 1],
                "y_range": [0, 1],
                "stage": "release",
                "store": {"from_parameter": "_openeo_tile_store"},
                "service_id": SERVICE,
                "user_id": "alice",
            },
            "result": True,
        }
    }
    graph = OpenEOProcessGraph(pg_data={"process_graph": pg}).to_callable(
        process_registry=process_registry
    )
    params = {
        "_openeo_user": BOB,
        "_openeo_tile_store": store,
        "_openeo_service_id": SERVICE,
    }
    with pytest.raises(TileNotAssignedError):
        graph(named_parameters=params)
    assert store.get_user_tile(SERVICE, "alice") is not None


def test_graph_without_user_id_argument(store):
    """user_id is optional in a graph."""
    pg = {
        "ta": {
            "process_id": "tile_assignment",
            "arguments": {
                "zoom": 12,
                "x_range": [0, 1],
                "y_range": [0, 1],
                "stage": "claim",
                "store": {"from_parameter": "_openeo_tile_store"},
                "service_id": SERVICE,
            },
            "result": True,
        }
    }
    graph = OpenEOProcessGraph(pg_data={"process_graph": pg}).to_callable(
        process_registry=process_registry
    )
    graph(
        named_parameters={
            "_openeo_user": BOB,
            "_openeo_tile_store": store,
            "_openeo_service_id": SERVICE,
        }
    )
    assert store.get_user_tile(SERVICE, "bob") is not None
