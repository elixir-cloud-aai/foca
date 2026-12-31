"""Tests for the controllers managing roles on owned resources."""

import logging
from collections.abc import Callable
from copy import deepcopy
from importlib.resources import path as resource_path
from pathlib import Path
from typing import Any
from unittest import mock

import mongomock
import pytest
import yaml
from flask import Flask, g, request
from flask.globals import request_ctx
from werkzeug.exceptions import BadRequest, NotFound

from foca.api.register_openapi import register_openapi
from foca.config.access import _get_app_config
from foca.errors.exceptions import register_exception_handler
from foca.factories.connexion_app import create_connexion_app
from foca.models.config import Config, SpecConfig
from foca.security.access_control import (
    ResourceRole,
    SubjectType,
    list_roles,
    ownership,
    ownership_server,
    remove_resource,
)
from foca.security.access_control import ownership_server as module
from foca.security.access_control.constants import (
    ACCESS_CONTROL_BASE_PATH,
    RESOURCE_ROLE_MODEL_FILE,
)
from foca.security.access_control.enforcement import _ENFORCED_MARK
from foca.security.access_control.foca_casbin_adapter.adapter import Adapter
from foca.security.auth import _unauthorized
from foca.testing import Client, Response, request_context
from foca.utils import pagination
from tests.security.access_control.callers import BARE_ISSUER

ISSUER = "https://login.example.org/oidc/"
OTHER_ISSUER = "https://login.example.com/oidc/"
ADMINS = "urn:example:group:admins"
CONTROLLERS = ownership_server.__name__
TASK = "/api/tasks/1"
FILE = "/api/projects/x/files/a b"

# Bearer tokens mapped to the claims of their (fake) validated JWTs
TOKENS: dict[str, dict[str, Any]] = {
    "alice": {"iss": ISSUER, "sub": "alice", "groups": ["devs", "ops/team"]},
    "bob": {"iss": ISSUER, "sub": "bob"},
    "carol": {"iss": ISSUER, "sub": "carol", "groups": [ADMINS]},
    # same subject as `alice`, of another issuer
    "other-alice": {"iss": OTHER_ISSUER, "sub": "alice"},
    # bare subject that looks namespaced
    "pipe": {"iss": ISSUER, "sub": f"{OTHER_ISSUER}|alice"},
}

POLICIES = [
    ("p", ["owner", "/api/tasks/:id/permissions", "GET"]),
    # users are named outside the path, so that rules need no `*`
    ("p", ["owner", "/api/tasks/:id/permissions/users", "(PUT)|(DELETE)"]),
    # groups may contain slashes
    ("p", ["owner", "/api/tasks/:id/permissions/groups/*", "(PUT)|(DELETE)"]),
    ("p", ["owner", "/api/projects/:p/files/:f/permissions", "GET"]),
    ("p", ["owner", "/api/projects/:p/files/:f/permissions/users", "PUT"]),
    # reaches the controller of a misconfigured route
    ("p", ["*", "/api/permissions/users", "PUT"]),
    ("g2", ["user:alice", "owner", TASK]),
    ("g2", ["user:alice", "owner", FILE]),
    # owner without group claim
    ("g2", ["user:bob", "owner", "/api/tasks/3"]),
]


def mock_token_info(token: str) -> dict[str, Any]:
    """Return token info or raise as FOCA's `validate_token()` does."""
    if token not in TOKENS:
        raise _unauthorized("JWT could not be validated")
    return {"jwt": token, "claims": TOKENS[token]}


# Operation identifiers must be unique, so further routes to the controllers
# need aliases, as in apps with several types of owned resources
getFileRoles = ownership_server.getResourceRoles
putFileUserRole = ownership_server.putUserRole
putUnidentifiedRole = ownership_server.putUserRole
headUserRole = ownership_server.putUserRole
putOldUserRole = ownership_server.putUserRole
deleteOldUserRole = ownership_server.deleteUserRole


def _operation(
    operation_id: str, module: str = CONTROLLERS, **extra: Any
) -> dict[str, Any]:
    """Build an OpenAPI 3 Operation object routed to a controller."""
    operation: dict[str, Any] = {
        "operationId": f"{module}.{operation_id}",
        "responses": {"200": {"description": "OK"}},
    }
    operation.update(extra)
    return operation


def _parameter(name: str, **schema: Any) -> dict[str, Any]:
    return {
        "name": name,
        "in": "path",
        "required": True,
        "schema": {"type": "string", **schema},
    }


ROLE_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"role": {"type": "string"}}}
        }
    },
}

# Users are named in the request body, as the controllers read them; not
# required by the schema, so that the controllers' own checks are tested
USER_ROLE_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "user": {"type": "string"},
                    "role": {"type": "string"},
                },
            }
        }
    },
}

# ... and in the query to revoke their roles
USER_QUERY = {"name": "user", "in": "query", "schema": {"type": "string"}}

SPEC: dict[str, Any] = {
    "openapi": "3.0.2",
    "info": {"title": "Test API", "version": "1.0.0"},
    "servers": [{"url": "/api"}],
    "security": [{"bearerAuth": []}],
    "paths": {
        "/tasks/{taskId}/permissions": {
            "parameters": [_parameter("taskId")],
            "get": _operation(
                "getResourceRoles",
                parameters=[
                    {"name": "q", "in": "query", "schema": {"type": "string"}},
                    {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                    {"name": "offset", "in": "query", "schema": {"type": "integer"}},
                ],
            ),
        },
        "/tasks/{taskId}/permissions/users": {
            "parameters": [_parameter("taskId")],
            "put": _operation("putUserRole", requestBody=USER_ROLE_BODY),
            "delete": _operation("deleteUserRole", parameters=[USER_QUERY]),
        },
        "/tasks/{taskId}/permissions/groups/{group}": {
            # groups may contain slashes
            "parameters": [_parameter("taskId"), _parameter("group", format="path")],
            "put": _operation("putGroupRole", requestBody=ROLE_BODY),
            "delete": _operation("deleteGroupRole"),
        },
        "/projects/{p}/files/{f}/permissions": {
            "parameters": [_parameter("p"), _parameter("f")],
            "get": _operation("getFileRoles", __name__),
        },
        "/projects/{p}/files/{f}/permissions/users": {
            "parameters": [_parameter("p"), _parameter("f")],
            "put": _operation("putFileUserRole", __name__, requestBody=USER_ROLE_BODY),
        },
        # misconfigured: no path parameter identifies the resource
        "/permissions/users": {
            "put": _operation(
                "putUnidentifiedRole", __name__, requestBody=USER_ROLE_BODY
            ),
        },
    },
    "components": {
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "x-bearerInfoFunc": f"{__name__}.mock_token_info",
            },
        },
    },
}


