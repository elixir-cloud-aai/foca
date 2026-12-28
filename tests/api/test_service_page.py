"""Tests of the service page, in apps created from configuration files."""

import re
from base64 import b64encode
from collections.abc import Callable
from functools import wraps
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from werkzeug.test import Client as WsgiClient
from yaml import safe_dump

from foca import Foca
from foca.api.service_info import getServiceInfo
from foca.config.config_parser import deep_merge
from foca.errors import Forbidden
from foca.security.access_control.enforcement import enforce_access_control
from foca.testing import Client
from foca.testing.issuer import Issuer
from foca.utils.urls import _get_apis
from tests.test_files.service_info_data import SERVICE, service

SCHEME = {
    "type": "http",
    "scheme": "bearer",
    "x-bearerInfoFunc": "foca.security.auth.validate_token",
}
SPEC: dict[str, Any] = {
    "openapi": "3.0.2",
    "info": {"title": "Pets & more", "version": "1.0.0"},
    "servers": [{"url": "/pets/v1"}],
    "components": {"securitySchemes": {"bearer": SCHEME}},
    "security": [{"bearer": []}],
    "paths": {
        "/service-info": {
            "get": {
                "operationId": "getServiceInfo",
                "x-openapi-router-controller": "foca.api.service_info",
                "security": [],
                "responses": {"200": {"description": "Service info"}},
            }
        },
        "/pets": {
            "get": {
                "operationId": "listPets",
                "x-openapi-router-controller": "tests.api.controllers",
                "responses": {"200": {"description": "Pets"}},
            }
        },
    },
}
# Paths compared with and without the page
API_PATHS = ["/service-info", "/pets", "/openapi.json", "/ui/", "/unknown"]


class Page(HTMLParser):
    """Elements of a page.

    Attributes:
        tags: Tags and attributes, in order.
        links: Text of links by target.
        style: Content of the style element.
        text: Visible text.
    """

    def __init__(self, html: str) -> None:
        """Parse a page.

        Args:
            html: The page.
        """
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.links: dict[str, str] = {}
        self.style = ""
        self.text = ""
        self._open: list[str] = []
        self._target: str | None = None
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Remember an element.

        Args:
            tag: Tag.
            attrs: Attributes.
        """
        self.tags.append((tag, dict(attrs)))
        self._open.append(tag)
        if tag == "a":
            self._target = str(dict(attrs)["href"])
            self.links[self._target] = ""

    def handle_endtag(self, tag: str) -> None:
        """Forget the element that ends.

        Args:
            tag: Tag.
        """
        self._open.append("")
        if tag == "a":
            self._target = None

    def handle_data(self, data: str) -> None:
        """Remember text.

        Args:
            data: Text.
        """
        if self._open and self._open[-1] == "style":
            self.style += data
            return
        self.text += data
        if self._target is not None:
            self.links[self._target] += data

    def get_all(self, tag: str) -> list[dict[str, str | None]]:
        """Get the attributes of all elements with a tag.

        Args:
            tag: Tag.

        Returns:
            Attributes of each.
        """
        return [attrs for name, attrs in self.tags if name == tag]


def _create_app(
    tmp_path: Path,
    page: dict[str, Any] | None,
    spec: dict[str, Any] | None = None,
    **conf: Any,
) -> Any:
    """Create an app with an API that serves the service info to anyone.

    Args:
        tmp_path: Directory for the files of the app.
        page: Config section `service_page`; left out if `None`.
        spec: Changes of the API specification.
        **conf: Further config sections, or replacements.

    Returns:
        Connexion app.
    """
    (tmp_path / "openapi.yaml").write_text(safe_dump(deep_merge(SPEC, spec or {})))
    config = {
        "api": {"specs": [{"path": "openapi.yaml"}]},
        "service_info": {"service": SERVICE},
        **conf,
    }
    if page is not None:
        config["service_page"] = page
    config_file = tmp_path / "config.yaml"
    config_file.write_text(safe_dump(config))
    return Foca(config_file=config_file).create_app()


def _get_page(app: Any, path: str = "/") -> Page:
    """Get the page of an app.

    Args:
        app: Connexion app.
        path: Path of the page.

    Returns:
        The page.
    """
    response = Client(app).get(path)
    assert response.status_code == 200
    return Page(response.text)


def _snapshot(app: Any) -> list[tuple[int, str, str | None]]:
    """Get responses of the API of an app.

    Args:
        app: Connexion app.

    Returns:
        Status code, body and content type of each response.
    """
    responses = [Client(app).get(f"/pets/v1{path}") for path in API_PATHS]
    return [
        (response.status_code, response.text, response.headers.get("content-type"))
        for response in responses
    ]


@pytest.mark.parametrize("page", [None, {"enabled": False, "title": "Pets"}])
def test_disabled(tmp_path: Path, page: dict[str, Any] | None) -> None:
    """Without the page, `/` stays a problem with status `404`."""
    app = _create_app(tmp_path, page)
    response = Client(app).get("/")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert "foca_service_page" not in app.app.view_functions


def test_defaults(tmp_path: Path) -> None:
    """The page takes what isn't configured from the service info."""
    response = Client(_create_app(tmp_path, {"enabled": True})).get("/")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.text.startswith("<!DOCTYPE html>\n")
    page = Page(response.text)
    assert SERVICE["name"] in page.text
    assert SERVICE["description"] in page.text
    assert page.links == {
        "./pets/v1/ui/": "Swagger UI",
        "./pets/v1/openapi.json": "OpenAPI specification",
        SERVICE["documentationUrl"]: "Documentation",
        SERVICE["contactUrl"]: "Contact",
        SERVICE["organization"]["url"]: SERVICE["organization"]["name"],
    }
    assert "Pets & more" in page.text


