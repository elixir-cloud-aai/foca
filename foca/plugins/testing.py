"""Test kit for gateway plugins: harness, builders, fake HTTP and contract.

Framework-free: plugins are tested through the real engine
(:py:class:`foca.plugins.PluginHost`), without app, database or network.

Examples:
    >>> from foca.plugins.routing import OrderedRouter
    >>> harness = PluginHarness(OrderedRouter, params={"labels": {"eu": "1"}})
    >>> backends = [make_backend("a"), make_backend("b", labels={"eu": "1"})]
    >>> [backend.id for backend in harness.run_route(backends)]
    ['b']
    >>> harness.close()

For apps, the pytest fixture `fake_plugin_entry_points` of
:py:mod:`foca.plugins.pytest_plugin` registers fake plugins as installed
entry points.
"""

import ast
import contextlib
import copy
import inspect
import ipaddress
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from json import dumps
from types import TracebackType
from typing import Any, Literal

import requests

from foca.plugins.base import Plugin, check_plugin_class
from foca.plugins.checks import default_outbound
from foca.plugins.config import PluginsConfig
from foca.plugins.engine import PipelineRun, PluginHost, StageResult
from foca.plugins.errors import (
    GatewayError,
    InvalidSelection,
    InvalidVia,
    LoopDetected,
    NoBackendAvailable,
    PipelineRejected,
)
from foca.plugins.loader import LoadedPlugin
from foca.plugins.model import (
    Attachment,
    Backend,
    BackendResponse,
    Headers,
    InboundRequest,
    OutboundRequest,
    Principal,
    StageInfo,
)
from foca.plugins.records import Execution
from foca.plugins.stages import ForwardSnapshot
from foca.plugins.store import Store
from foca.plugins.wes import ATTACHMENT_FIELD
from foca.utils.http import (
    _METHOD,
    AddressNotAllowed,
    DeadlineExceeded,
    GuardedClient,
    HttpResponse,
    InvalidRequest,
    InvalidRequestURL,
    RequestNotSent,
    ResponseTooLarge,
    _check_json_body,
    _check_response_hooks,
    _redact,
    _split,
    is_public_address,
)

FRAMEWORK_MODULES = frozenset(
    {"connexion", "fastapi", "flask", "quart", "starlette", "werkzeug"}
)
"""Top-level modules of web frameworks that plugins must not import."""

FAILED_OUTCOMES = frozenset({"error", "invalid_output", "timeout"})
"""Outcomes of hook calls that break the plugin contract."""

THREAD_TIMEOUT = 60.0
"""Seconds that the concurrency check waits for its threads."""

PLUGIN_ID = "test.plugin"
"""Default identifier of plugins in the harness."""


class _Unset:
    """Type of `UNSET`."""

    def __repr__(self) -> str:
        """Get the representation, for signatures in the docs.

        Returns:
            `UNSET`.
        """
        return "UNSET"


UNSET: Any = _Unset()
"""Default of builder arguments, so that `None` can be passed as a value."""


# Builders


def make_principal(
    subject: str | None = "user",
    *,
    subject_type: Literal["user", "client"] | None = None,
    acting_for: str | None = None,
    groups: Iterable[str] = (),
    claims: Mapping[str, Any] | None = None,
    token: str | None = None,
    issuer: str | None = "https://login.example.org",
) -> Principal:
    """Build a caller.

    Args:
        subject: Subject.
        subject_type: Type of the subject (`user` or `client`); defaults
            to `user` if there is a subject.
        acting_for: User that a service client acts for.
        groups: Groups (roles).
        claims: Claims; default to `sub` and `iss`.
        token: Access token.
        issuer: Issuer.

    Returns:
        Principal.
    """
    if claims is None:
        claims = {"sub": subject, "iss": issuer}
    return Principal(
        subject=subject,
        subject_type=subject_type,
        acting_for=acting_for,
        issuer=issuer,
        groups=tuple(groups),
        claims=claims,
        token=token,
    )


SAMPLE_CWL = (
    b'cwlVersion: v1.2\nclass: CommandLineTool\nbaseCommand: "true"\n'
    b"inputs: []\noutputs: []\n"
)
"""Content of the workflow of :py:func:`make_run_request`."""