def _create_app(
    tmp_path: Path,
    spec: dict[str, Any] = SPEC,
    enforce: bool = True,
    disable_auth: bool = False,
    issuers: list[Any] | None = None,
) -> Flask:
    """Create an app with an API and in-memory policies."""
    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(yaml.safe_dump(deepcopy(spec)))
    with resource_path(ACCESS_CONTROL_BASE_PATH, RESOURCE_ROLE_MODEL_FILE) as model:
        model_path = str(model)
    config = Config.model_validate(
        {
            "security": {
                "auth": {
                    "issuers": [BARE_ISSUER] if issuers is None else issuers,
                    "audience": ["foca"],
                },
                "access_control": {
                    "enabled": True,
                    "enforce": enforce,
                    "model": model_path,
                    "claim_groups": "groups",
                    "group_mapping": {ADMINS: "admin"},
                    "keep_group_subjects": True,
                },
            }
        }
    )
    cnx_app = create_connexion_app(config)
    cnx_app = register_exception_handler(cnx_app)
    cnx_app = register_openapi(
        app=cnx_app,
        specs=[
            SpecConfig.model_validate({"path": spec_file, "disable_auth": disable_auth})
        ],
        enforce_access_control=enforce,
    )
    adapter = Adapter(
        collection=mongomock.MongoClient()["access_control_db"]["policy_rules"]
    )
    for ptype, rule in POLICIES:
        adapter.save_policy_line(ptype=ptype, rule=rule)
    cnx_app.app.config["CASBIN_MODEL"] = model_path
    cnx_app.app.config["casbin_adapter"] = adapter
    return cnx_app.app


@pytest.fixture
def app(tmp_path: Path) -> Flask:
    """App with the test API and in-memory policies."""
    return _create_app(tmp_path)


def _call(
    app: Flask,
    method: str,
    path: str,
    user: str,
    role: str | None = None,
    subject: str | None = None,
) -> Response:
    """Call the test API as a user.

    Args:
        app: App.
        method: HTTP method, in lower case.
        path: Path of the request.
        user: Caller, by bearer token (cf. `TOKENS`).
        role: Role in the request body of `PUT` requests, if any.
        subject: User to grant a role to or to revoke the roles of, named in
            the request body of `PUT` requests and in the query of `DELETE`
            requests, if any.

    Returns:
        The response.
    """
    kwargs: dict[str, Any] = {"headers": {"Authorization": f"Bearer {user}"}}
    if method == "put":
        body = {} if role is None else {"role": role}
        if subject is not None:
            body["user"] = subject
        kwargs["json"] = body
    elif subject is not None:
        kwargs["params"] = {"user": subject}
    response: Response = getattr(Client(app), method)(path, **kwargs)
    return response


def _roles(app: Flask, resource: str = TASK) -> list[ResourceRole]:
    with app.app_context():
        return list_roles(resource)


class TestGetResourceRoles:
    """Tests for listing roles."""

    def test_list(self, app: Flask) -> None:
        """Owners list the roles on their resources."""
        response = _call(app, "get", f"{TASK}/permissions", "alice")
        assert response.status_code == 200
        assert response.json() == [
            {"subject_type": "user", "subject": "alice", "role": "owner"}
        ]

    def test_not_owner(self, app: Flask) -> None:
        """Others are denied by the policies."""
        assert _call(app, "get", f"{TASK}/permissions", "bob").status_code == 403

    def test_not_found(self, app: Flask) -> None:
        """Resources without owners are not found."""
        response = _call(app, "get", "/api/tasks/2/permissions", "carol")
        assert response.status_code == 404

    def test_nested_resource(self, app: Flask) -> None:
        """Resources may be identified by several path parameters."""
        response = _call(app, "get", "/api/projects/x/files/a%20b/permissions", "alice")
        assert response.status_code == 200
        assert response.json() == [
            {"subject_type": "user", "subject": "alice", "role": "owner"}
        ]


