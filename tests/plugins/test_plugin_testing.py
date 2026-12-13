"""Tests of the plugin test kit (`foca.plugins.testing`, `pytest_plugin`)."""

import doctest
import importlib
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests.auth
from pydantic import BaseModel, ConfigDict

from foca.plugins import (
    Backend,
    BackendResponse,
    Context,
    InboundRequest,
    OutboundRequest,
    PipelineFailed,
    Plugin,
    Rejected,
    loader,
    testing,
)
from foca.plugins.base import EmptyModel
from foca.plugins.config import PluginsConfig
from foca.plugins.pytest_plugin import (
    CheckContract,
    RegisterPlugins,
    register_fake_plugins,
)
from foca.plugins.routing import OrderedRouter
from foca.plugins.testing import (
    ContractViolation,
    FakeDistribution,
    FakeHttp,
    PluginHarness,
    check_plugin_contract,
    fake_entry_points,
    framework_imports,
    make_backend,
    make_inbound,
    make_outbound,
    make_principal,
    make_response,
)
from foca.utils.http import (
    AddressNotAllowed,
    DeadlineExceeded,
    HttpError,
    InvalidRequest,
    InvalidRequestURL,
    RequestMaybeSent,
    RequestNotSent,
    ResponseTooLarge,
)
from tests.plugins.fakes import (
    BadRouter,
    FailingPlugin,
    HeaderPlugin,
    RejectPlugin,
    SlowPlugin,
    TagPlugin,
)


class GeoPlugin(Plugin[EmptyModel, EmptyModel]):
    """Record the country of a lookup service."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Look up the country.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        assert ctx.http is not None
        ctx.record("country", ctx.http.get("https://geo.example.org/").json()["c"])


class StatePlugin(Plugin[EmptyModel, EmptyModel]):
    """Keep state from the request to the later phases."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Remember the request.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        ctx.state["seen"] = request.method

    def on_route(self, candidates: list[Backend], ctx: Context) -> list[Backend]:
        """Use the state.

        Args:
            candidates: Candidates.
            ctx: Context.

        Returns:
            The candidates.
        """
        assert ctx.state["seen"]
        return candidates

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Use the state.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        outbound.headers["X-Seen"] = ctx.state["seen"]

    def on_response(self, response: BackendResponse, ctx: Context) -> None:
        """Use the state.

        Args:
            response: Response.
            ctx: Context.
        """
        response.client_headers["X-Seen"] = ctx.state["seen"]


class BrokenForward(Plugin[EmptyModel, EmptyModel]):
    """Fail in the forward phase."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Fail.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("broken")


class Untitled(Plugin[EmptyModel, EmptyModel]):  # noqa: D101 (no title)
    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Do nothing.

        Args:
            request: Inbound request.
            ctx: Context.
        """


class Rejecting(Plugin[EmptyModel, EmptyModel]):
    """Reject requests."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Reject the request.

        Args:
            request: Inbound request.
            ctx: Context.

        Raises:
            Rejected: Always.
        """
        raise Rejected("no", 403)

    def on_route(self, candidates: list[Backend], ctx: Context) -> list[Backend]:
        """Keep the candidates.

        Args:
            candidates: Candidates.
            ctx: Context.

        Returns:
            The candidates.
        """
        return candidates


class Nostalgic(Plugin[EmptyModel, EmptyModel]):
    """Try to change the original payload."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Change the copy of the original payload.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        ctx.original["changed"] = True


class RacyPlugin(Plugin[EmptyModel, EmptyModel]):
    """Keep per-request data on the instance (wrong)."""

    current = 0

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Count calls on the instance, and notice other calls.

        Args:
            request: Inbound request.
            ctx: Context.

        Raises:
            RuntimeError: Another call ran meanwhile.
        """
        self.current += 1
        mine = self.current
        time.sleep(0.05)
        if self.current != mine:
            raise RuntimeError("shared state")


class Opaque:
    """Type without a JSON Schema."""