def make_run_request(
    workflow_url: str = "main.cwl",
    *,
    workflow_type: str = "CWL",
    workflow_type_version: str = "v1.2",
    workflow_params: Mapping[str, Any] | None = None,
    tags: Mapping[str, str] | None = None,
    attachments: Iterable[Attachment] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Build the payload of a WES run request, as plugins get it.

    Args:
        workflow_url: URL of the workflow, or the filename of an attachment.
        workflow_type: Type of the workflow.
        workflow_type_version: Version of the workflow type.
        workflow_params: Parameters of the workflow; none by default.
        tags: Tags; none by default.
        attachments: Attachments; by default, `main.cwl` with
            :py:data:`SAMPLE_CWL` (pass `[]` for none, for example, with a
            `workflow_url` of a remote workflow).
        fields: Other form fields, for example, `workflow_engine`.

    Returns:
        Run request (cf. :py:mod:`foca.plugins.wes`).
    """
    if attachments is None:
        attachments = [Attachment("main.cwl", SAMPLE_CWL, "text/plain")]
    return {
        "workflow_url": workflow_url,
        "workflow_type": workflow_type,
        "workflow_type_version": workflow_type_version,
        "workflow_params": dict(workflow_params or {}),
        "tags": dict(tags or {}),
        **fields,
        ATTACHMENT_FIELD: list(attachments),
    }


def make_inbound(
    payload: Any = UNSET,
    *,
    api: str = "tes",
    method: str = "POST",
    path: str | None = None,
    route: str | None = None,
    headers: Mapping[str, str] | None = None,
    query: Mapping[str, list[str]] | None = None,
    media_type: str | None = None,
) -> InboundRequest:
    """Build an inbound request.

    Args:
        payload: Payload (`None` for none); defaults to a minimal TES task,
            or for `api="wes"` to a WES run with an attached workflow (cf.
            :py:func:`make_run_request`).
        api: API of the request: `wes` for a WES run (`POST /runs`, as
            `multipart/form-data`), otherwise a TES task (`POST /tasks`).
        method: HTTP method.
        path: Path of the request; defaults to that of the API's operation.
        route: Route of the API operation; defaults to that of the API's
            operation.
        headers: Headers.
        query: Query parameters.
        media_type: Media type of the body; defaults to that of the API's
            operation.

    Returns:
        Inbound request.
    """
    if api == "wes":
        defaults = ("/ga4gh/wes/v1/runs", "/runs", "multipart/form-data")
        if payload is UNSET:
            payload = make_run_request()
    else:
        defaults = ("/ga4gh/tes/v1/tasks", "/tasks", "application/json")
        if payload is UNSET:
            payload = {"executors": [{"image": "alpine", "command": ["true"]}]}
    return InboundRequest(
        method=method,
        path=defaults[0] if path is None else path,
        route=defaults[1] if route is None else route,
        headers=Headers(headers or {}),
        query=dict(query or {}),
        media_type=defaults[2] if media_type is None else media_type,
        payload=payload,
    )


def make_backend(
    id: str = "a",
    url: str | None = None,
    *,
    labels: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> Backend:
    """Build a backend.

    Args:
        id: Identifier.
        url: URL; defaults to `https://<id>.example.org/ga4gh/tes/v1`.
        labels: Labels.
        kwargs: Other fields of :py:class:`foca.plugins.Backend`.

    Returns:
        Backend.
    """
    return Backend(
        id=id,
        url=url or f"https://{id}.example.org/ga4gh/tes/v1",
        labels=dict(labels or {}),
        **kwargs,
    )


def make_outbound(
    payload: Any = None,
    *,
    backend: Backend | None = None,
    method: str = "POST",
    path: str = "/tasks",
    headers: Mapping[str, str] | None = None,
) -> OutboundRequest:
    """Build an outbound request.

    Args:
        payload: Payload.
        backend: Backend; defaults to `make_backend()`.
        method: HTTP method.
        path: Path below the backend's URL.
        headers: Headers.

    Returns:
        Outbound request.
    """
    return OutboundRequest(
        backend=backend or make_backend(),
        method=method,
        path=path,
        headers=Headers(headers or {}),
        payload=payload,
    )


def make_response(
    status: int = 200,
    payload: Any = UNSET,
    *,
    client_payload: Any = UNSET,
    headers: Mapping[str, str] | None = None,
    client_headers: Mapping[str, str] | None = None,
) -> BackendResponse:
    """Build a response of a backend.

    Args:
        status: HTTP status.
        payload: Payload of the backend (`None` for none); defaults to
            `{"id": "remote-1"}`.
        client_payload: Payload for the client (`None` for none); defaults
            to the payload.
        headers: Headers of the backend.
        client_headers: Headers for the client.

    Returns:
        Response.
    """
    if payload is UNSET:
        payload = {"id": "remote-1"}
    return BackendResponse(
        status=status,
        headers=Headers(headers or {}),
        payload=payload,
        client_payload=payload if client_payload is UNSET else client_payload,
        client_headers=Headers(client_headers or {}),
    )


# Fake HTTP


@dataclass(frozen=True)
class HttpCall:
    """Request sent with :py:class:`FakeHttp`.

    Attributes:
        method: HTTP method.
        url: URL.
        params: Query parameters.
        headers: Headers.
        json: Body to send as JSON.
        data: Body to send as is.
        remaining: Seconds that were left for the request.
    """

    method: str
    url: str
    params: Mapping[str, Any] | None
    headers: Mapping[str, str] | None
    json: Any
    data: bytes | str | None
    remaining: float


@dataclass
class _FakeHttpState:
    """State shared by the clients of one :py:class:`FakeHttp`.

    Attributes:
        responses: Canned responses or errors, by method and URL.
        calls: Requests, in order.
        lock: Lock of the state.
    """

    responses: dict[tuple[str, str], list[HttpResponse | Exception]] = field(
        default_factory=dict
    )
    calls: list[HttpCall] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


class FakeHttp(GuardedClient):
    """Stand-in for `ctx.http`: records requests, returns canned responses.

    It sends nothing. Like :py:class:`foca.utils.http.GuardedClient`, it
    refuses other schemes than `https` (unless `allow_http`), invalid
    methods, bodies that are no JSON, invalid headers, hosts that are IP
    addresses that are not public (unless `allow_private_addresses`; host
    names are not resolved), requests after the deadline, and canned
    bodies beyond `max_response_size`; messages leave out user info,
    query and fragment of URLs. Query parameters are encoded as by
    `requests`. Requests without a
    canned response fail with :py:class:`foca.utils.http.RequestNotSent`
    (`no_canned_response`).

    Pass `client` as `http_client` of a host (as
    :py:class:`PluginHarness` does): the clients of all calls then share
    the responses and calls.

    Examples:
        >>> http = FakeHttp()
        >>> http.add("GET", "https://geo.example.org/", json={"lat": 1})
        >>> http.get("https://geo.example.org/").json()
        {'lat': 1}
        >>> [call.url for call in http.calls]
        ['https://geo.example.org/']
    """

    def __init__(self, *, _state: _FakeHttpState | None = None, **kwargs: Any) -> None:
        """Create the client.

        Args:
            _state: State shared with other clients (cf. `client()`).
            kwargs: Arguments of :py:class:`foca.utils.http.GuardedClient`.
        """
        super().__init__(**kwargs)
        self._state = _state or _FakeHttpState()

    @property
    def calls(self) -> list[HttpCall]:
        """Get the requests sent with this client and the clients it made.

        Returns:
            Requests, in order.
        """
        with self._state.lock:
            return list(self._state.calls)

    def client(self, **kwargs: Any) -> "FakeHttp":
        """Make a client that shares responses and calls with this one.

        Args:
            kwargs: Arguments of :py:class:`foca.utils.http.GuardedClient`
                (for example, the call's `deadline`); others are those of this
                client, also its `ca_bundle`.

        Returns:
            Client.
        """
        options = {"ca_bundle": self.ca_bundle, **self.options(), **kwargs}
        return FakeHttp(_state=self._state, **options)

    def options(self) -> dict[str, Any]:
        """Get the guard settings of this client.

        Returns:
            `timeout`, `allow_private_addresses`, `allow_http` and
            `max_response_size`.
        """
        return {
            "timeout": self.timeout,
            "allow_private_addresses": self.allow_private_addresses,
            "allow_http": self.allow_http,
            "max_response_size": self.max_response_size,
        }

    def add(
        self,
        method: str,
        url: str,
        *,
        status: int = 200,
        json: Any = UNSET,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
        error: Exception | None = None,
    ) -> None:
        """Add a canned response or error; each is returned once, in order.

        The last one of a method and URL is returned again for further
        requests.

        Args:
            method: HTTP method.
            url: URL, with the query string if the request has one
                (normalized as by `requests`, for example, `https://host` as
                `https://host/`).
            status: HTTP status.
            json: Body, as JSON (`None` for `null`).
            content: Body, if not `json`.
            headers: Headers.
            error: Error to raise instead, for example,
                :py:class:`foca.utils.http.RequestMaybeSent`.
        """
        result: HttpResponse | Exception
        if error is not None:
            result = error
        else:
            body = content if json is UNSET else dumps(json).encode()
            result = HttpResponse(
                status=status,
                headers={key.lower(): value for key, value in (headers or {}).items()},
                content=body,
            )
        # kept as given if invalid; requests to it are invalid then
        with contextlib.suppress(requests.RequestException):
            url = _prepared_url(method, url, None)
        with self._state.lock:
            self._state.responses.setdefault((method.upper(), url), []).append(result)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        data: bytes | str | None = None,
        auth: Any = None,
    ) -> HttpResponse:
        """Record a request and return its canned response.

        Args:
            method: HTTP method.
            url: URL.
            params: Query parameters, added to the URL as by `requests`
                (which is how the URL is recorded and looked up).
            headers: Headers.
            json: Body to send as JSON.
            data: Body to send as is.
            auth: Authentication (not used, but refused as by
                :py:class:`foca.utils.http.GuardedClient` if it adds response
                hooks).

        Returns:
            A copy of the canned response.

        Raises:
            InvalidRequestURL: The URL or method is invalid, or the scheme
                is not allowed.
            InvalidRequest: `json` is no JSON (`invalid_request`), a header
                is invalid (`invalid_header`), or `auth` adds response hooks
                (`invalid_request`).
            AddressNotAllowed: The host is an IP address that is not
                public.
            DeadlineExceeded: The deadline passed, also while waiting for
                other clients.
            RequestNotSent: There is no canned response.
            ResponseTooLarge: The canned body exceeds `max_response_size`.
            Exception: The canned error.
        """
        scheme, host, _ = _split(url)
        if scheme not in (("https", "http") if self.allow_http else ("https",)):
            raise InvalidRequestURL(f"Scheme not allowed: {scheme or '(none)'}")
        if not isinstance(method, str) or not _METHOD.fullmatch(method):
            raise InvalidRequestURL("Invalid HTTP method")
        if json is not None:
            _check_json_body(json, url)
        if not self.allow_private_addresses:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None  # host names are not resolved
            if address is not None and not is_public_address(address):
                raise AddressNotAllowed(
                    f"Host of {_redact(url)} has an address that is not public"
                )
        if self.remaining() <= 0:
            raise DeadlineExceeded(f"No time left for {_redact(url)}")
        try:
            url = _prepared_url(method, url, params, headers)
            if auth is not None:
                prepared = requests.Request(method, url, auth=auth).prepare()
                _check_response_hooks(prepared.hooks)
                _check_header_encoding(prepared)
        except (requests.exceptions.InvalidHeader, UnicodeEncodeError) as exc:
            raise InvalidRequest(
                f"Invalid header for {_redact(url)}", reason="invalid_header"
            ) from exc
        except (requests.RequestException, ValueError) as exc:
            raise InvalidRequestURL(f"Invalid URL: {type(exc).__name__}") from exc
        with self._state.lock:
            # checked again, in case waiting for other clients took long
            remaining = self.remaining()
            if remaining <= 0:
                raise DeadlineExceeded(f"No time left for {_redact(url)}")
            # copies, so that later changes by the caller do not show
            self._state.calls.append(
                HttpCall(
                    method.upper(),
                    url,
                    copy.deepcopy(params),
                    None if headers is None else dict(headers),
                    copy.deepcopy(json),
                    data,
                    remaining,
                )
            )
            queue = self._state.responses.get((method.upper(), url))
            result = (queue.pop(0) if len(queue) > 1 else queue[0]) if queue else None
        if result is None:
            raise RequestNotSent(
                f"No canned response for {method} {_redact(url)}",
                reason="no_canned_response",
            )
        if isinstance(result, Exception):
            raise result
        if len(result.content) > self.max_response_size:
            raise ResponseTooLarge(
                f"Response of {_redact(url)} exceeds {self.max_response_size} bytes"
            )
        # each call gets its own response, as from the real client
        return replace(result, headers=dict(result.headers))


def _prepared_url(
    method: str,
    url: str,
    params: Mapping[str, Any] | None,
    headers: Mapping[str, str] | None = None,
) -> str:
    """Build the URL of a request as `requests` does.

    Args:
        method: HTTP method.
        url: URL.
        params: Query parameters, if any.
        headers: Headers, if any, which `requests` checks.

    Returns:
        The URL as `requests` sends it.

    Raises:
        requests.RequestException: `requests` cannot prepare the URL, or
            a header is invalid (`requests.exceptions.InvalidHeader`).
        UnicodeEncodeError: Credentials in the URL, or the name or value of a
            header, can't be encoded, as when `http.client` sends them.
    """
    prepared = requests.Request(
        method.upper(), url, params=params, headers=dict(headers or {})
    ).prepare()
    _check_header_encoding(prepared)
    return str(prepared.url)


def _check_header_encoding(prepared: requests.PreparedRequest) -> None:
    """Check that headers can be encoded, as when `http.client` sends them.

    Args:
        prepared: Prepared request.

    Raises:
        UnicodeEncodeError: A header can't be encoded.
    """
    for name, value in prepared.headers.items():
        name.encode("ascii")
        if isinstance(value, str):
            value.encode("latin-1")


# Harness


class PluginHarness:
    """Run the hooks of one plugin through the real engine.

    The pipeline has one step with the plugin (`test`), with its
    parameters; `ctx.http` is a :py:class:`FakeHttp`. Each `run_*` method
    starts a new run (also in `run`, per thread), runs the earlier phases
    first (for example, `request` before `route`), and returns the output of its
    phase; the hook calls are in `executions`. Harnesses may be used from
    several threads at once. `ctx.store` keeps its entries in memory, for
    all runs of the harness (unless `store_backend` is passed), and `store`
    gives the tests the same entries.

    Attributes:
        plugin: Loaded plugin (one instance for all runs).
        host: Plugin host.
        http: Fake HTTP client of the calls.
        store: Store of the plugin (a property), with the entries of
            `ctx.store`.
    """

    @property
    def store(self) -> Store:
        """Get the plugin's store, for example, to add or check entries in tests.

        Returns:
            Store with the entries of `ctx.store`, without deadline.
        """
        return self.host.store(self.plugin.id)

    def __init__(
        self,
        plugin: type[Plugin[Any, Any]],
        *,
        config: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        plugin_id: str = PLUGIN_ID,
        api: str = "tes",
        on_failure: str = "fail",
        timeout: float | None = None,
        http: FakeHttp | None = None,
        defaults: Mapping[str, Any] | None = None,
        **host_kwargs: Any,
    ) -> None:
        """Create the harness.

        Args:
            plugin: Plugin class.
            config: Admin settings of the plugin.
            params: Parameters of the plugin in the step.
            plugin_id: Identifier of the plugin.
            api: API of the app.
            on_failure: `on_failure` of the step (`fail` or `skip`).
            timeout: Timeout of the step, in seconds; defaults to
                `plugins.defaults.step_timeout`.
            http: Fake HTTP client; defaults to one without responses. Its
                guard settings (for example, `allow_http`) apply to the calls,
                unless `defaults` sets `http`.
            defaults: `plugins.defaults` (for example, `workers`).
            host_kwargs: Other arguments of
                :py:class:`foca.plugins.PluginHost` (for example, `validate`).

        Raises:
            ValueError: The class is not a valid plugin for the API, or the
                config or parameters are invalid.
        """
        step: dict[str, Any] = {
            "id": "test",
            "plugin": plugin_id,
            "params": dict(params or {}),
            "on_failure": on_failure,
        }
        if timeout is not None:
            step["timeout"] = timeout
        self.http = http or FakeHttp()
        defaults = dict(defaults or {})
        if http is not None and "http" not in defaults:
            # the engine passes `plugins.defaults.http` to each client
            options = http.options()
            options.pop("timeout")  # the step's
            defaults["http"] = options
        conf = PluginsConfig.model_validate(
            {
                "available": {plugin_id: {"config": dict(config or {})}},
                "pipeline": [step],
                "client_pipelines": {"append": []},
                "defaults": defaults,
            }
        )
        cls = check_plugin_class(plugin, plugin_id=plugin_id, api=api)
        self.plugin = LoadedPlugin(
            id=plugin_id,
            cls=cls,
            instance=cls(plugin_id, cls.Config.model_validate(dict(config or {}))),
            distribution=None,
            version=None,
            entry_point=_reference(cls),
            record_digest=None,
            available=conf.available[plugin_id],
        )
        # closes the plugin if it fails
        self.host = PluginHost(
            conf,
            api=api,
            plugins={plugin_id: self.plugin},
            http_client=self.http.client,
            **host_kwargs,
        )
        self._local = threading.local()

    @property
    def run(self) -> PipelineRun | None:
        """Get the last run of this thread.

        Returns:
            Run, if any.
        """
        return getattr(self._local, "run", None)

    @property
    def executions(self) -> list[Execution]:
        """Get the hook calls of the last run.

        Returns:
            Records of the calls, in order.
        """
        run = self.run
        return list(run.executions) if run is not None else []

    def start(
        self,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        **kwargs: Any,
    ) -> PipelineRun:
        """Start a run.

        Args:
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            kwargs: Other arguments of
                :py:meth:`foca.plugins.PluginHost.start`.

        Returns:
            Run.
        """
        kwargs.setdefault("request_id", "test-request")
        run = self.host.start(
            inbound or make_inbound(api=self.host.api),
            principal or make_principal(),
            **kwargs,
        )
        self._local.run = run
        return run

    def run_request(
        self,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
    ) -> InboundRequest:
        """Run the `request` phase.

        Args:
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.

        Returns:
            The inbound request after the phase.
        """
        return self.start(inbound, principal).request()

    def run_route(
        self,
        candidates: Sequence[Backend] | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
    ) -> list[Backend]:
        """Run the `request` and `route` phases.

        Args:
            candidates: Candidates; default to backends `a`, `b` and `c`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.

        Returns:
            Candidates after the `route` phase.
        """
        run = self._started(inbound, principal, request)
        return run.route(_candidates(candidates))

    def run_forward(
        self,
        backend: Backend | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
        refusal_retry: bool = False,
    ) -> OutboundRequest | None:
        """Run the `request` and `forward` phases for one backend.

        The attempt is then reported as failed (`test_done`).

        Args:
            backend: Backend; defaults to `make_backend()`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.
            refusal_retry: Whether to run the `forward` phase as in the retry
                of a refused attempt (`ctx.refusal_retry` set), whether or
                not the plugin asked for one.

        Returns:
            The outbound request after the phase, or `None` if the
            `forward` step failed (cf. `executions`).
        """
        run = self._started(inbound, principal, request)
        if refusal_retry:
            budget = run.host.conf.defaults.forward_timeout
            attempt = run._attempt(
                backend or make_backend(),
                default_outbound,
                time.monotonic() + budget,
                refusal_retry=True,
            )
            if attempt is None:
                return None
            attempt.failed("test_done")
            return attempt.outbound
        try:
            for attempt in run.attempts([backend or make_backend()]):
                attempt.failed("test_done")
                return attempt.outbound
        except NoBackendAvailable:
            pass
        return None

    def run_refused(
        self,
        reason: str = "http_413",
        backend: Backend | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
    ) -> list[OutboundRequest]:
        """Run the attempts at one backend that refuses them.

        The first attempt is reported as failed with `reason`; if the engine
        retries it (cf. :py:meth:`foca.plugins.Context.retry_on_refusal`),
        the retry is reported as failed (`test_done`). The attempt records
        are in `run.attempt_records`.

        Args:
            reason: Reason code of the refusal, for example, `http_413`.
            backend: Backend; defaults to `make_backend()`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.

        Returns:
            The outbound requests of the attempts after the `forward` phase:
            the refused one and, if any, the retry; empty if the first
            `forward` step failed, and without a retry whose `forward` step
            failed (cf. `executions`).
        """
        run = self._started(inbound, principal, request)
        outbounds = []
        with contextlib.suppress(NoBackendAvailable):
            for attempt in run.attempts([backend or make_backend()]):
                outbounds.append(attempt.outbound)
                attempt.failed(reason if attempt.retry_of is None else "test_done")
        return outbounds

    def run_forward_stage(
        self,
        stage: StageInfo,
        payload: Any = UNSET,
        backend: Backend | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
    ) -> OutboundRequest:
        """Run the `forward` phase for a later stage.

        As :py:meth:`run_forward_stage_result`, but returns only the
        outbound request.

        Args:
            stage: Name and number of the stage.
            payload: Payload of the stage; defaults to the payload of the
                inbound request after the `request` phase.
            backend: Backend of both stages; defaults to `make_backend()`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.

        Returns:
            The outbound request of the stage after the phase.

        Raises:
            NoBackendAvailable: The first stage's `forward` step failed.
            PipelineRejected: The plugin rejected the stage.
            PipelineFailed: The plugin failed in the stage.
            ValueError: The plugin's state can't be in a snapshot (cf.
                :py:meth:`foca.plugins.PipelineRun.forward_snapshot`).
        """
        return self.run_forward_stage_result(
            stage, payload, backend, inbound, principal, request=request
        ).outbound

    def run_forward_stage_result(
        self,
        stage: StageInfo,
        payload: Any = UNSET,
        backend: Backend | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
    ) -> StageResult:
        """Run the `forward` phase for a later stage, and return its run.

        Runs the `request` phase, the `forward` phase of an attempt that is
        then accepted (and its `response` phase), takes the run's snapshot,
        and runs the `forward` phase for the stage from it (cf.
        :py:meth:`foca.plugins.PluginHost.forward_stage_result`), as an app
        that stored the snapshot would, with `ctx.stage` set. `run` (and
        `executions`) of the harness stay those of the first stage.

        Args:
            stage: Name and number of the stage.
            payload: Payload of the stage; defaults to the payload of the
                inbound request after the `request` phase.
            backend: Backend of both stages; defaults to `make_backend()`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.

        Returns:
            The outbound request of the stage after the phase, and the
            stage's run (its `executions`, with the hook's annotations and
            changes, and its provenance).

        Raises:
            NoBackendAvailable: The first stage's `forward` step failed.
            PipelineRejected: The plugin rejected the stage.
            PipelineFailed: The plugin failed in the stage.
            ValueError: The plugin's state can't be in a snapshot (cf.
                :py:meth:`foca.plugins.PipelineRun.forward_snapshot`).
        """
        backend = backend or make_backend()
        run = self._started(inbound, principal, request)
        for attempt in run.attempts([backend]):
            attempt.succeeded(make_response(), remote_id="remote-1")
            break
        if payload is UNSET:
            payload = copy.deepcopy(run.inbound.payload)
        snapshot = ForwardSnapshot.model_validate_json(
            run.forward_snapshot().model_dump_json()
        )  # as stored
        return self.host.forward_stage_result(snapshot, backend, payload, stage)

    def run_response(
        self,
        response: BackendResponse | None = None,
        backend: Backend | None = None,
        inbound: InboundRequest | None = None,
        principal: Principal | None = None,
        *,
        request: bool = True,
    ) -> BackendResponse:
        """Run the `request`, `forward` and `response` phases.

        Args:
            response: Response of the backend; defaults to
                `make_response()`.
            backend: Backend; defaults to `make_backend()`.
            inbound: Inbound request; defaults to `make_inbound()` of the
                harness's API.
            principal: Caller; defaults to `make_principal()`.
            request: Whether to run the `request` phase first.

        Returns:
            The response after the phase.

        Raises:
            NoBackendAvailable: The `forward` step failed.
        """
        run = self._started(inbound, principal, request)
        for attempt in run.attempts([backend or make_backend()]):
            return attempt.succeeded(response or make_response(), remote_id="remote-1")
        raise AssertionError("unreachable")  # pragma: no cover

    def _started(
        self,
        inbound: InboundRequest | None,
        principal: Principal | None,
        request: bool,
    ) -> PipelineRun:
        """Start a run, and run its `request` phase if wanted.

        Args:
            inbound: Inbound request, if any.
            principal: Caller, if any.
            request: Whether to run the `request` phase.

        Returns:
            Run.
        """
        run = self.start(inbound, principal)
        if request:
            run.request()
        return run

    def close(self) -> None:
        """Close the host and the plugin."""
        self.host.close()

    def __enter__(self) -> "PluginHarness":
        """Use the harness as a context manager.

        Returns:
            The harness.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the harness.

        Args:
            exc_type: Type of the exception, if any.
            exc: Exception, if any.
            traceback: Traceback, if any.
        """
        self.close()


def _candidates(candidates: Sequence[Backend] | None) -> list[Backend]:
    """Get the candidates of a route phase.

    Args:
        candidates: Candidates, if given.

    Returns:
        The candidates, or backends `a`, `b` and `c`.
    """
    if candidates is None:
        return [make_backend(name) for name in "abc"]
    return list(candidates)


def _reference(target: Any) -> str:
    """Get the object reference of a class.

    Args:
        target: Class or other object.

    Returns:
        `module:qualname`.
    """
    module = getattr(target, "__module__", None) or "unknown"
    name = getattr(target, "__qualname__", None) or type(target).__name__
    return f"{module}:{name}"


# Contract


class ContractViolation(AssertionError):
    """A plugin breaks the plugin contract.

    Attributes:
        problems: Descriptions of the problems.
    """

    def __init__(self, plugin: str, problems: Sequence[str]) -> None:
        """Create the error.

        Args:
            plugin: Reference of the plugin.
            problems: Descriptions of the problems.
        """
        self.problems = list(problems)
        lines = "\n".join(f"- {problem}" for problem in self.problems)
        super().__init__(f"Plugin {plugin} breaks the plugin contract:\n{lines}")


def framework_imports(plugin: type[Any]) -> list[str] | None:
    """Find imports of web frameworks in the module of a plugin.

    A lint, not a guarantee: only the module that defines the class is
    scanned (not the modules it imports), for `import` statements and calls
    of `__import__()` and `import_module()` (also under an alias) with
    literal names, positional or as keyword `name`.

    Args:
        plugin: Plugin class.

    Returns:
        Imported framework modules (cf. `FRAMEWORK_MODULES`), sorted;
        `None` if the module source is not available.
    """
    try:
        source = inspect.getsource(inspect.getmodule(plugin))  # type: ignore[arg-type]
    except (OSError, TypeError):
        return None
    tree = ast.parse(source)
    # local names of `import_module` (e.g., `from importlib import
    # import_module as load`)
    aliases = {"__import__", "import_module"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "importlib"
        for alias in node.names
        if alias.name == "import_module" and alias.asname
    }
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module]
        elif (name := _dynamic_import(node, aliases)) is not None:
            names = [name]
        else:
            continue
        found.update(name for name in names if name.split(".")[0] in FRAMEWORK_MODULES)
    return sorted(found)


def _dynamic_import(node: ast.AST, aliases: set[str]) -> str | None:
    """Get the module that a node imports by literal name at runtime.

    Args:
        node: Node of a syntax tree.
        aliases: Names of the import functions in the module.

    Returns:
        The module name if the node is a call of one of the `aliases` (also
        as an attribute, e.g., `importlib.import_module()`) whose first
        argument (or keyword `name`) is a string literal, else `None`.
    """
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else None
    )
    if name not in aliases:
        return None
    first = (
        node.args[0]
        if node.args
        else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
    )
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def check_plugin_contract(
    plugin: type[Plugin[Any, Any]],
    *,
    config: Mapping[str, Any] | None = None,
    params: Mapping[str, Any] | None = None,
    api: str = "tes",
    plugin_id: str = PLUGIN_ID,
    inbound: InboundRequest | None = None,
    candidates: Sequence[Backend] | None = None,
    response: BackendResponse | None = None,
    http: FakeHttp | None = None,
    threads: int = 20,
) -> None:
    """Check that a plugin meets the plugin contract.

    Checks the class (cf. :py:func:`foca.plugins.base.check_plugin_class`),
    a title (docstring or `title`), the JSON Schema of `Config` (and that
    those of `Config` and `Params` serialize), that its module imports no
    web framework, and that its hooks succeed (or reject, or do not apply)
    on the sample inputs through the engine: once, and with one instance
    from several threads at once.
    Each of these runs calls `forward` hooks several times: for an attempt
    (also before the `response` phase), for the retry of a refused attempt
    (`ctx.refusal_retry` set), and for an accepted first stage and a later
    stage (`ctx.stage` set, cf. :py:meth:`PluginHarness.run_forward_stage`)
    from its snapshot, whose caller has a token; states that can't be in
    the snapshot (cf. :py:meth:`foca.plugins.PipelineRun.forward_snapshot`)
    are problems. All runs share the harness, so they use the canned
    responses of `http` and the entries of `ctx.store` one after the other.
    Phases after `request` run after the plugin's `request` hook, so that
    they get its `ctx.state`, or without it if it rejected the sample or
    failed, so that this does not hide them; rejections are fine, except in
    the `response` phase, where they count as errors. The engine itself
    enforces copy semantics (hooks get copies, `ctx.original` is a copy,
    failed calls change nothing) and route subsets (other backends give
    `invalid_output` outcomes).

    Args:
        plugin: Plugin class.
        config: Admin settings for the checks.
        params: Parameters for the checks.
        api: API of the app.
        plugin_id: Identifier of the plugin.
        inbound: Sample inbound request; defaults to
            `make_inbound(api=api)`.
        candidates: Sample candidates; default to backends `a`, `b`, `c`.
        response: Sample response; defaults to `make_response()`.
        http: Fake HTTP client with the responses the plugin needs.
        threads: Number of threads of the concurrency check.

    Raises:
        ContractViolation: The plugin breaks the contract; lists all
            problems found.
        ValueError: `threads` is less than 1.
    """
    if threads < 1:
        raise ValueError(f"threads must be at least 1, not {threads}")
    reference = _reference(plugin)
    problems: list[str] = []
    try:
        check_plugin_class(plugin, plugin_id=plugin_id, api=api)
    except Exception as exc:  # e.g., errors of custom schema code
        raise ContractViolation(reference, [str(exc)]) from exc
    if not (plugin.title or "").strip() and not (plugin.__doc__ or "").strip():
        problems.append("No title: add a docstring or set `title`")
    for name in ("Config", "Params"):
        try:
            dumps(getattr(plugin, name).model_json_schema())
        except Exception as exc:
            problems.append(f"`{name}` exports no JSON Schema: {exc}")
    imports = framework_imports(plugin)
    if imports is None:
        problems.append(
            f"Source of module {plugin.__module__!r} not found: framework"
            " imports not checked"
        )
    elif imports:
        problems.append(
            f"Imports web frameworks {imports}: use `foca.plugins.model` data"
        )
    try:
        harness = PluginHarness(
            plugin,
            config=config,
            params=params,
            api=api,
            plugin_id=plugin_id,
            http=http,
            defaults={"workers": threads},
        )
    except Exception as exc:
        problems.append(f"Not usable with the given config and params: {exc}")
        raise ContractViolation(reference, problems) from exc
    try:
        problems.extend(
            _check_hooks(harness, inbound, candidates, response, label="once")
        )
        problems.extend(_check_threads(harness, inbound, candidates, response, threads))
    finally:
        harness.close()
    if problems:
        raise ContractViolation(reference, problems)


_REFUSAL_RETRY = "refusal retry"
"""Name of the check of `forward` hooks in a retry of a refused attempt."""

_LATER_STAGE = "later stage"
"""Name of the check of a later stage, from a snapshot of the request."""

_CONTRACT_STAGE = StageInfo(name="contract", number=1)
"""Stage of the later-stage run of :py:func:`check_plugin_contract`."""

_CONTRACT_TOKEN = "foca-contract-check-token"  # noqa: S105 (not a secret)
"""Token of the caller of the later-stage run of
:py:func:`check_plugin_contract`, which no snapshot may hold."""


def _check_hooks(
    harness: PluginHarness,
    inbound: InboundRequest | None,
    candidates: Sequence[Backend] | None,
    response: BackendResponse | None,
    label: str,
) -> list[str]:
    """Run each phase of a plugin once, and list failed calls.

    Args:
        harness: Harness of the plugin.
        inbound: Sample inbound request, if any.
        candidates: Sample candidates, if any.
        response: Sample response, if any.
        label: Label of the check, for messages.

    Returns:
        Problems.
    """
    phases = harness.plugin.cls.phases()
    # later phases after the request hook, so that they get its state, but
    # without it if it rejected the sample or failed, so that this does not
    # hide them
    after = {"request": True}
    runs: list[tuple[str, Callable[[], Any]]] = [
        ("request", lambda: harness.run_request(_copy(inbound)))
    ]
    if "route" in phases:
        runs.append(
            (
                "route",
                lambda: harness.run_route(
                    candidates, _copy(inbound), request=after["request"]
                ),
            )
        )
    if "forward" in phases:
        runs.append(
            (
                "forward",
                lambda: harness.run_forward(
                    None, _copy(inbound), request=after["request"]
                ),
            )
        )
        # once as in the retry of a refused attempt (`ctx.refusal_retry`)
        runs.append(
            (
                _REFUSAL_RETRY,
                lambda: harness.run_forward(
                    None,
                    _copy(inbound),
                    request=after["request"],
                    refusal_retry=True,
                ),
            )
        )
    if "response" in phases:
        runs.append(
            (
                "response",
                lambda: harness.run_response(
                    _copy(response), None, _copy(inbound), request=after["request"]
                ),
            )
        )
    problems = []
    for phase, run in runs:
        where = f"{_REFUSAL_RETRY}, {label}" if phase == _REFUSAL_RETRY else label
        error = None
        try:
            run()
        except PipelineRejected:
            after["request"] = after["request"] and phase != "request"
            continue
        except Exception as exc:
            hook = "forward" if phase == _REFUSAL_RETRY else phase
            error = f"{hook} ({where}): {type(exc).__name__}: {exc}"
        if phase == "request" and (
            error or any(e.outcome in FAILED_OUTCOMES for e in harness.executions)
        ):
            after["request"] = False
        failed = [
            f"{execution.phase} ({where}): outcome {execution.outcome}"
            f" ({execution.error})"
            + (
                ": rejections count as errors in the response phase"
                if execution.outcome == "rejected"
                else ""
            )
            for execution in harness.executions
            if execution.outcome in FAILED_OUTCOMES
            or (execution.phase == "response" and execution.outcome == "rejected")
        ]
        problems.extend(failed or ([error] if error else []))
    problems.extend(
        _check_later_stage(
            harness, inbound, after["request"], f"{_LATER_STAGE}, {label}"
        )
    )
    return problems


def _check_later_stage(
    harness: PluginHarness,
    inbound: InboundRequest | None,
    request: bool,
    where: str,
) -> list[str]:
    """Run a later stage from a snapshot, and list what failed.

    Takes the snapshot of an accepted first stage, with a caller that has a
    token, and runs the `forward` phase for a later stage from it (cf.
    :py:meth:`PluginHarness.run_forward_stage`), as apps with stages do.

    Args:
        harness: Harness of the plugin.
        inbound: Sample inbound request, if any.
        request: Whether to run the `request` phase first.
        where: Label of the check, for messages.

    Returns:
        Problems: states that can't be in a snapshot (e.g., no JSON data, or
        the caller's token), and failed calls of the stage.
    """
    backend = make_backend()
    taken = _stage_snapshot(harness, inbound, request, backend, where)
    if isinstance(taken, list):
        return taken
    snapshot, payload = taken
    try:
        harness.host.forward_stage(snapshot, backend, payload, _CONTRACT_STAGE)
    except PipelineRejected:
        return []
    except GatewayError as exc:  # e.g., `PipelineFailed`, with the stage's run
        return _failed_calls(exc, where)
    except Exception as exc:  # e.g., errors of the harness's app checks
        return [f"forward ({where}): {type(exc).__name__}: {exc}"]
    return []


def _stage_snapshot(
    harness: PluginHarness,
    inbound: InboundRequest | None,
    request: bool,
    backend: Backend,
    where: str,
) -> tuple[ForwardSnapshot, Any] | list[str]:
    """Run an accepted first stage, and take its snapshot as stored.

    Args:
        harness: Harness of the plugin.
        inbound: Sample inbound request, if any.
        request: Whether to run the `request` phase first.
        backend: Backend of the first stage.
        where: Label of the check, for messages.

    Returns:
        The snapshot and the payload after the `request` phase; or the
        problems if there is none (none for rejections, failures of the
        first stage's `forward` step and errors of the sample inputs, which
        the checks of the first stage's phases report).
    """
    try:
        run = harness._started(
            _copy(inbound), make_principal(token=_CONTRACT_TOKEN), request
        )
        for attempt in run.attempts([backend]):
            attempt.succeeded(make_response(), remote_id="remote-1")
            break
    except (PipelineRejected, InvalidSelection, LoopDetected, InvalidVia):
        return []
    except NoBackendAvailable as exc:
        # failed calls of this caller only (e.g., hooks that need a token);
        # without any, the checks of the first stage's phases report it
        return _failed_calls(exc, where, fallback=False)
    except GatewayError as exc:  # e.g., `PipelineFailed` with this caller
        return _failed_calls(exc, where)
    try:
        snapshot = ForwardSnapshot.model_validate_json(
            run.forward_snapshot().model_dump_json()
        )
    except ValueError as exc:
        return [f"forward ({where}): no snapshot for later stages: {exc}"]
    return snapshot, copy.deepcopy(run.inbound.payload)


def _failed_calls(
    error: GatewayError, where: str, *, fallback: bool = True
) -> list[str]:
    """List the failed calls of a gateway error's run.

    Args:
        error: Gateway error, e.g., `PipelineFailed`.
        where: Label of the check, for messages.
        fallback: Whether to name the error itself if its run has no
            failed call (or it has no run).

    Returns:
        Problems: the failed calls of the error's run, or the error itself
        if it has no failed call and `fallback` is set.
    """
    executions = error.run.executions if error.run is not None else []
    failed = [
        f"{execution.phase} ({where}): outcome {execution.outcome} ({execution.error})"
        for execution in executions
        if execution.outcome in FAILED_OUTCOMES
    ]
    if failed or not fallback:
        return failed
    return [f"{where}: {type(error).__name__}: {error}"]


def _check_threads(
    harness: PluginHarness,
    inbound: InboundRequest | None,
    candidates: Sequence[Backend] | None,
    response: BackendResponse | None,
    threads: int,
) -> list[str]:
    """Run the phases of a plugin from several threads at once.

    Args:
        harness: Harness of the plugin.
        inbound: Sample inbound request, if any.
        candidates: Sample candidates, if any.
        response: Sample response, if any.
        threads: Number of threads.

    Returns:
        Problems, once each.
    """
    barrier = threading.Barrier(threads)
    found: list[str] = []
    lock = threading.Lock()

    def work() -> None:
        try:
            barrier.wait(timeout=THREAD_TIMEOUT)
            problems = _check_hooks(harness, inbound, candidates, response, "threads")
        except Exception as exc:  # e.g., threading.BrokenBarrierError
            problems = [f"threads: {type(exc).__name__}: {exc}"]
        with lock:
            found.extend(problems)

    workers = [threading.Thread(target=work) for _ in range(threads)]
    for worker in workers:
        worker.start()
    end = time.monotonic() + THREAD_TIMEOUT
    for worker in workers:
        worker.join(max(0.0, end - time.monotonic()))
    if any(worker.is_alive() for worker in workers):
        found.append(f"threads: calls did not end within {THREAD_TIMEOUT} s")
    return sorted(set(found))


def _copy(value: Any) -> Any:
    """Copy a sample input, so that each run gets its own.

    Args:
        value: Sample, or `None`.

    Returns:
        A deep copy, or `None`.
    """
    return copy.deepcopy(value)


# Entry points


@dataclass
class FakeDistribution:
    """Distribution of fake entry points.

    Attributes:
        name: Distribution name.
        version: Version.
        record: Content of the `RECORD` file, if any.
    """

    name: str = "fake-plugins"
    version: str = "1.2.0"
    record: str | None = "fake/__init__.py,sha256=abc,10\n"

    def read_text(self, filename: str) -> str | None:
        """Read a metadata file.

        Args:
            filename: File name.

        Returns:
            The `RECORD` file, or `None`.
        """
        return self.record if filename == "RECORD" else None


@dataclass
class FakeEntryPoint:
    """Entry point of a fake plugin, of the group `foca.plugins`.

    Attributes:
        name: Name (plugin identifier).
        target: Object that the entry point refers to.
        dist: Distribution.
        loaded: Number of loads.
        group: Entry point group.
    """

    name: str
    target: Any
    dist: FakeDistribution | None = field(default_factory=FakeDistribution)
    loaded: int = 0
    group: str = "foca.plugins"

    @property
    def value(self) -> str:
        """Get the object reference.

        Returns:
            `module:qualname` of the target.
        """
        return _reference(self.target)

    def load(self) -> Any:
        """Load the target.

        Returns:
            The target.
        """
        self.loaded += 1
        return self.target


def fake_entry_points(
    plugins: Mapping[str, Any],
    dist: FakeDistribution | None = None,
) -> Callable[[], list[FakeEntryPoint]]:
    """Get a function listing fake entry points.

    Pass it as `find_entry_points` of
    :py:func:`foca.plugins.loader.load_plugins`.

    Args:
        plugins: Targets (plugin classes) by plugin identifier.
        dist: Distribution of the entry points; defaults to
            `fake-plugins` 1.2.0.

    Returns:
        Function returning the entry points (the same objects each time).
    """
    eps = [
        FakeEntryPoint(name, target, dist=dist or FakeDistribution())
        for name, target in plugins.items()
    ]
    return lambda: list(eps)