class TestResourceRolesListing:
    """Tests of paging and searching the roles of a resource."""

    @pytest.fixture(autouse=True)
    def _roles(self, app: Flask) -> None:
        """Grant roles to users and groups."""
        self.client = Client(app)
        self.app = app
        self.url = f"{TASK}/permissions"
        with app.app_context():
            adapter = app.config["casbin_adapter"]
            for subject in ("user:Bob", "user:bobby", "user:carol", "group:bob-team"):
                adapter.add_policy("g", "g2", [subject, "maintainer", TASK])

    def _get(self, **query: str) -> Any:
        """List the roles as the owner.

        Args:
            **query: Query parameters.

        Returns:
            Response.
        """
        return self.client.get(
            self.url,
            params=query,
            headers={"Authorization": "Bearer alice"},
        )

    def test_default(self) -> None:
        """Without parameters, the response is as before: all roles."""
        response = self._get()
        assert response.status_code == 200
        assert len(response.json()) == 5
        assert "Link" not in response.headers

    @pytest.mark.parametrize(
        ("q", "subjects"),
        [
            ("nobody", []),
            ("carol", ["carol"]),
            ("BOB", ["Bob", "bobby", "bob-team"]),
            ("", ["alice", "Bob", "bobby", "carol", "bob-team"]),
        ],
    )
    def test_q(self, q: str, subjects: list[str]) -> None:
        """Roles of users and groups are searched, in any case."""
        response = self._get(q=q)
        assert response.status_code == 200
        assert sorted(role["subject"] for role in response.json()) == sorted(subjects)

    @staticmethod
    def _subjects(response: Any) -> list[str]:
        """Get the subjects of a response.

        Args:
            response: Response.

        Returns:
            Subjects, in the order of the response.
        """
        return [role["subject"] for role in response.json()]

    def test_page(self) -> None:
        """Pages are sorted, and hold what they should, with no overlap."""
        first = self._get(limit="2")
        second = self._get(limit="2", offset="2")
        third = self._get(limit="2", offset="4")
        assert first.status_code == second.status_code == third.status_code == 200
        assert self._subjects(first) == ["bob-team", "Bob"]
        assert self._subjects(second) == ["alice", "bobby"]
        assert self._subjects(third) == ["carol"]
        assert "Link" not in first.headers

    def test_offset_only(self) -> None:
        """An offset alone asks for a page, of the default size."""
        response = self._get(offset="4")
        assert self._subjects(response) == ["carol"]

    def test_limit_only(self) -> None:
        """A limit alone asks for the first page."""
        assert self._subjects(self._get(limit="1")) == ["bob-team"]

    def test_limit_reduced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The limit has a maximum."""
        monkeypatch.setattr(
            module,
            "get_page",
            lambda offset, limit: pagination.get_page(offset, limit, max_limit=3),
        )
        assert len(self._get(limit="100000").json()) == 3

    def test_default_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without a limit, a page has the default size."""
        monkeypatch.setattr(
            module,
            "get_page",
            lambda offset, limit: pagination.get_page(offset, limit, default_limit=3),
        )
        assert len(self._get(offset="0").json()) == 3

    def test_service_client(self, app: Flask) -> None:
        """Service clients are searched, too."""
        with app.app_context():
            app.config["casbin_adapter"].add_policy(
                "g", "g2", ["client:worker", "maintainer", TASK]
            )
        assert self._subjects(self._get(q="work")) == ["worker"]

    @pytest.mark.parametrize(
        "schema", [{"type": "integer"}, {"type": "array", "items": {"type": "string"}}]
    )
    def test_q_of_other_type(self, tmp_path: Path, schema: dict[str, Any]) -> None:
        """A `q` declared with another type is refused, instead of failing."""
        spec = _spec_with(
            "/tasks/{taskId}/permissions",
            "get",
            parameters=[{"name": "q", "in": "query", "schema": schema}],
        )
        response = Client(_create_app(tmp_path, spec)).get(
            f"{TASK}/permissions?q=5",
            headers={"Authorization": "Bearer alice"},
        )
        assert response.status_code == 400

    @pytest.mark.parametrize("name", ["q", "limit", "offset"])
    def test_path_parameter_names(self, tmp_path: Path, name: str) -> None:
        """Path parameters of these names only name the resource."""
        spec = deepcopy(SPEC)
        spec["paths"]["/tasks/{" + name + "}/permissions"] = {
            "parameters": [_parameter(name)],
            "get": _operation("getResourceRoles"),
        }
        del spec["paths"]["/tasks/{taskId}/permissions"]
        app = _create_app(tmp_path, spec)
        with app.app_context():
            app.config["casbin_adapter"].add_policy(
                "g", "g2", ["user:bob", "maintainer", TASK]
            )
        response = Client(app).get(
            f"{TASK}/permissions", headers={"Authorization": "Bearer alice"}
        )
        assert response.status_code == 200
        assert sorted(self._subjects(response)) == ["alice", "bob"]

    def test_offset_beyond_end(self) -> None:
        """A page beyond the end is empty."""
        response = self._get(offset="50")
        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.parametrize("query", [{"limit": "0"}, {"offset": "-1"}])
    def test_invalid(self, query: dict[str, str]) -> None:
        """Invalid values are refused."""
        assert self._get(**query).status_code == 400

    def test_links(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pages have links with the right values, if the app has a public URL."""
        monkeypatch.setattr(
            _get_app_config(self.app).server, "public_url", "https://api.example.org"
        )
        response = self._get(limit="1", offset="1", q="b")
        assert response.status_code == 200
        link = response.headers["Link"]
        base = f"https://api.example.org{self.url}"
        for rel, offset in (("first", 0), ("prev", 0), ("next", 2), ("last", 2)):
            assert any(
                base in part
                and f'rel="{rel}"' in part
                and f"offset={offset}" in part
                and "limit=1" in part
                and "q=b" in part
                for part in link.split(", ")
            ), f"{rel}: {link}"

    def test_filter_before_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The page and its links are those of the matching roles."""
        monkeypatch.setattr(
            _get_app_config(self.app).server, "public_url", "https://api.example.org"
        )
        response = self._get(q="bob", limit="2")
        assert self._subjects(response) == ["bob-team", "Bob"]
        assert 'rel="next"' in response.headers["Link"]
        response = self._get(q="carol", limit="2")
        assert self._subjects(response) == ["carol"]
        assert 'rel="next"' not in response.headers["Link"]


USERS = f"{TASK}/permissions/users"


class TestUserRoles:
    """Tests for granting and revoking roles of users."""

    def test_grant_and_revoke(self, app: Flask) -> None:
        """Owners grant and revoke roles of users named in body and query.

        Connexion passes the caller to the controllers as `user`, too; the
        user named in the query is the one whose roles are revoked.
        """
        response = _call(app, "put", USERS, "alice", "maintainer", subject="bob")
        assert response.status_code == 200
        assert response.json() == {
            "subject_type": "user",
            "subject": "bob",
            "role": "maintainer",
        }
        assert ResourceRole("user", "bob", "maintainer") in _roles(app)
        response = _call(app, "delete", USERS, "alice", subject="bob")
        assert response.status_code == 200
        assert response.json() == "bob"
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]
        assert _call(app, "delete", USERS, "alice", subject="bob").status_code == 404

    def test_nested_resource(self, app: Flask) -> None:
        """Roles are granted on resources with several path parameters."""
        path = "/api/projects/x/files/a%20b/permissions/users"
        response = _call(app, "put", path, "alice", "owner", subject="bob")
        assert response.status_code == 200
        assert ResourceRole("user", "bob", "owner") in _roles(app, FILE)

    @pytest.mark.parametrize("role", ["admin", None])
    def test_invalid_role(self, app: Flask, role: str | None) -> None:
        """Only configured roles are granted."""
        response = _call(app, "put", USERS, "alice", role, subject="bob")
        assert response.status_code == 400
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_missing_user(self, app: Flask) -> None:
        """Requests must name a user."""
        assert _call(app, "put", USERS, "alice", "owner").status_code == 400
        assert _call(app, "delete", USERS, "alice").status_code == 400
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_refused_values_not_logged(
        self, app: Flask, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Refused grants are logged at INFO without the client's values.

        Neither in the message nor in the traceback of the response's
        exception.
        """
        with caplog.at_level("DEBUG", logger="foca"):
            response = _call(
                app, "put", USERS, "alice", "s3cr3t-role", subject="s3cr3t-user"
            )
            assert response.status_code == 400
        logged = [
            (record.levelno, record.name, caplog.handler.format(record))
            for record in caplog.records
        ]
        assert any(
            "not granted to a user" in text
            for level, _, text in logged
            if level == logging.INFO
        )
        for value in ["s3cr3t-role", "s3cr3t-user"]:
            assert not any(
                value in text for level, _, text in logged if level >= logging.INFO
            )
            assert any(
                value in text for level, _, text in logged if level == logging.DEBUG
            )

    def test_invalid_subject(self, app: Flask) -> None:
        """Subjects that cannot be stored in rules are rejected."""
        assert _call(
            app, "put", USERS, "alice", "owner", subject="a,b"
        ).status_code == (400)
        assert _call(app, "delete", USERS, "alice", subject="a,b").status_code == 404

    def test_last_owner(self, app: Flask) -> None:
        """The last owner can't be downgraded or removed."""
        response = _call(app, "put", USERS, "alice", "maintainer", subject="alice")
        assert response.status_code == 409
        response = _call(app, "delete", USERS, "alice", subject="alice")
        assert response.status_code == 409
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_not_found(self, app: Flask) -> None:
        """Roles are not granted on resources without owners."""
        path = "/api/tasks/2/permissions/users"
        assert _call(app, "put", path, "carol", "owner", subject="bob").status_code == (
            404
        )
        assert _call(app, "delete", path, "carol", subject="bob").status_code == 404
        assert _roles(app, "/api/tasks/2") == []

    @pytest.mark.parametrize("subject_type", ["user", "group"])
    def test_existence_checked(self, app: Flask, subject_type: SubjectType) -> None:
        """Roles granted on resources deleted meanwhile are revoked again.

        Apps pass existence checks via wrappers of the controllers.
        """
        put = getattr(ownership_server, f"put{subject_type.capitalize()}Role")
        if subject_type == "user":
            path = USERS
            body = {"role": "maintainer", "user": "devs"}
        else:
            path = f"{TASK}/permissions/groups/devs"
            body = {"role": "maintainer"}
        with request_context(path, method="PUT", app=app):
            setattr(g, _ENFORCED_MARK, request._get_current_object())  # type: ignore[attr-defined]
            # token info, as set by Connexion
            request_ctx.connexion_context = {  # type: ignore[attr-defined]
                "token_info": mock_token_info("alice")
            }
            with pytest.raises(NotFound):
                put(body=body, exists=lambda: False)
            assert ResourceRole(subject_type, "devs", "maintainer") not in _roles(app)
            put(body=body, exists=lambda: True)
        assert _roles(app)[-1] == ResourceRole(subject_type, "devs", "maintainer")

    def test_existence_checked_on_restore(self, app: Flask) -> None:
        """Owners restored on resources deleted meanwhile are revoked again."""
        with (
            request_context(USERS, method="DELETE", app=app, params={"user": "alice"}),
            mock.patch.object(ownership, "_check_other_owners"),
            pytest.raises(NotFound),
        ):
            setattr(g, _ENFORCED_MARK, request._get_current_object())  # type: ignore[attr-defined]
            ownership_server.deleteUserRole(exists=lambda: False)
        assert _roles(app) == []

    def test_raw_not_found_skips_restore(self, app: Flask) -> None:
        """Owners aren't restored if a check raises Werkzeug's `NotFound`."""

        def gone() -> bool:
            raise NotFound

        with (
            app.app_context(),
            mock.patch.object(ownership, "_check_other_owners"),
            mock.patch.object(ownership, "_restore_owner_if_none") as restore,
            pytest.raises(NotFound),
        ):
            ownership.grant_role(TASK, "alice", "maintainer", exists=gone)
        restore.assert_not_called()

    def test_failing_check_on_restore(self, app: Flask) -> None:
        """Restored owners are kept if checking the resource fails."""

        def fail() -> bool:
            raise RuntimeError("database not available")

        with (
            request_context(USERS, method="DELETE", app=app, params={"user": "alice"}),
            mock.patch.object(ownership, "_check_other_owners"),
            pytest.raises(RuntimeError),
        ):
            ownership_server.deleteUserRole(exists=fail)
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_failing_check_on_repeated_grant(self, app: Flask) -> None:
        """Roles granted before are kept if checking the resource fails."""

        def fail() -> bool:
            raise RuntimeError("database not available")

        with request_context(USERS, method="PUT", app=app):
            # token info, as set by Connexion
            request_ctx.connexion_context = {  # type: ignore[attr-defined]
                "token_info": mock_token_info("alice")
            }
            with pytest.raises(RuntimeError):
                ownership_server.putUserRole(
                    body={"role": "owner", "user": "alice"}, exists=fail
                )
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_deleted_during_grant(self, app: Flask) -> None:
        """Resources deleted while granting a role are not found."""
        grant_role = ownership_server.grant_role

        def delete_then_grant(resource: str, *args: Any, **kwargs: Any) -> Any:
            with app.app_context():
                remove_resource(resource)
            return grant_role(resource, *args, **kwargs)

        with mock.patch.object(ownership_server, "grant_role", delete_then_grant):
            response = _call(app, "put", USERS, "alice", "maintainer", subject="bob")
            assert response.status_code == 404
        assert _roles(app) == []

    @pytest.mark.parametrize("body", [None, [], "owner", {"role": 1}, {}])
    def test_invalid_body(self, body: Any) -> None:
        """Bodies must be objects with a role."""
        with pytest.raises(BadRequest):
            ownership_server._get_role(body)

    @pytest.mark.parametrize(
        "body", [None, [], "bob", {"user": 1}, {"user": ""}, {"role": "owner"}]
    )
    def test_body_without_user(self, body: Any) -> None:
        """Bodies must be objects with a user (a non-empty string)."""
        with pytest.raises(BadRequest, match="must name a user"):
            ownership_server._get_user_from_body(body)

    @pytest.mark.parametrize(
        "params", [{}, {"user": ""}, [("user", "bob"), ("user", "carol")]]
    )
    def test_query_without_user(self, app: Flask, params: Any) -> None:
        """Queries must name exactly one user, not empty."""
        with (
            request_context(USERS, method="DELETE", app=app, params=params),
            pytest.raises(BadRequest, match="must name a user"),
        ):
            ownership_server._get_user_from_query()

    def test_user_from_query(self, app: Flask) -> None:
        """The user is taken from the query, not from arguments."""
        with request_context(
            USERS, method="DELETE", app=app, params={"user": "a/b|c?d&e=f%2F"}
        ):
            assert ownership_server._get_user_from_query() == "a/b|c?d&e=f%2F"

    def test_caller_argument_ignored(self, app: Flask) -> None:
        """The caller, passed by Connexion as `user`, is not the user revoked.

        As wrappers pass their arguments on, `user` holds the caller.
        """
        with app.app_context():
            app.config["casbin_adapter"].save_policy_line(
                ptype="g2", rule=["user:bob", "maintainer", TASK]
            )
        with request_context(USERS, method="DELETE", app=app, params={"user": "bob"}):
            setattr(g, _ENFORCED_MARK, request._get_current_object())  # type: ignore[attr-defined]
            assert ownership_server.deleteUserRole(user="alice", taskId="1") == "bob"
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_owner_granted_again(self, app: Flask) -> None:
        """Owners may be granted the owner role again."""
        response = _call(app, "put", USERS, "alice", "owner", subject="alice")
        assert response.status_code == 200
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]