class OpaqueParams(BaseModel):
    """Parameters without a JSON Schema.

    Attributes:
        value: Value.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    value: Opaque | None = None


class OpaquePlugin(Untitled):
    """Have parameters without a JSON Schema."""

    Params = OpaqueParams


class OpaqueConfig(Untitled):
    """Have settings without a JSON Schema."""

    Config = OpaqueParams


def test_doctests() -> None:
    """The examples of the kit work."""
    assert doctest.testmod(testing).failed == 0


def test_builders() -> None:
    """Builders give valid defaults."""
    principal = make_principal(groups=["admin"])
    assert principal.claims == {"sub": "user", "iss": "https://login.example.org"}
    assert principal.groups == ("admin",)
    assert principal.subject_type == "user"
    client = make_principal("portal", subject_type="client", acting_for="alice")
    assert (client.subject_type, client.acting_for) == ("client", "alice")
    assert make_principal(None).subject_type is None
    with pytest.raises(ValueError, match="needs a subject"):
        make_principal(None, subject_type="client")
    assert make_principal(claims={}).claims == {}
    inbound = make_inbound(headers={"X-A": "1"}, query={"q": ["1"]})
    assert inbound.payload["executors"][0]["image"] == "alpine"
    assert inbound.headers["x-a"] == "1"
    assert make_inbound({"a": 1}).payload == {"a": 1}
    backend = make_backend("b", labels={"eu": "1"}, group="reg")
    assert backend.url == "https://b.example.org/ga4gh/tes/v1"
    assert backend.group == "reg"
    assert make_outbound({"a": 1}).backend.id == "a"
    response = make_response()
    assert response.client_payload == {"id": "remote-1"}
    assert make_response(client_payload={}).client_payload == {}
    # `None` is a value (JSON null), not a default
    assert make_inbound(None).payload is None
    nulls = make_response(payload=None)
    assert (nulls.payload, nulls.client_payload) == (None, None)
    assert make_response(client_payload=None).client_payload is None
    assert repr(testing.UNSET) == "UNSET"


def test_fake_http() -> None:
    """Fake clients return canned responses in order and record calls."""
    http = FakeHttp()
    http.add("get", "https://x.example.org/a", json={"n": 1}, headers={"X-A": "1"})
    http.add("GET", "https://x.example.org/a", content=b"2")
    http.add("GET", "https://x.example.org/e", error=RequestMaybeSent("lost"))
    first = http.get("https://x.example.org/a")
    assert first.json() == {"n": 1}
    assert first.headers == {"x-a": "1"}
    assert http.get("https://x.example.org/a").content == b"2"
    assert http.get("https://x.example.org/a").content == b"2"
    with pytest.raises(RequestMaybeSent):
        http.get("https://x.example.org/e")
    with pytest.raises(RequestNotSent) as info:
        http.post("https://x.example.org/b", json={})
    assert info.value.reason == "no_canned_response"
    with pytest.raises(InvalidRequestURL):
        http.get("http://x.example.org/a")
    with pytest.raises(InvalidRequestURL):
        http.get("x.example.org")
    with pytest.raises(InvalidRequestURL, match="method"):
        http.request("GET /", "https://x.example.org/a")
    for url in ("https://10.0.0.1/", "https://[::1]/", "https://127.0.0.1:8443/"):
        with pytest.raises(AddressNotAllowed):
            http.get(url)
    assert [call.method for call in http.calls] == ["GET"] * 4 + ["POST"]


def test_fake_http_response_hooks() -> None:
    """Fake clients refuse what real ones refuse, whatever is canned."""
    http = FakeHttp()
    http.add("GET", "https://example.org/", content=b"1")
    with pytest.raises(InvalidRequest):
        http.get("https://example.org/", auth=requests.auth.HTTPDigestAuth("a", "b"))
    assert http.calls == []
    assert http.get("https://example.org/", auth=("a", "b")).content == b"1"
    with pytest.raises(InvalidRequestURL):
        http.get("https://", auth=("a", "b"))


def test_fake_http_guards() -> None:
    """Fake clients mirror the size limit and the private-address switch."""
    http = FakeHttp(allow_private_addresses=True, max_response_size=4)
    http.add("GET", "https://10.0.0.1/", content=b"1234")
    http.add("GET", "https://8.8.8.8/", content=b"12345")
    assert http.get("https://10.0.0.1/").content == b"1234"
    with pytest.raises(ResponseTooLarge):
        http.get("https://8.8.8.8/")
    public = FakeHttp()
    public.add("GET", "https://8.8.8.8/", json=1)
    assert public.get("https://8.8.8.8/").json() == 1


def test_fake_http_clients() -> None:
    """Clients made by a fake share its state, with their own deadline."""
    http = FakeHttp(allow_http=True)
    http.add("GET", "http://x.example.org/?a=1&b=x+y", json=[])
    client = http.client(deadline=time.monotonic() + 10, allow_http=True)
    params = {"a": 1, "b": "x y"}
    assert client.get("http://x.example.org/", params=params).json() == []
    with pytest.raises(RequestNotSent):
        client.get("http://x.example.org/?a=1", params={"b": ["2", "&"]})
    assert [call.url for call in http.calls] == [
        "http://x.example.org/?a=1&b=x+y",
        "http://x.example.org/?a=1&b=2&b=%26",
    ]
    late = http.client(deadline=time.monotonic() - 1)
    with pytest.raises(DeadlineExceeded):
        late.get("https://x.example.org/")


@pytest.mark.parametrize(
    ("url", "params", "sent"),
    [
        ("https://x.example.org/a", {"q": "x", "opt": None}, "/a?q=x"),
        ("https://x.example.org/a?", {"q": "x"}, "/a?q=x"),
        ("https://x.example.org/a#frag", {"q": "x"}, "/a?q=x#frag"),
        ("https://x.example.org", {"q": "x"}, "/?q=x"),
        ("https://x.example.org", None, "/"),
        ("https://x.example.org/a", {}, "/a"),
    ],
)
def test_fake_http_urls(url: str, params: dict[str, Any] | None, sent: str) -> None:
    """Fake clients build URLs as `requests` does, also for canned ones."""
    http = FakeHttp()
    http.add("GET", "https://x.example.org", json=1)
    http.add("GET", "https://x.example.org/a", json=2)
    http.add("GET", "https://x.example.org/a?q=x", json=3)
    http.add("GET", "https://x.example.org/?q=x", json=4)
    http.add("GET", "https://x.example.org/a?q=x#frag", json=5)
    http.get(url, params=params)
    assert http.calls[-1].url == f"https://x.example.org{sent}"


def test_fake_http_invalid_url() -> None:
    """URLs that `requests` cannot prepare are invalid."""
    http = FakeHttp()
    http.add("GET", "https:///x", json=1)  # kept as given
    with pytest.raises(InvalidRequestURL, match="Invalid URL"):
        http.get("https:///x")  # no host, in all versions of requests
    assert http.calls == []


def test_fake_http_requests() -> None:
    """Fake clients refuse bodies and headers that the real client refuses."""
    http = FakeHttp()
    http.add("POST", "https://x.example.org/", json=None)
    assert http.post("https://x.example.org/", json=[1]).json() is None
    with pytest.raises(InvalidRequest) as info:
        http.post("https://x.example.org/", json={1, 2})
    assert info.value.reason == "invalid_request"
    with pytest.raises(InvalidRequest) as info:
        http.post("https://x.example.org/", headers={"X-A": "1\r\nX-B: 2"})
    assert info.value.reason == "invalid_header"
    for kwargs in (
        {"headers": {"X-A": "euro \u20ac"}},
        {"headers": {"X-\u00e9": "a"}},
        {"headers": {"X-A": b"bytes"}, "auth": ("\u20ac", "password")},
    ):
        with pytest.raises(InvalidRequest) as info:
            http.post("https://x.example.org/", **kwargs)
        assert info.value.reason == "invalid_header"

    def non_latin1_auth(prepared: Any) -> Any:
        """Add a header that can't be encoded.

        Args:
            prepared: Prepared request.

        Returns:
            The request.
        """
        prepared.headers["X-Key"] = "euro \u20ac"
        return prepared

    with pytest.raises(InvalidRequest) as info:
        http.post("https://x.example.org/", auth=non_latin1_auth)
    assert info.value.reason == "invalid_header"
    assert len(http.calls) == 1


def test_fake_http_redacts() -> None:
    """Errors of fake clients leave out queries and user info of URLs."""
    http = FakeHttp(max_response_size=1)
    http.add("GET", "https://x.example.org/big?key=s3cret", content=b"12")
    for url in (
        "https://x.example.org/none?key=s3cret",
        "https://u:s3cret@x.example.org/none",
        "https://x.example.org/big?key=s3cret",
        "https://10.0.0.1/?key=s3cret",
    ):
        with pytest.raises(HttpError) as info:
            http.get(url)
        assert "s3cret" not in str(info.value), url
    late = FakeHttp(deadline=time.monotonic() - 1)
    with pytest.raises(DeadlineExceeded) as info:
        late.get("https://x.example.org/?key=s3cret")
    assert "s3cret" not in str(info.value)


def test_fake_http_records_copies() -> None:
    """Calls keep the arguments as they were when sent."""
    http = FakeHttp()
    http.add("POST", "https://x.example.org/?q=1", json={})
    params = {"q": ["1"]}
    headers = {"X-A": "1"}
    body = {"a": [1]}
    http.post("https://x.example.org/", params=params, headers=headers, json=body)
    params["q"].append("2")
    headers["X-A"] = "2"
    body["a"].append(2)
    call = http.calls[0]
    assert (call.params, call.headers, call.json) == (
        {"q": ["1"]},
        {"X-A": "1"},
        {"a": [1]},
    )


def test_fake_http_deadline_while_waiting() -> None:
    """Deadlines that pass while waiting for other clients end the call."""
    http = FakeHttp(deadline=time.monotonic() + 0.2)
    http.add("GET", "https://x.example.org/", json=1)
    errors: list[Exception] = []

    def call() -> None:
        try:
            http.get("https://x.example.org/")
        except DeadlineExceeded as exc:
            errors.append(exc)

    with http._state.lock:
        worker = threading.Thread(target=call)
        worker.start()
        time.sleep(0.4)
    worker.join(5)
    assert len(errors) == 1
    assert http.calls == []


def test_fake_http_ca_bundle(tmp_path: Path) -> None:
    """Clients made by a fake client keep its CA bundle."""
    http = FakeHttp(ca_bundle=tmp_path / "ca.pem")
    assert http.client().ca_bundle == str(tmp_path / "ca.pem")
    assert "ca_bundle" not in http.options()  # not a plugin default


def test_fake_http_options() -> None:
    """Clients made by a fake client keep its guard settings."""
    http = FakeHttp(
        allow_http=True,
        max_response_size=8,
        resolve_threads=12,
        resolve_failure_ttl=1.5,
    )
    child = http.client(deadline=time.monotonic() + 5)
    assert child.allow_http
    assert child.max_response_size == 8
    assert child.resolve_threads == 12
    assert child.resolve_failure_ttl == 1.5
    assert not http.client(allow_http=False).allow_http
    with PluginHarness(TagPlugin, http=http) as harness:
        assert harness.host.conf.defaults.http.allow_http
        assert harness.host.conf.defaults.http.max_response_size == 8
        assert harness.host.conf.defaults.http.resolve_threads == 12
        assert harness.host.conf.defaults.http.resolve_failure_ttl == 1.5
    with PluginHarness(
        TagPlugin, http=http, defaults={"http": {"allow_http": False}}
    ) as harness:
        assert not harness.host.conf.defaults.http.allow_http


def test_fake_http_copies() -> None:
    """Each call gets its own copy of the canned response."""
    http = FakeHttp()
    http.add("GET", "https://x.example.org/", json={"a": 1}, headers={"X": "1"})
    first = http.get("https://x.example.org/")
    first.headers["x"] = "changed"
    first.status = 500
    second = http.get("https://x.example.org/")
    assert second is not first
    assert second.headers == {"x": "1"}
    assert second.status == 200


def test_harness_request() -> None:
    """Harnesses run request hooks with config and params."""
    with PluginHarness(
        TagPlugin, config={"prefix": "p-"}, params={"key": "k"}
    ) as harness:
        assert harness.run is None
        assert harness.executions == []
        inbound = harness.run_request(make_inbound({"name": "t"}))
        assert inbound.payload == {"name": "t", "tags": {"k": "p-yes"}}
        assert [e.outcome for e in harness.executions] == ["ok"]
        assert harness.executions[0].annotations == {"key": "k"}
        assert harness.plugin.entry_point == "tests.plugins.fakes:TagPlugin"


def test_harness_http() -> None:
    """Hooks get the fake HTTP client of the harness."""
    http = FakeHttp()
    http.add("GET", "https://geo.example.org/", json={"c": "SE"})
    with PluginHarness(GeoPlugin, http=http, timeout=5) as harness:
        harness.run_request()
        assert harness.executions[0].annotations == {"country": "SE"}
    assert len(http.calls) == 1
    assert 0 < http.calls[0].remaining <= 5


def test_harness_route() -> None:
    """Harnesses run route hooks on candidates."""
    with PluginHarness(OrderedRouter, plugin_id="foca.routing.ordered") as harness:
        assert [b.id for b in harness.run_route()] == ["a", "b", "c"]
        backends = [make_backend("x"), make_backend("y")]
        assert harness.run_route(backends) == backends


def test_harness_forward_and_response() -> None:
    """Harnesses run forward and response hooks."""
    with PluginHarness(HeaderPlugin, params={"key": "X-A", "value": "1"}) as harness:
        outbound = harness.run_forward()
        assert outbound is not None
        assert outbound.headers["X-A"] == "1"
        response = harness.run_response()
        assert response.client_headers["X-A"] == "1"
        assert [e.phase for e in harness.executions] == ["forward", "response"]
    with PluginHarness(BrokenForward) as harness:
        assert harness.run_forward() is None
        assert harness.executions[0].error == "RuntimeError"


def test_harness_invalid() -> None:
    """Invalid plugins and settings fail early; the plugin is closed."""
    closed: list[bool] = []

    class Closing(TagPlugin):
        """Record closing."""

        def close(self) -> None:
            """Record closing."""
            closed.append(True)

    with pytest.raises(ValueError, match="not a subclass"):
        PluginHarness(dict)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PluginHarness(Closing, params={"unknown": 1})
    assert closed == [True]


def test_contract_passes() -> None:
    """FOCA's router and well-behaved fakes meet the contract."""
    check_plugin_contract(OrderedRouter, plugin_id="foca.routing.ordered")
    check_plugin_contract(TagPlugin, params={"key": "k"}, threads=4)
    check_plugin_contract(HeaderPlugin, threads=4)
    check_plugin_contract(Rejecting, threads=2)  # rejecting is allowed
    check_plugin_contract(Nostalgic, threads=2)
    with PluginHarness(BadRouter) as harness:  # without the request phase
        with pytest.raises(PipelineFailed):
            harness.run_route(request=False)
        assert [e.phase for e in harness.executions] == ["route"]
    http = FakeHttp()
    http.add("GET", "https://geo.example.org/", json={"c": "SE"})
    check_plugin_contract(GeoPlugin, http=http, threads=2)


