"""tile_assignment acts for the authenticated caller, never for a graph-supplied user_id."""

from typing import Optional

import pytest
from fastapi import Depends, Header
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from starlette.testclient import TestClient

from titiler.openeo.auth import User
from titiler.openeo.errors import AuthenticationRequired
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.core import _resolve_special_parameter
from titiler.openeo.processes.implementations.tile_assignment import tile_assignment
from titiler.openeo.services.base import TileNotAssignedError
from titiler.openeo.services.sqlalchemy_tile import SQLAlchemyTileStore

SERVICE = "svc"
ALICE = User(user_id="alice")
BOB = User(user_id="bob")
RANGES = {"zoom": 12, "x_range": (0, 1), "y_range": (0, 1)}
TILE = "tiles/2/1/1"


@pytest.fixture
def store():
    """In-memory SQLAlchemy tile store."""
    return SQLAlchemyTileStore("sqlite:///:memory:")


def call(store, stage, user, **kwargs):
    """Call tile_assignment as ``user``, the way the executor injects it."""
    return tile_assignment(
        **RANGES,
        stage=stage,
        store=store,
        service_id=SERVICE,
        named_parameters={"_openeo_user": user, "_openeo_service_id": SERVICE},
        **kwargs,
    )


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
            **RANGES,
            stage=stage,
            store=store,
            service_id=SERVICE,
            user_id="alice",
            named_parameters=params,
        )
    assert exc.value.status_code == 401
    assert store.get_all_tiles(SERVICE) == []


def _run_graph(store, stage, **arguments):
    node = {
        "process_id": "tile_assignment",
        "arguments": {
            "zoom": 12,
            "x_range": [0, 1],
            "y_range": [0, 1],
            "stage": stage,
            "store": {"from_parameter": "_openeo_tile_store"},
            "service_id": SERVICE,
            **arguments,
        },
        "result": True,
    }
    graph = OpenEOProcessGraph(pg_data={"process_graph": {"ta": node}}).to_callable(
        process_registry=process_registry
    )
    return graph(
        named_parameters={
            "_openeo_user": BOB,
            "_openeo_tile_store": store,
            "_openeo_service_id": SERVICE,
        }
    )


def test_graph_user_id_is_ignored(store):
    """A graph literal user_id cannot impersonate."""
    store.claim_tile(SERVICE, "alice", 12, (0, 1), (0, 1))
    with pytest.raises(TileNotAssignedError):
        _run_graph(store, "release", user_id="alice")
    assert store.get_user_tile(SERVICE, "alice") is not None


def test_graph_without_user_id_argument(store):
    """user_id is optional in a graph."""
    _run_graph(store, "claim")
    assert store.get_user_tile(SERVICE, "bob") is not None


# --- The XYZ tile route: an anonymous tile of a legacy `user_id` graph is a 401


@pytest.fixture
def store_type():
    """The route test below does not depend on the type of service store."""
    return "local"


def _bearer_user(authorization: str | None = Header(default=None)):
    """The user named in the bearer token, or None for an anonymous request."""
    return User(user_id=authorization.split()[-1]) if authorization else None


def _required_user(user=Depends(_bearer_user)):
    if user is None:
        raise AuthenticationRequired()
    return user


def test_anonymous_tile_of_a_legacy_user_id_graph_is_a_401(
    main_module, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        main_module,
        "tile_store",
        SQLAlchemyTileStore(f"sqlite:///{tmp_path / 'tiles.db'}"),
    )
    app = main_module.create_app()
    app.dependency_overrides[app.endpoints.auth.validate] = _required_user
    app.dependency_overrides[app.endpoints.auth.validate_optional] = _bearer_user
    client = TestClient(app)
    claim = {
        "process_id": "tile_assignment",
        "arguments": {
            "zoom": 12,
            "x_range": [0, 1],
            "y_range": [0, 1],
            "stage": "claim",
            "store": {"from_parameter": "_openeo_tile_store"},
            "user_id": {"from_parameter": "_openeo_user"},
        },
        "result": True,
    }
    response = client.post(
        "/services",
        json={
            "process": {"process_graph": {"claim": claim}},
            "type": "xyz",
            "configuration": {"scope": "public"},
        },
        headers={"Authorization": "Bearer alice"},
    )
    assert response.status_code == 201, response.text
    url = f"/services/xyz/{response.headers['location'].split('/')[-1]}/{TILE}"
    assert client.get(url).status_code == 401
    alice = client.get(url, headers={"Authorization": "Bearer alice"})
    assert alice.status_code == 200, alice.text


def test_resolve_user_id_of_no_user_is_none():
    assert _resolve_special_parameter("_openeo_user", None, Optional[str]) is None