class TestNamespacedUsers:
    """Tests for users of several issuers, namespaced by issuer."""

    @pytest.mark.parametrize(
        "user",
        [
            f"{OTHER_ISSUER}|alice",
            # reserved characters and percent-encodings stay as they are
            f"{OTHER_ISSUER}|a//b|c:d?e&f=g%2F#h",
        ],
        ids=["issuer", "reserved-characters"],
    )
    def test_grant_and_revoke(self, tmp_path: Path, user: str) -> None:
        """Namespaced users, with slashes and `|`, are granted and revoked.

        Without `format: path` routes or `*` in rules, also with the app's
        URL map merging slashes (Werkzeug's default), as users are not in
        the path.
        """
        app = _create_app(
            tmp_path, issuers=[{"issuer": ISSUER, "namespace": ""}, OTHER_ISSUER]
        )
        assert app.url_map.merge_slashes
        # the bare `user:alice` of the first issuer owns the task, the user of
        # the same subject of the other issuer does not
        assert _call(app, "get", f"{TASK}/permissions", "alice").status_code == 200
        assert (
            _call(app, "get", f"{TASK}/permissions", "other-alice").status_code == 403
        )
        response = _call(app, "put", USERS, "alice", "maintainer", subject=user)
        assert response.status_code == 200
        assert response.json() == {
            "subject_type": "user",
            "subject": user,
            "role": "maintainer",
        }
        assert ResourceRole("user", user, "maintainer") in _roles(app)
        response = _call(app, "delete", USERS, "alice", subject=user)
        assert response.status_code == 200
        assert response.json() == user
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]
        # bare subjects that look namespaced are not identified
        response = _call(app, "get", f"{TASK}/permissions", "pipe")
        assert response.status_code == 401

    def test_unknown_user(self, tmp_path: Path) -> None:
        """Roles are not granted to users of no trusted issuer (400)."""
        app = _create_app(
            tmp_path, issuers=[{"issuer": ISSUER, "namespace": ""}, OTHER_ISSUER]
        )
        path = f"{TASK}/permissions/users/other|bob"
        response = _call(app, "put", path, "alice", "maintainer")
        assert response.status_code == 400
        # coded as by `POST /permissions`, at the subject's path parameter
        assert response.json()["code"] == "invalid-request"
        [error] = response.json()["errors"]
        assert error["code"] == "unknown-user"
        assert error["parameter"] == "userId"
        assert "namespace" in error["detail"]
        assert "bob" not in error["detail"]
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]
        # whatever the name of the subject's path parameter
        path = f"{FILE}/permissions/users/other|bob"
        response = _call(app, "put", path, "alice", "maintainer")
        assert response.status_code == 400
        assert response.json()["errors"][0]["parameter"] == "u"