def test_contract_state() -> None:
    """Later phases get the state of the request hook."""
    check_plugin_contract(StatePlugin, threads=4)


@pytest.mark.parametrize(
    ("plugin", "kwargs", "problem"),
    [
        (dict, {}, "not a subclass"),
        (Untitled, {}, "No title"),
        (OpaquePlugin, {}, "Params without JSON Schema"),
        (OpaqueConfig, {}, "`Config` exports no JSON Schema"),
        (TagPlugin, {"params": {"bad": 1}}, "Not usable"),
        (FailingPlugin, {"threads": 2}, "request (once): outcome error"),
        (RejectPlugin, {"threads": 1}, "response (once): outcome rejected"),
        (RejectPlugin, {"threads": 1}, "rejections count as errors"),
        (BadRouter, {"threads": 1}, "route (once): outcome invalid_output"),
        (RacyPlugin, {"threads": 8}, "request (threads): outcome error"),
        (FailingPlugin, {"threads": 2}, "request (threads): outcome error"),
        (GeoPlugin, {"threads": 1}, "outcome error (RequestNotSent)"),
        (BrokenForward, {"threads": 1}, "forward (once): outcome error"),
    ],
)
def test_contract_violations(plugin: Any, kwargs: dict[str, Any], problem: str) -> None:
    """Contract violations list actionable problems."""
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(plugin, **kwargs)
    assert any(problem in item for item in info.value.problems), info.value.problems
    assert "breaks the plugin contract" in str(info.value)