def test_configured(tmp_path: Path) -> None:
    """All settings are shown, and take precedence over the service info."""
    page = _get_page(
        _create_app(
            tmp_path,
            {
                "enabled": True,
                "title": "My title",
                "description": "My description",
                "operation": "Via the [portal](https://portal.example.org)\n\n- **a**",
                "source_code_url": "https://code.example.org",
                "documentation_url": "/docs",
                "contact_url": "mailto:me@example.org",
                "extra_links": [{"label": "Status", "url": "https://s.example.org"}],
                "privacy_policy_url": "/privacy",
                "terms_url": "/terms",
                "imprint_url": "/imprint",
                "accessibility_url": "/accessibility",
                "footer": "By `us`",
            },
        )
    )
    for text in ("My title", "My description", "By us"):
        assert text in page.text
    assert SERVICE["name"] not in page.text
    assert list(page.links.items()) == [
        ("https://portal.example.org", "portal"),
        ("./pets/v1/ui/", "Swagger UI"),
        ("./pets/v1/openapi.json", "OpenAPI specification"),
        ("/docs", "Documentation"),
        ("https://code.example.org", "Source code"),
        ("mailto:me@example.org", "Contact"),
        ("https://s.example.org", "Status"),
        (SERVICE["organization"]["url"], SERVICE["organization"]["name"]),
        ("/privacy", "Privacy policy"),
        ("/terms", "Terms of use"),
        ("/imprint", "Imprint"),
        ("/accessibility", "Accessibility"),
    ]
    tags = [tag for tag, _ in page.tags]
    for tag in ("header", "main", "nav", "footer", "h1", "strong", "code"):
        assert tags.count(tag) == 1
    assert page.get_all("html") == [{"lang": "en"}]


def test_minimal(tmp_path: Path) -> None:
    """An app without specifications and service info needs a title only."""
    app = _create_app(tmp_path, {"enabled": True, "title": "T"}, api={"specs": []})
    page = _get_page(app)
    assert page.links == {}
    assert not page.get_all("footer")
    assert not page.get_all("section")


def test_values_are_escaped(tmp_path: Path) -> None:
    """No value adds elements or attributes to the page."""
    evil = "\"'><script>alert(1)</script><img src=x onerror=alert(1)>{{ 7*7 }}"
    page = _get_page(
        _create_app(
            tmp_path,
            {
                "enabled": True,
                "description": evil,
                "operation": f"{evil}\n\n- `{evil}` **{evil}** [{evil}](/x)",
                "extra_links": [{"label": evil, "url": "/y?a='&b"}],
                "footer": evil,
            },
            spec={"info": {"title": evil}},
            service_info={
                "service": service(
                    name=evil, organization={"name": evil, "url": "https://o.example"}
                )
            },
        )
    )
    assert not page.get_all("script")
    assert not page.get_all("img")
    assert not [attrs for _, attrs in page.tags if "onerror" in attrs]
    # title (twice), description, operation (4), API, link, organization, footer
    assert page.text.count(evil) == 11
    assert page.links["/y?a='&b"] == evil