class TestRoutes:
    """Tests for taking resources from routes."""

    def test_misconfigured_route(self, app: Flask) -> None:
        """Routes must identify the resource by a path parameter."""
        path = "/api/permissions/users"
        assert _call(app, "put", path, "alice", "owner", subject="bob").status_code == (
            500
        )
        with (
            request_context(path, method="PUT", app=app),
            pytest.raises(RuntimeError, match="no path parameter"),
        ):
            ownership_server._get_resource(with_subject=False)

    @pytest.mark.parametrize("suffix", ["", "/"], ids=["plain", "trailing-slash"])
    def test_user_in_path_refused(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, suffix: str
    ) -> None:
        """Routes naming the user in the path, as before 0.23.0, are refused.

        Otherwise, the path up to the user would be taken as the resource,
        on which admins could grant the first owner.
        """
        spec = deepcopy(SPEC)
        spec["paths"][f"/tasks/{{taskId}}/permissions/users/{{userId}}{suffix}"] = {
            "parameters": [_parameter("taskId"), _parameter("userId")],
            "put": _operation("putOldUserRole", __name__, requestBody=USER_ROLE_BODY),
            "delete": _operation("deleteOldUserRole", __name__),
        }
        app = _create_app(tmp_path, spec)
        with app.app_context():
            app.config["casbin_adapter"].save_policy_line(
                ptype="p",
                rule=["*", "/api/tasks/:id/permissions/users/*", "(PUT)|(DELETE)"],
            )
        path = f"{USERS}/bob{suffix}"
        with (
            mock.patch.object(ownership_server, "grant_role") as grant,
            mock.patch.object(ownership_server, "revoke_roles") as revoke,
            caplog.at_level("ERROR"),
        ):
            response = _call(app, "put", path, "carol", "owner", subject="bob")
            assert response.status_code == 500
            response = _call(app, "delete", path, "alice", subject="bob")
            assert response.status_code == 500
        grant.assert_not_called()
        revoke.assert_not_called()
        refusals = [r for r in caplog.records if "ends with a path" in r.getMessage()]
        assert len(refusals) == 2

    @pytest.mark.parametrize(
        "path,refused",
        [
            ("/tasks/{taskId}/permissions/users", False),
            ("/tasks/{taskId}/permissions/users/{userId}", True),
            ("/tasks/{taskId}/permissions/users/{userId}/", True),
            ("/tasks/{taskId}/permissions/users/{userId}/roles", False),
        ],
    )
    def test_check_user_route(self, tmp_path: Path, path: str, refused: bool) -> None:
        """Only routes ending in a path parameter (and slashes) are refused."""
        spec = deepcopy(SPEC)
        parameters = [_parameter("taskId")]
        if "{userId}" in path:
            parameters.append(_parameter("userId"))
        spec["paths"] = {
            path: {
                "parameters": parameters,
                "put": _operation("putUserRole", requestBody=USER_ROLE_BODY),
            }
        }
        app = _create_app(tmp_path, spec)
        request_path = "/api" + path.format(taskId="1", userId="bob")
        with request_context(request_path, method="PUT", app=app):
            if refused:
                with pytest.raises(RuntimeError, match="ends with a path parameter"):
                    ownership_server._check_user_route()
            else:
                ownership_server._check_user_route()

    def test_misconfigured_group_route(self, app: Flask) -> None:
        """Routes must identify the resource besides the group."""
        with (
            request_context(USERS, method="PUT", app=app),
            pytest.raises(RuntimeError, match="no path parameter"),
        ):
            ownership_server._get_resource(with_subject=True)

    def test_unrouted_request(self, app: Flask) -> None:
        """Requests must be routed."""
        with (
            request_context("/unknown", app=app),
            pytest.raises(RuntimeError, match="not routed"),
        ):
            ownership_server._get_resource(with_subject=False)