class _FailingSchema(BaseModel):
    """Parameters whose schema code fails."""

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Fail.

        Args:
            args: Ignored.
            kwargs: Ignored.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("schema code failed")


def test_contract_title_and_schema() -> None:
    """Blank titles without docstring and failing schema code are violations."""
    blank = type("Blank", (TagPlugin,), {"title": " ", "__doc__": None})
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(blank, threads=1)
    assert "No title: add a docstring or set `title`" in info.value.problems
    titled = type("Titled", (TagPlugin,), {"title": "Tag", "__doc__": None})
    check_plugin_contract(titled, threads=1)
    failing = type("Failing", (TagPlugin,), {"Params": _FailingSchema})
    with pytest.raises(ContractViolation, match="schema code failed"):
        check_plugin_contract(failing, threads=1)


def test_errors_outside_hooks() -> None:
    """Errors outside the hooks are reported with their phase."""
    with PluginHarness(TagPlugin) as harness:
        inbound = make_inbound({"tags": "not a map"})
        problems = testing._check_hooks(harness, inbound, None, None, "once")
    assert len(problems) == 1
    assert problems[0].startswith("request (once): InvalidSelection")


def test_framework_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Imports of web frameworks are found in the plugin's module."""
    (tmp_path / "web_plugin.py").write_text(
        "import typing\n"
        "from foca.plugins import Plugin\n"
        "if typing.TYPE_CHECKING:\n"
        "    import flask.json\n"
        "    from starlette.requests import Request\n"
        "import importlib\n"
        "from importlib import import_module as load\n"
        "def later():\n"
        "    importlib.import_module('werkzeug.routing')\n"
        "    importlib.import_module(name='fastapi')\n"
        "    load('quart')\n"
        "    importlib.import_module(package='flask')\n"
        "    __import__('connexion')\n"
        "    __import__(later.__name__)\n"
        "    print('not an import')\n"
        "    later()\n"
        "class WebPlugin(Plugin):\n"
        '    """Use a framework."""\n'
        "    def on_request(self, request, ctx):\n"
        "        pass\n",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("web_plugin")
    try:
        assert framework_imports(module.WebPlugin) == [
            "connexion",
            "fastapi",
            "flask.json",
            "quart",
            "starlette.requests",
            "werkzeug.routing",
        ]
        with pytest.raises(ContractViolation) as info:
            check_plugin_contract(module.WebPlugin, threads=1)
        assert "Imports web frameworks" in info.value.problems[0]
    finally:
        sys.modules.pop("web_plugin", None)
    assert framework_imports(TagPlugin) == []
    hidden = type("Hidden", (TagPlugin,), {"__module__": "not.a.module"})
    assert framework_imports(hidden) is None
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(hidden, threads=1)
    assert (
        "Source of module 'not.a.module' not found: framework imports not checked"
        in info.value.problems
    )


def test_relative_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Relative imports are not framework imports."""
    package = tmp_path / "rel_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "flask.py").write_text("")
    (package / "plugin.py").write_text(
        "from . import flask\nfrom foca.plugins import Plugin\nclass P(Plugin):\n"
        "    def on_request(self, request, ctx):\n        pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        module = importlib.import_module("rel_pkg.plugin")
        assert framework_imports(module.P) == []
    finally:
        for name in ("rel_pkg", "rel_pkg.plugin", "rel_pkg.flask"):
            sys.modules.pop(name, None)


def test_threads_validated() -> None:
    """The concurrency check needs at least one thread."""
    with pytest.raises(ValueError, match="at least 1"):
        check_plugin_contract(TagPlugin, threads=0)


def test_thread_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Errors of the check's threads are reported."""

    def broken(*args: Any) -> list[str]:
        raise threading.BrokenBarrierError

    monkeypatch.setattr(testing, "_check_hooks", broken)
    with PluginHarness(TagPlugin) as harness:
        problems = testing._check_threads(harness, None, None, None, threads=2)
    assert problems == ["threads: BrokenBarrierError: "]


def test_copy_semantics() -> None:
    """The engine keeps inputs of failed calls and `ctx.original`."""
    with PluginHarness(FailingPlugin, on_failure="skip") as harness:
        assert "broken" not in harness.run_request(make_inbound({"a": 1})).payload
    with PluginHarness(Nostalgic) as harness:
        harness.run_request(make_inbound({"a": 1}))
        assert harness.run is not None
        assert harness.run.original == {"a": 1}


def test_threads_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Calls that do not end are reported."""
    monkeypatch.setattr(testing, "THREAD_TIMEOUT", 0.2)
    SlowPlugin.release.clear()
    harness = PluginHarness(SlowPlugin, defaults={"workers": 2})
    try:
        problems = testing._check_threads(harness, None, None, None, threads=2)
        assert problems == ["threads: calls did not end within 0.2 s"]
    finally:
        SlowPlugin.release.set()
        harness.close()


def test_fake_entry_points() -> None:
    """Fake entry points load their targets and have references."""
    find = fake_entry_points({"test.tag": TagPlugin}, dist=FakeDistribution("d"))
    (entry_point,) = find()
    assert entry_point.value == "tests.plugins.fakes:TagPlugin"
    assert entry_point.group == "foca.plugins"
    assert entry_point.dist is not None
    assert entry_point.dist.name == "d"
    assert entry_point.load() is TagPlugin
    assert find()[0].loaded == 1
    assert fake_entry_points({"x": len})()[0].value == "builtins:len"
    assert fake_entry_points({"x": 1})()[0].value == "unknown:int"


def test_entry_point_fixture(fake_plugin_entry_points: RegisterPlugins) -> None:
    """The fixture registers fakes for the real loader path."""
    (entry_point,) = fake_plugin_entry_points({"org.example.tag": TagPlugin})
    assert loader.entry_points(group="foca.plugins") == [entry_point]
    assert loader.entry_points(group="console_scripts") == []
    conf = PluginsConfig.model_validate({"available": {"org.example.tag": {}}})
    loaded = loader.load_plugins(conf, api="tes")
    assert loaded["org.example.tag"].distribution == "fake-plugins"
    assert entry_point.loaded == 1
    loader.close_plugins(loaded.values())


def test_registration_restored() -> None:
    """The lookup is restored when the monkeypatch is undone."""
    original = loader.entry_points
    with pytest.MonkeyPatch.context() as monkeypatch:
        register_fake_plugins(monkeypatch, {"org.example.tag": TagPlugin})
        assert loader.entry_points is not original
    assert loader.entry_points is original
    assert original is importlib.metadata.entry_points


def test_contract_fixture(plugin_contract: CheckContract) -> None:
    """The contract fixture checks plugins."""
    plugin_contract(TagPlugin, threads=2)
    with pytest.raises(ContractViolation):
        plugin_contract(FailingPlugin, threads=1)