def test_headers(tmp_path: Path) -> None:
    """The policy allows the page's style by its hash, and nothing else."""
    response = Client(_create_app(tmp_path, {"enabled": True})).get("/")
    style = Page(response.text).style
    digest = b64encode(sha256(style.encode()).digest()).decode()
    policy = response.headers["content-security-policy"]
    assert policy.split("; ") == [
        "default-src 'none'",
        f"style-src 'sha256-{digest}'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert not re.search(r"\sstyle=|\son\w+=|<script|@import|url\(", response.text)


def test_images(tmp_path: Path) -> None:
    """Images are allowed from the hosts of the configured ones only."""
    app = _create_app(
        tmp_path,
        {
            "enabled": True,
            "logo_url": "https://img.example.org:8443/logo.svg",
            "logo_url_dark": "https://img.example.org:8443/dark.svg",
            "favicon_url": "/icon.png",
        },
    )
    response = Client(app).get("/")
    policy = response.headers["content-security-policy"]
    assert policy.endswith("; img-src 'self' https://img.example.org:8443")
    page = Page(response.text)
    assert page.get_all("img") == [
        {"src": "https://img.example.org:8443/logo.svg", "alt": ""}
    ]
    assert page.get_all("source") == [
        {
            "srcset": "https://img.example.org:8443/dark.svg",
            "media": "(prefers-color-scheme: dark)",
        }
    ]
    assert page.get_all("link") == [{"rel": "icon", "href": "/icon.png"}]


def test_logo_light_only(tmp_path: Path) -> None:
    """The logo is the same in both modes if there is none for dark mode."""
    page = _get_page(_create_app(tmp_path, {"enabled": True, "logo_url": "/l.svg"}))
    assert not page.get_all("source")
    assert page.get_all("img") == [{"src": "/l.svg", "alt": ""}]


def test_theme(tmp_path: Path, log: pytest.LogCaptureFixture) -> None:
    """The theme applies in light and dark mode; low contrasts are logged."""
    theme = {
        "light": {"primary": "#ffff00"},
        "dark": {"background": "#000000"},
        "font_family": "Open Sans, serif",
    }
    app = _create_app(tmp_path, {"enabled": True, "theme": theme})
    light, dark = _get_page(app).style.splitlines()[:2]
    assert "--primary: #ffff00;" in light
    assert '--font: "Open Sans", serif;' in light
    assert dark.startswith("@media (prefers-color-scheme: dark)")
    assert "--background: #000000;" in dark
    messages = [
        record.getMessage()
        for record in log.records
        if record.name == "foca.api.service_page" and record.levelname == "WARNING"
    ]
    assert len(messages) == 1
    assert "'service_page.theme.light.primary' has a contrast of 1.1:1" in messages[0]


def test_default_theme_contrast(tmp_path: Path, log: pytest.LogCaptureFixture) -> None:
    """The default colors are readable in both modes."""
    _create_app(tmp_path, {"enabled": True})
    assert "has a contrast of" not in log.text


@pytest.mark.parametrize(
    ("path", "prefix"), [("/about", "./"), ("/about/service", "../")]
)
def test_path(tmp_path: Path, path: str, prefix: str) -> None:
    """At another path, links to the API are relative to it."""
    app = _create_app(tmp_path, {"enabled": True, "path": path})
    assert f"{prefix}pets/v1/ui/" in _get_page(app, path).links
    assert Client(app).get("/").status_code == 404


def test_root_path(tmp_path: Path) -> None:
    """Below the root path of an app, the links stay right.

    Requests without a trailing slash are redirected, as the links are relative.
    """
    app = _create_app(tmp_path, {"enabled": True}).app
    client = WsgiClient(app)
    response = client.get(environ_overrides={"SCRIPT_NAME": "/app", "PATH_INFO": ""})
    assert (response.status_code, response.headers["Location"]) == (
        308,
        "http://localhost/app/",
    )
    response = client.get(environ_overrides={"SCRIPT_NAME": "/app", "PATH_INFO": "/"})
    assert "./pets/v1/ui/" in Page(response.text).links


@pytest.mark.parametrize(
    ("connexion", "links"),
    [
        ({"swagger_ui": False}, {"/openapi.json"}),
        ({"serve_spec": False}, set()),
        ({"swagger_ui_path": "/docs"}, {"/openapi.json", "/docs/"}),
        ({"options": {"openapi_spec_path": "/spec.json"}}, {"/spec.json", "/ui/"}),
    ],
)
def test_api_links(tmp_path: Path, connexion: dict[str, Any], links: set[str]) -> None:
    """Only what is served is linked, at its path."""
    app = _create_app(
        tmp_path,
        {"enabled": True},
        api={"specs": [{"path": "openapi.yaml", "connexion": connexion}]},
    )
    page = _get_page(app)
    found = {url for url in page.links if url.startswith("./pets")}
    assert found == {f"./pets/v1{link}" for link in links}
    for url in found:
        assert Client(app).get(url.removeprefix(".")).status_code == 200
    # Also not its title, which isn't public if the specification isn't
    assert ("Pets & more" in page.text) is bool(links)


def test_methods(tmp_path: Path) -> None:
    """The page answers `GET` and `HEAD` requests only."""
    client = Client(_create_app(tmp_path, {"enabled": True}))
    head = client.head("/")
    assert (head.status_code, head.text) == (200, "")
    assert client.post("/").status_code == 405
    assert client.options("/").status_code == 405


def test_unchanged_api(tmp_path: Path, mongodb: Any, issuer: Issuer) -> None:
    """The page needs no token, with access control, and the API stays as is."""
    security = {
        "auth": {"issuers": [issuer.url], "audience": ["pets"]},
        "access_control": {"enabled": True, "enforce": True, "api_swagger_ui": True},
    }
    conf: dict[str, Any] = {"security": security, "db": {"dbs": {}}}
    without = _create_app(tmp_path, None, **conf)
    assert Client(without).get("/").status_code == 404
    app = _create_app(tmp_path, {"enabled": True}, **conf)
    snapshot = _snapshot(app)
    assert snapshot == _snapshot(without)
    assert [status for status, _, _ in snapshot] == [200, 401, 200, 200, 404]
    page = _get_page(app)
    # An invalid token doesn't matter either
    response = Client(app).get("/", headers={"Authorization": "Bearer x"})
    assert response.status_code == 200
    # The API for managing permissions isn't linked, though it is served
    permissions_api = next(api for api in _get_apis(app.app) if not api.is_app_api)
    prefix = permissions_api.base_path
    assert Client(app).get(f"{prefix}/ui/").status_code == 200
    assert not [url for url in page.links if url.startswith(f".{prefix}/")]


@pytest.mark.parametrize(
    "security", [[{"bearer": []}], None], ids=["protected", "not served"]
)
def test_service_info_not_public(tmp_path: Path, security: Any) -> None:
    """The page doesn't publish service info that needs a token or isn't served."""
    operation = (
        {"security": security}
        if security
        else {
            "operationId": "createPets",
            "x-openapi-router-controller": "tests.api.controllers",
        }
    )
    spec = {"paths": {"/service-info": {"get": operation}}}
    with pytest.raises(ValueError, match=r"set 'service_page\.title'"):
        _create_app(tmp_path, {"enabled": True}, spec=spec)
    page = _get_page(_create_app(tmp_path, {"enabled": True, "title": "T"}, spec=spec))
    assert SERVICE["description"] not in page.text
    assert not page.get_all("footer")
    assert set(page.links) == {"./pets/v1/ui/", "./pets/v1/openapi.json"}


def _refuse(function: Callable[..., Any]) -> Callable[..., Any]:
    """Decorate a controller for refusing all requests, as an app could.

    Args:
        function: Controller.

    Returns:
        The decorated controller.
    """

    @wraps(function)
    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        raise Forbidden

    return _wrapper


refused_service_info = _refuse(getServiceInfo)
enforced_service_info = enforce_access_control(getServiceInfo)


@pytest.mark.parametrize("controller", ["refused", "enforced"])
@pytest.mark.parametrize("security", [[], [{}, {"bearer": []}]])
def test_service_info_restricted(
    tmp_path: Path, controller: str, security: list[Any]
) -> None:
    """The page doesn't publish service info that a decorator may refuse."""
    operation = {
        "operationId": f"{controller}_service_info",
        "x-openapi-router-controller": __name__,
        "security": security,
    }
    spec = {"paths": {"/service-info": {"get": operation}}}
    with pytest.raises(ValueError, match=r"set 'service_page\.title'"):
        _create_app(tmp_path, {"enabled": True}, spec=spec)
    page = _get_page(_create_app(tmp_path, {"enabled": True, "title": "T"}, spec=spec))
    assert SERVICE["description"] not in page.text


def test_service_info_foca_decorators(tmp_path: Path) -> None:
    """FOCA's own decorators, which refuse nobody anonymous, don't matter."""
    app = _create_app(
        tmp_path,
        {"enabled": True},
        spec={"paths": {"/service-info": {"get": {"security": [{}, {"bearer": []}]}}}},
        api={
            "specs": [
                {"path": "openapi.yaml", "connexion": {"strict_validation": True}}
            ]
        },
        security={
            "auth": {
                "issuers": ["https://issuer.example.org"],
                "audience": ["pets"],
                "reject_invalid_tokens": True,
            }
        },
    )
    assert SERVICE["description"] in _get_page(app).text


def test_several_apis(tmp_path: Path) -> None:
    """Each API has its own links and heading, also one served at `/`."""
    other = {
        "openapi": "3.0.3",
        "info": {"title": "Toys", "version": "1.0.0"},
        "servers": [{"url": "/"}],
        "paths": {"/toys": {"get": {**SPEC["paths"]["/pets"]["get"], "security": []}}},
    }
    (tmp_path / "toys.yaml").write_text(safe_dump(other))
    app = _create_app(
        tmp_path,
        {"enabled": True, "path": "/about/us"},
        api={"specs": [{"path": "openapi.yaml"}, {"path": "toys.yaml"}]},
    )
    page = _get_page(app, "/about/us")
    links = {"../pets/v1/ui/", "../pets/v1/openapi.json", "../ui/", "../openapi.json"}
    assert links <= set(page.links)
    for link in links:
        assert Client(app).get(f"/{link.removeprefix('../')}").status_code == 200
    ids = [attrs["id"] for _, attrs in page.tags if "id" in attrs]
    assert len(ids) == len(set(ids))
    assert SPEC["info"]["title"] in page.text
    assert "Toys" in page.text


def test_service_info_urls(tmp_path: Path, log: pytest.LogCaptureFixture) -> None:
    """URLs of the service info that aren't safe to link are left out, and logged."""
    info = service(
        documentationUrl="javascript:alert(1)",
        contactUrl="http://example.org",
        organization={"name": "Example", "url": "http://example.org"},
    )
    page = _get_page(
        _create_app(tmp_path, {"enabled": True}, service_info={"service": info})
    )
    assert set(page.links) == {"./pets/v1/ui/", "./pets/v1/openapi.json"}
    assert "Example" in page.text
    for field in ("documentationUrl", "contactUrl", "organization.url"):
        assert f"doesn't link to '{field}' of the service info" in log.text


def test_path_taken(tmp_path: Path) -> None:
    """The page takes no path that the app serves."""
    root = {"servers": [{"url": "/"}]}
    # An operation at `/`, one with a path parameter, the UI, and a redirect
    operation = {**SPEC["paths"]["/pets"]["get"], "operationId": "createPets"}
    parameter = {
        "name": "x",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    }
    for path, spec in (
        ("/", {**root, "paths": {"/": {"get": operation}}}),
        (
            "/about",
            {
                **root,
                "paths": {"/{x}": {"get": {**operation, "parameters": [parameter]}}},
            },
        ),
        ("/pets/v1/openapi.json", {}),
        ("/pets/v1/ui", {}),
    ):
        with pytest.raises(ValueError, match=f"is taken by another route: '{path}'"):
            _create_app(tmp_path, {"enabled": True, "path": path}, spec=spec)


def test_path_shared(tmp_path: Path) -> None:
    """Operations with other methods at the page's path stay reachable."""
    operation = {**SPEC["paths"]["/pets"]["get"], "operationId": "createPets"}
    spec = {"servers": [{"url": "/"}], "paths": {"/": {"post": operation}}}
    app = _create_app(tmp_path, {"enabled": True}, spec=spec)
    assert _get_page(app).text
    # Without a token
    assert Client(app).post("/").status_code == 401