def putWrappedUserRole(**kwargs: Any) -> dict[str, str]:
    """Wrap a controller, as apps do to pass existence checks."""
    return ownership_server.putUserRole(**kwargs)


def _spec_with(path: str, method: str, **fields: Any) -> dict[str, Any]:
    """Copy the test API, adding fields to one of its operations."""
    spec = deepcopy(SPEC)
    spec["paths"][path][method].update(fields)
    return spec


USER_ROLE = "/tasks/{taskId}/permissions/users"
USER_ROUTE = "PUT /api/tasks/<taskId>/permissions/users (putUserRole)"


# Tasks that exist, as an app would know
EXISTING_TASKS = {"1", "7"}
OWNERLESS = "/api/tasks/7"


def _task_exists(taskId: str) -> Callable[[], bool]:
    """Build an existence check of a task, as apps pass to the controllers."""
    return lambda: taskId in EXISTING_TASKS


def getTaskRoles(**kwargs: Any) -> Any:
    """List roles, with an existence check."""
    return ownership_server.getResourceRoles(
        exists=_task_exists(kwargs["taskId"]), **kwargs
    )


def putTaskUserRole(**kwargs: Any) -> Any:
    """Grant a role to a user, with an existence check."""
    return ownership_server.putUserRole(exists=_task_exists(kwargs["taskId"]), **kwargs)


def deleteTaskUserRole(**kwargs: Any) -> Any:
    """Revoke the roles of a user, with an existence check."""
    return ownership_server.deleteUserRole(
        exists=_task_exists(kwargs["taskId"]), **kwargs
    )


def putTaskGroupRole(**kwargs: Any) -> Any:
    """Grant a role to a group, with an existence check."""
    return ownership_server.putGroupRole(
        exists=_task_exists(kwargs["taskId"]), **kwargs
    )


