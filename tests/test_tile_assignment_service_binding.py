"""tile_assignment and tiles_summary act only on the service being rendered.

The server sets the service id. A process graph cannot name another service,
by a literal, a declared parameter or its default, or the query string.
"""

from typing import Optional

import pytest
from fastapi import Header
from starlette.testclient import TestClient

from titiler.openeo.auth import User
from titiler.openeo.errors import AuthenticationRequired, ProcessParameterInvalid
from titiler.openeo.models.openapi import ResultRequest
from titiler.openeo.processes.implementations.tile_assignment import (
    tile_assignment,
    tiles_summary,
)
from titiler.openeo.services.sqlalchemy_tile import SQLAlchemyTileStore

TILE = "tiles/2/1/1"
ALICE = {"Authorization": "Bearer alice"}
BOB = {"Authorization": "Bearer bob"}


@pytest.fixture
def store_type():
    """One service store is enough here."""
    return "local"


class HeaderAuth:
    """Authenticate the user named in the bearer token."""

    def validate(self, authorization: str = Header(default=None)) -> User:
        """Return the user, or refuse an anonymous request."""
        if not authorization:
            raise AuthenticationRequired()
        return User(user_id=authorization.split()[-1])

    def validate_optional(
        self, authorization: str = Header(default=None)
    ) -> Optional[User]:
        """Return the user, or None for an anonymous request."""
        return User(user_id=authorization.split()[-1]) if authorization else None


def _client(main_module, monkeypatch, tile_store) -> TestClient:
    monkeypatch.setattr(main_module, "tile_store", tile_store)
    app = main_module.create_app()
    auth = HeaderAuth()
    app.dependency_overrides[app.endpoints.auth.validate] = auth.validate
    app.dependency_overrides[app.endpoints.auth.validate_optional] = (
        auth.validate_optional
    )
    return TestClient(app)


@pytest.fixture
def tile_store(tmp_path):
    """A SQLite tile store in a file, shared by the request threads."""
    return SQLAlchemyTileStore(f"sqlite:///{tmp_path / 'tiles.db'}")


@pytest.fixture
def client(main_module, monkeypatch, tile_store) -> TestClient:
    """The app with the tile store and one user per bearer token."""
    return _client(main_module, monkeypatch, tile_store)


def _graph(node: dict, parameters: Optional[list] = None) -> dict:
    process: dict = {"process_graph": {"node": {**node, "result": True}}}
    if parameters is not None:
        process["parameters"] = parameters
    return process


def _claim(**arguments) -> dict:
    return {
        "process_id": "tile_assignment",
        "arguments": {
            "zoom": 12,
            "x_range": [0, 1],
            "y_range": [0, 1],
            "stage": "claim",
            "store": {"from_parameter": "_openeo_tile_store"},
            **arguments,
        },
    }


def _summary(**arguments) -> dict:
    return {
        "process_id": "tiles_summary",
        "arguments": {
            "store": {"from_parameter": "_openeo_tile_store"},
            **arguments,
        },
    }