class TestOwnerlessResources:
    """Tests for admins managing resources that have no owner yet."""

    @pytest.fixture
    def wrapped(self, tmp_path: Path) -> Flask:
        """App whose role operations pass existence checks."""
        spec = deepcopy(SPEC)
        paths = spec["paths"]
        for path, method, name in (
            ("/tasks/{taskId}/permissions", "get", "getTaskRoles"),
            (USER_ROLE, "put", "putTaskUserRole"),
            (USER_ROLE, "delete", "deleteTaskUserRole"),
            ("/tasks/{taskId}/permissions/groups/{group}", "put", "putTaskGroupRole"),
        ):
            paths[path][method]["operationId"] = f"{__name__}.{name}"
        return _create_app(tmp_path, spec)

    def test_admin_lists(self, wrapped: Flask) -> None:
        """Admins list the (no) roles of an existing resource."""
        response = _call(wrapped, "get", f"{OWNERLESS}/permissions", "carol")
        assert response.status_code == 200
        assert response.json() == []

    def test_admin_grants_first_owner(self, wrapped: Flask) -> None:
        """Admins assign the first owner, who can then manage the resource."""
        path = f"{OWNERLESS}/permissions/users"
        response = _call(wrapped, "put", path, "carol", "owner", subject="bob")
        assert response.status_code == 200
        assert _roles(wrapped, OWNERLESS) == [ResourceRole("user", "bob", "owner")]
        response = _call(wrapped, "get", f"{OWNERLESS}/permissions", "bob")
        assert response.status_code == 200

    def test_admin_grants_group_owner(self, wrapped: Flask) -> None:
        """Groups can be the first owner, too."""
        path = f"{OWNERLESS}/permissions/groups/devs"
        response = _call(wrapped, "put", path, "carol", "owner")
        assert response.status_code == 200
        assert _roles(wrapped, OWNERLESS) == [ResourceRole("group", "devs", "owner")]

    def test_other_role_needs_owner(self, wrapped: Flask) -> None:
        """The first role is `owner`; others are refused as for any resource."""
        path = f"{OWNERLESS}/permissions/users"
        response = _call(wrapped, "put", path, "carol", "maintainer", subject="bob")
        assert response.status_code == 400
        assert _roles(wrapped, OWNERLESS) == []

    def test_admin_revokes_after_first_owner(self, wrapped: Flask) -> None:
        """Leftover roles are revoked once the resource has an owner."""
        with wrapped.app_context():
            wrapped.config["casbin_adapter"].save_policy_line(
                ptype="g2", rule=["user:dave", "maintainer", OWNERLESS]
            )
        path = f"{OWNERLESS}/permissions/users"
        response = _call(wrapped, "get", f"{OWNERLESS}/permissions", "carol")
        assert response.json() == [
            {"subject_type": "user", "subject": "dave", "role": "maintainer"}
        ]
        response = _call(wrapped, "delete", path, "carol", subject="dave")
        assert response.status_code == 404
        response = _call(wrapped, "put", path, "carol", "owner", subject="bob")
        assert response.status_code == 200
        response = _call(wrapped, "delete", path, "carol", subject="dave")
        assert response.status_code == 200

    @pytest.mark.parametrize("user", ["alice", "bob"])
    def test_others_forbidden(self, wrapped: Flask, user: str) -> None:
        """Others are refused by policies, as they have no role on it."""
        path = f"{OWNERLESS}/permissions"
        assert _call(wrapped, "get", path, user).status_code == 403
        path = f"{OWNERLESS}/permissions/users"
        response = _call(wrapped, "put", path, user, "owner", subject=user)
        assert response.status_code == 403
        assert _roles(wrapped, OWNERLESS) == []

    def test_non_admin_allowed_by_policies_not_found(self, tmp_path: Path) -> None:
        """Callers that policies let through, but no admins, get `404`."""
        spec = deepcopy(SPEC)
        spec["paths"]["/tasks/{taskId}/permissions"]["get"]["operationId"] = (
            f"{__name__}.getTaskRoles"
        )
        app = _create_app(tmp_path, spec)
        with app.app_context():
            adapter = app.config["casbin_adapter"]
            adapter.save_policy_line(
                ptype="p", rule=["user:bob", f"{OWNERLESS}/permissions", "GET"]
            )
        check = mock.Mock(return_value=True)
        with mock.patch(f"{__name__}._task_exists", return_value=check):
            response = _call(app, "get", f"{OWNERLESS}/permissions", "bob")
        assert response.status_code == 404
        check.assert_not_called()

    def test_missing_resource_not_found(self, wrapped: Flask) -> None:
        """Admins get `404` for resources that don't exist."""
        assert (
            _call(wrapped, "get", "/api/tasks/8/permissions", "carol").status_code
            == 404
        )
        path = "/api/tasks/8/permissions/users"
        response = _call(wrapped, "put", path, "carol", "owner", subject="bob")
        assert response.status_code == 404
        assert _roles(wrapped, "/api/tasks/8") == []

    def test_without_existence_check_not_found(self, app: Flask) -> None:
        """Without an existence check, resources without owners aren't found."""
        path = f"{OWNERLESS}/permissions"
        assert _call(app, "get", path, "carol").status_code == 404
        path = f"{OWNERLESS}/permissions/users"
        response = _call(app, "put", path, "carol", "owner", subject="bob")
        assert response.status_code == 404

    def test_resource_with_roles_unchanged(self, wrapped: Flask) -> None:
        """Resources with owners work as before, without calling the check."""
        check = mock.Mock(return_value=True)
        with mock.patch(f"{__name__}._task_exists", return_value=check):
            response = _call(wrapped, "get", f"{TASK}/permissions", "alice")
            assert response.status_code == 200
            assert response.json() == [
                {"subject_type": "user", "subject": "alice", "role": "owner"}
            ]
            response = _call(wrapped, "get", f"{TASK}/permissions", "carol")
            assert response.status_code == 200
        check.assert_not_called()

    def test_deleted_during_grant(self, wrapped: Flask) -> None:
        """A role granted while the resource is deleted is revoked again."""
        calls: list[int] = []

        def _exists_once() -> bool:
            calls.append(1)
            return len(calls) == 1

        with mock.patch(f"{__name__}._task_exists", return_value=_exists_once):
            path = f"{OWNERLESS}/permissions/users"
            response = _call(wrapped, "put", path, "carol", "owner", subject="bob")
            assert response.status_code == 404
        assert _roles(wrapped, OWNERLESS) == []