def _create(client, headers, process, scope="private") -> str:
    response = client.post(
        "/services",
        json={
            "process": process,
            "type": "xyz",
            "configuration": {"scope": scope},
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.headers["location"].split("/")[-1]


def _tile(client, service_id, headers=None, query=""):
    return client.get(f"/services/xyz/{service_id}/{TILE}{query}", headers=headers)


@pytest.fixture
def alice_service(client, tile_store) -> str:
    """Alice's private service, where she has claimed a tile with data."""
    service_id = _create(client, ALICE, _graph(_claim()))
    tile_store.claim_tile(service_id, "alice", 12, (0, 1), (0, 1))
    tile_store.update_tile(service_id, "alice", {"note": "alice-only"})
    return service_id


def test_rows_are_keyed_by_the_rendered_service(client, tile_store):
    """A claim without a service_id argument lands in the rendered service."""
    service_id = _create(client, ALICE, _graph(_claim()))

    response = _tile(client, service_id, ALICE)

    assert response.status_code == 200, response.text
    rows = tile_store.get_all_tiles(service_id)
    assert [(row["user_id"], row["stage"]) for row in rows] == [("alice", "claimed")]


def _forged(target: str) -> list:
    """Ways a graph can name another service: (arguments, parameters, query)."""
    return [
        ({"service_id": target}, None, ""),
        (
            {"service_id": {"from_parameter": "target"}},
            [{"name": "target", "schema": {"type": "string"}, "default": target}],
            "",
        ),
        (
            {"service_id": {"from_parameter": "target"}},
            [{"name": "target", "schema": {"type": "string"}}],
            f"?target={target}",
        ),
        (
            {"service_id": {"from_parameter": "_openeo_service_id"}},
            [
                {
                    "name": "_openeo_service_id",
                    "schema": {"type": "string"},
                    "default": target,
                }
            ],
            f"?_openeo_service_id={target}",
        ),
    ]


@pytest.mark.parametrize("case", range(4))
def test_other_service_rows_cannot_be_read(client, alice_service, case):
    """Bob's own service naming Alice's service reads only its own rows."""
    arguments, parameters, query = _forged(alice_service)[case]
    bob_service = _create(client, BOB, _graph(_summary(**arguments), parameters))

    response = _tile(client, bob_service, BOB, query)

    assert response.status_code == 200, response.text
    assert response.json() == []
    assert "alice" not in response.text


@pytest.mark.parametrize("case", range(4))
def test_other_service_rows_cannot_be_changed(client, tile_store, alice_service, case):
    """Bob's own service naming Alice's service claims in Bob's service."""
    before = tile_store.get_all_tiles(alice_service)
    arguments, parameters, query = _forged(alice_service)[case]
    bob_service = _create(client, BOB, _graph(_claim(**arguments), parameters))

    response = _tile(client, bob_service, BOB, query)

    assert response.status_code == 200, response.text
    assert tile_store.get_all_tiles(alice_service) == before
    assert tile_store.get_user_tile(bob_service, "bob") is not None


def test_summary_lists_only_the_rendered_service(client, tile_store, alice_service):
    """Within its service, tiles_summary lists every user's rows."""
    bob_service = _create(client, BOB, _graph(_summary()), scope="public")
    tile_store.claim_tile(bob_service, "carol", 12, (0, 1), (0, 1))
    tile_store.claim_tile(bob_service, "dave", 12, (0, 1), (0, 1))

    response = _tile(client, bob_service, BOB)

    assert response.status_code == 200, response.text
    assert {row["service_id"] for row in response.json()} == {bob_service}
    assert {row["user_id"] for row in response.json()} == {"carol", "dave"}
    assert response.headers["cache-control"] == "no-store"


def test_anonymous_summary_refused(client, tile_store):
    """A public service does not list its participants to anonymous callers."""
    service_id = _create(client, BOB, _graph(_summary()), scope="public")
    # Name the service itself, as graphs written before the binding did.
    response = client.patch(
        f"/services/{service_id}",
        json={"process": _graph(_summary(service_id=service_id))},
        headers=BOB,
    )
    assert response.status_code == 204, response.text
    tile_store.claim_tile(service_id, "carol", 12, (0, 1), (0, 1))

    response = _tile(client, service_id)

    assert response.status_code == 401
    assert "carol" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("node", [_claim(), _summary()], ids=["claim", "summary"])
def test_refused_outside_a_service(client, tile_store, alice_service, node):
    """A /result graph cannot use the tile processes, whatever it names."""
    before = tile_store.get_all_tiles(alice_service)
    node = {**node, "arguments": {**node["arguments"], "service_id": alice_service}}
    body = ResultRequest(process=_graph(node)).model_dump(exclude_none=True)

    response = client.post("/result", json=body, headers=BOB)

    assert 400 <= response.status_code < 500
    assert "alice" not in response.text
    assert tile_store.get_all_tiles(alice_service) == before


@pytest.mark.parametrize("process", [tile_assignment, tiles_summary])
def test_process_needs_the_injected_service_id(tile_store, process):
    """Called without the server's service id, the processes refuse to run."""
    tile_store.claim_tile("svc", "alice", 12, (0, 1), (0, 1))
    arguments = {"zoom": 12, "x_range": (0, 1), "y_range": (0, 1), "stage": "claim"}
    with pytest.raises(ProcessParameterInvalid) as exc:
        process(
            store=tile_store,
            service_id="svc",
            named_parameters={"_openeo_user": User(user_id="bob")},
            **(arguments if process is tile_assignment else {}),
        )
    assert exc.value.status_code == 400
    assert [row["user_id"] for row in tile_store.get_all_tiles("svc")] == ["alice"]


def _echo(name: str, default) -> dict:
    return _graph(
        {"process_id": "constant", "arguments": {"x": {"from_parameter": name}}},
        [{"name": name, "schema": {}, "default": default}],
    )


@pytest.mark.parametrize("name", ["_openeo_service_id", "_openeo_tile_store"])
def test_result_ignores_reserved_defaults(client, name):
    """A /result graph cannot set a reserved parameter through its default."""
    body = ResultRequest(process=_echo(name, "forged")).model_dump(exclude_none=True)

    response = client.post("/result", json=body, headers=BOB)

    assert response.status_code == 400
    assert name in response.text
    assert "forged" not in response.text


def test_user_default_is_never_used(client):
    """The caller is the authenticated user or nobody, never a default."""
    process = _echo("_openeo_user", "alice")
    service_id = _create(client, BOB, process, scope="public")

    response = _tile(client, service_id)
    assert response.status_code == 200, response.text
    assert response.json() is None

    body = ResultRequest(process=process).model_dump(exclude_none=True)
    response = client.post("/result", json=body, headers=BOB)
    assert "alice" not in response.text


def test_tile_ignores_reserved_defaults(main_module, monkeypatch):
    """Without a tile store, a service default does not stand in for it."""
    client = _client(main_module, monkeypatch, None)
    service_id = _create(client, BOB, _echo("_openeo_tile_store", "forged"))

    response = _tile(client, service_id, BOB)

    assert response.status_code == 400
    assert "_openeo_tile_store" in response.text
    assert "forged" not in response.text


def test_non_string_parameter_name_is_not_a_server_error(client):
    """A declared parameter whose name is not a string is skipped, as before."""
    process = _graph(
        {"process_id": "constant", "arguments": {"x": 1}},
        [{"name": 5, "schema": {}, "default": 1}],
    )
    service = _create(client, BOB, process, scope="public")
    assert _tile(client, service).status_code != 500