class TestEnforcementRequired:
    """Tests for refusing operations that do not enforce policies."""

    @pytest.mark.parametrize(
        "enforce,disable_auth",
        [(False, False), (True, True)],
        ids=["not-enforced", "disable-auth"],
    )
    def test_startup_refused(
        self, tmp_path: Path, enforce: bool, disable_auth: bool
    ) -> None:
        """Apps routing unenforced operations to the controllers don't start.

        All such operations are named, also those routed to aliases.
        """
        with pytest.raises(ValueError, match="not enforced") as exc_info:
            _create_app(tmp_path, SPEC, enforce=enforce, disable_auth=disable_auth)
        message = str(exc_info.value)
        assert USER_ROUTE in message
        assert "GET /api/tasks/<taskId>/permissions (getResourceRoles)" in message
        assert "PUT /api/projects/<p>/files/<f>/permissions/users " in message

    @pytest.mark.parametrize(
        "fields",
        [{"security": []}, {"security": [{}]}, {"x-foca-access-control": False}],
        ids=["no-security", "anonymous", "opt-out"],
    )
    def test_startup_refused_for_operation(
        self, tmp_path: Path, fields: dict[str, Any]
    ) -> None:
        """Only the operations that do not enforce policies are named."""
        with pytest.raises(ValueError, match="not enforced") as exc_info:
            _create_app(tmp_path, _spec_with(USER_ROLE, "put", **fields))
        message = str(exc_info.value)
        assert USER_ROUTE in message
        assert "DELETE" not in message
        assert "getResourceRoles" not in message

    def test_startup_refused_for_head(self, tmp_path: Path) -> None:
        """Operations of methods that Flask also adds itself are named."""
        spec = deepcopy(SPEC)
        spec["paths"][USER_ROLE]["head"] = _operation(
            "headUserRole", __name__, security=[]
        )
        with pytest.raises(ValueError, match="not enforced") as exc_info:
            _create_app(tmp_path, spec)
        message = str(exc_info.value)
        assert "HEAD /api/tasks/<taskId>/permissions/users " in message
        assert "OPTIONS" not in message

    def test_request_refused(self, tmp_path: Path) -> None:
        """Wrappers of the controllers refuse unenforced requests."""
        spec = deepcopy(SPEC)
        spec["paths"] = {
            USER_ROLE: {
                "parameters": [_parameter("taskId")],
                "put": _operation(
                    "putWrappedUserRole",
                    __name__,
                    requestBody=USER_ROLE_BODY,
                    security=[],
                ),
            }
        }
        app = _create_app(tmp_path, spec)
        with mock.patch.object(ownership_server.logger, "error") as error:
            response = _call(app, "put", USERS, "mallory", "owner", subject="mallory")
            assert response.status_code == 500
        assert "not enforced" in str(error.call_args)
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_enforced_wrapper(self, tmp_path: Path) -> None:
        """Wrappers of the controllers serve enforced requests."""
        spec = _spec_with(
            USER_ROLE, "put", operationId=f"{__name__}.putWrappedUserRole"
        )
        app = _create_app(tmp_path, spec)
        response = _call(app, "put", USERS, "bob", "owner", subject="bob")
        assert response.status_code == 403
        response = _call(app, "put", USERS, "alice", "owner", subject="bob")
        assert response.status_code == 200
        assert ResourceRole("user", "bob", "owner") in _roles(app)

    def test_unrouted_call(self, app: Flask) -> None:
        """Calls outside of routed requests are refused."""
        with (
            request_context("/unknown", method="PUT", app=app),
            pytest.raises(RuntimeError, match="not enforced"),
        ):
            ownership_server.putUserRole(body={"role": "owner", "user": "bob"})


class TestGroupRoles:
    """Tests for granting and revoking roles of groups."""

    def test_member(self, app: Flask) -> None:
        """Members grant and revoke roles of their groups, also with slashes."""
        path = f"{TASK}/permissions/groups/ops/team"
        response = _call(app, "put", path, "alice", "owner")
        assert response.status_code == 200
        assert response.json() == {
            "subject_type": "group",
            "subject": "ops/team",
            "role": "owner",
        }
        assert ResourceRole("group", "ops/team", "owner") in _roles(app)
        response = _call(app, "delete", path, "alice")
        assert response.status_code == 200
        assert response.json() == "ops/team"
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]

    def test_not_member(self, app: Flask, caplog: pytest.LogCaptureFixture) -> None:
        """Owners may only grant roles to groups they are members of.

        The group, a value of the client, is logged at DEBUG only.
        """
        path = f"{TASK}/permissions/groups/auditors"
        with caplog.at_level("DEBUG", logger="foca"):
            assert _call(app, "put", path, "alice", "maintainer").status_code == 403
        assert _roles(app) == [ResourceRole("user", "alice", "owner")]
        refused = [r for r in caplog.records if "not granted" in r.getMessage()]
        infos = [r.getMessage() for r in refused if r.levelno >= logging.INFO]
        assert infos
        assert all("auditors" not in message for message in infos)
        assert any(
            r.levelno == logging.DEBUG and "auditors" in r.getMessage() for r in refused
        )

    def test_owner_without_groups(self, app: Flask) -> None:
        """Owners without group claim may not grant roles to groups."""
        path = "/api/tasks/3/permissions/groups/devs"
        assert _call(app, "put", path, "bob", "maintainer").status_code == 403

    def test_admin(self, app: Flask) -> None:
        """Admins grant roles to any group, and owners revoke them."""
        path = f"{TASK}/permissions/groups/auditors"
        assert _call(app, "put", path, "carol", "maintainer").status_code == 200
        assert _call(app, "delete", path, "alice").status_code == 200

    def test_errors(self, app: Flask) -> None:
        """Groups get the same errors as users."""
        path = f"{TASK}/permissions/groups/devs"
        assert _call(app, "delete", path, "alice").status_code == 404
        assert _call(app, "put", path, "alice", "admin").status_code == 400
        missing = "/api/tasks/2/permissions/groups/devs"
        assert _call(app, "put", missing, "carol", "owner").status_code == 404
        # the group is the last owner
        assert _call(app, "put", path, "alice", "owner").status_code == 200
        response = _call(app, "delete", USERS, "alice", subject="alice")
        assert response.status_code == 200
        assert _call(app, "put", path, "alice", "maintainer").status_code == 409
        assert _call(app, "delete", path, "alice").status_code == 409


@pytest.mark.parametrize("log_traffic", [True, False])
@pytest.mark.parametrize(
    "method,path,role,subject",
    [
        ("get", f"{TASK}/permissions", None, None),
        ("put", USERS, "maintainer", "bob"),
        ("delete", USERS, None, "bob"),
        ("put", f"{TASK}/permissions/groups/devs", "maintainer", None),
        ("delete", f"{TASK}/permissions/groups/devs", None, None),
    ],
)
def test_traffic_logged(
    app: Flask,
    log_traffic: bool,
    method: str,
    path: str,
    role: str | None,
    subject: str | None,
) -> None:
    """Controllers log traffic as the permissions API does, if enabled."""
    _get_app_config(app).security.access_control.log_traffic = log_traffic
    with mock.patch("foca.utils.logging.logger") as logger:
        _call(app, method, path, "alice", role, subject=subject)
    messages = [str(call) for call in logger.log.call_args_list]
    assert any("Incoming request" in message for message in messages) is log_traffic
