"""Tests of the guarded HTTP client (`foca.utils.http`).

Requests go to a local server only (loopback), never to the network.
"""

import contextlib
import ipaddress
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import requests.adapters
import requests.auth
import urllib3

from foca.plugins.backends import registry
from foca.plugins.config import HttpConfig
from foca.utils import http
from foca.utils.http import (
    AddressNotAllowed,
    DeadlineExceeded,
    GuardedClient,
    HostNotResolved,
    HttpError,
    InvalidRequest,
    InvalidRequestURL,
    RequestMaybeSent,
    RequestNotSent,
    ResolverBusy,
    ResponseTooLarge,
    check_public_host,
    fetch_json,
    is_public_address,
)

# Locations of the redirects of the local test server, by path
REDIRECTS = {
    "/redirect": "http://127.0.0.1:1/",
    "/redirect-endless": "http://127.0.0.1:1/",
    "/redirect-invalid": "http://[invalid/",
}


def fake_lookup(
    monkeypatch: pytest.MonkeyPatch,
    lookup: Callable[..., Any],
    *,
    thread: threading.Thread | None = None,
) -> None:
    """Replace the system lookup for FOCA's resolver threads or a single thread.

    Other threads, e.g. monitors of MongoDB clients of earlier tests, look up
    hosts at any time. They keep the real lookup, so tests can count calls.

    Args:
        monkeypatch: Fixture of the calling test.
        lookup: Replacement of `socket.getaddrinfo`.
        thread: Thread whose lookups use `lookup`; if `None`, threads named
            `foca-http-resolve`.
    """
    real = socket.getaddrinfo

    def route(*args: Any, **kwargs: Any) -> Any:
        current = threading.current_thread()
        own = (
            current is thread
            if thread is not None
            else current.name == "foca-http-resolve"
        )
        return (lookup if own else real)(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", route)


class Handler(BaseHTTPRequestHandler):
    """Handler of the local test server."""

    def log_message(self, format: str, *args: Any) -> None:
        """Don't log.

        Args:
            format: Format.
            args: Arguments.
        """

    def do_GET(self) -> None:
        """Answer by path."""
        if self.path in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[self.path])
            self.end_headers()
            with contextlib.suppress(OSError):
                while self.path == "/redirect-endless":
                    self.wfile.write(b"x" * 65536)
                    self.wfile.flush()
                    time.sleep(0.001)
            return
        if self.path == "/no-answer":
            self.close_connection = True
            return
        if self.path == "/slow":
            # one byte every 20 ms for 5 s, or until the client hangs up
            self.send_response(200)
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(250):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.02)
            return
        if self.path == "/cookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "session=secret; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/echo-cookie":
            body = (self.headers.get("Cookie") or "").encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"[1, 2]" if self.path != "/large" else b"x" * 2048
        if self.path == "/text":
            body = b"not json"
        self.send_response(200 if self.path != "/missing" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        """Echo the body."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(201)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    """Run a local HTTP server.

    Yields:
        Base URL of the server.
    """
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


# Seconds that requests in deadline tests get before their deadline: enough
# for the client to connect also on slow, busy runners (coverage, debug
# logs), so that only the read can reach the deadline
CONNECT_ROOM = 1.0


class FakeClock:
    """Clock of :py:mod:`foca.utils.http` that moves only when told.

    Attributes:
        now: Current `time.monotonic()` value.
    """

    def __init__(self) -> None:
        """Start the clock at zero."""
        self.now = 0.0

    def monotonic(self) -> float:
        """Get the current time.

        Returns:
            Seconds.
        """
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward.

        Args:
            seconds: Seconds.
        """
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Replace the clock of :py:mod:`foca.utils.http` with a fake one.

    Budgets and deadlines then depend on the fake time only; timers and
    socket timeouts still run in real time. The fake `time` module has
    `monotonic` only (all that the module uses), so that other uses fail
    loudly instead of mixing real and fake time.

    Args:
        monkeypatch: Pytest fixture.

    Returns:
        Fake clock.
    """
    fake = FakeClock()
    monkeypatch.setattr(http, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


def local(**kwargs: Any) -> GuardedClient:
    """Create a client for the local server.

    Args:
        kwargs: Other arguments of the client.

    Returns:
        Client allowing `http` and private addresses.
    """
    return GuardedClient(allow_http=True, allow_private_addresses=True, **kwargs)


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("10.0.0.1", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("192.0.2.1", False),
        ("224.0.0.1", False),
        ("2001:4860:4860::8888", True),
        ("::1", False),
        ("fe80::1", False),
        ("fd00::1", False),
        ("fec0::1", False),
        ("ff0e::1", False),
        ("::ffff:10.0.0.1", False),
        ("::ffff:8.8.8.8", True),
        ("64:ff9b::a00:1", False),
        ("64:ff9b::808:808", True),
        ("::a00:1", False),
    ],
)
def test_is_public_address(address: str, public: bool) -> None:
    """Only globally reachable unicast addresses are public."""
    assert is_public_address(ipaddress.ip_address(address)) is public


def test_check_public_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hosts must resolve to public addresses only."""
    check_public_host("https://8.8.8.8/")
    with pytest.raises(AddressNotAllowed, match="zone"):
        check_public_host("https://[fe80::1%25eth0]/")
    with pytest.raises(AddressNotAllowed):
        check_public_host("https://10.0.0.1/")

    def resolve(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        if host == "unknown.example.org":
            raise socket.gaierror("unknown")
        if host == "none.example.org":
            return []
        if host == "odd.example.org":
            return [(None, None, None, "", ("not-an-ip", 443))]
        return [
            (None, None, None, "", ("8.8.8.8", 443)),
            (None, None, None, "", ("10.0.0.1", 443)),
        ]

    fake_lookup(monkeypatch, resolve)
    with pytest.raises(HostNotResolved, match="gaierror"):
        check_public_host("https://unknown.example.org/")
    with pytest.raises(HostNotResolved, match="no address"):
        check_public_host("https://none.example.org/")
    with pytest.raises(AddressNotAllowed, match="not-an-ip"):
        check_public_host("https://odd.example.org/")
    with pytest.raises(AddressNotAllowed, match=r"10\.0\.0\.1"):
        check_public_host("https://mixed.example.org:8443/")


def test_request(server: str) -> None:
    """Requests return the whole response."""
    client = local()
    response = client.get(f"{server}/ok", params={"a": "1"})
    assert response.status == 200
    assert response.json() == [1, 2]
    assert response.headers["content-type"] == "application/json"
    response = client.post(f"{server}/echo", json={"a": 1})
    assert response.status == 201
    assert response.json() == {"a": 1}
    client.close()
    client.close()


def test_private_addresses_refused(server: str) -> None:
    """Connections to addresses that are not public are refused."""
    client = GuardedClient(allow_http=True)
    with pytest.raises(AddressNotAllowed) as info:
        client.get(f"{server}/ok")
    assert info.value.reason == "not_public"
    assert isinstance(info.value, RequestNotSent)


def test_https_connections_checked(server: str) -> None:
    """HTTPS connections are checked before the TLS handshake."""
    port = server.rsplit(":", 1)[1]
    with pytest.raises(AddressNotAllowed):
        GuardedClient().get(f"https://127.0.0.1:{port}/")


def test_redirects_not_followed(server: str) -> None:
    """Redirects are returned as responses."""
    response = local().get(f"{server}/redirect")
    assert response.status == 302
    assert response.headers["location"] == "http://127.0.0.1:1/"


def test_redirect_bodies_limited(server: str) -> None:
    """The bodies of redirects are read within the size limit."""
    with pytest.raises(ResponseTooLarge):
        local(max_response_size=1024, timeout=2).get(f"{server}/redirect-endless")


def test_redirect_to_invalid_url_returned(server: str) -> None:
    """Redirects are returned, whatever URL they point to."""
    response = local().get(f"{server}/redirect-invalid")
    assert response.status == 302
    assert response.headers["location"] == "http://[invalid/"


def test_schemes() -> None:
    """Only `https` is allowed by default."""
    with pytest.raises(InvalidRequestURL, match="http"):
        GuardedClient().get("http://example.org/")
    with pytest.raises(InvalidRequestURL, match="none"):
        GuardedClient().get("example.org")
    with pytest.raises(InvalidRequestURL, match="InvalidURL"):
        GuardedClient().get("https://")


def test_size_limit(server: str) -> None:
    """Responses larger than the limit are refused."""
    with pytest.raises(ResponseTooLarge) as info:
        local(max_response_size=1024).get(f"{server}/large")
    assert isinstance(info.value, RequestMaybeSent)


def test_deadline(server: str) -> None:
    """Requests end by the deadline."""
    with pytest.raises(DeadlineExceeded):
        local(deadline=time.monotonic() - 1).get(f"{server}/ok")
    started = time.monotonic()
    with pytest.raises(RequestMaybeSent) as info:
        local(deadline=time.monotonic() + CONNECT_ROOM).get(f"{server}/slow")
    assert info.value.reason == "read_timeout"
    assert time.monotonic() - started < 3  # long before the server ends
    client = local(timeout=5)
    assert client.remaining() == 5
    client.deadline = time.monotonic() + 1
    assert client.remaining() <= 1


def test_connection_refused() -> None:
    """Refused connections are not sent."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(RequestNotSent) as info:
        local().get(f"http://127.0.0.1:{port}/")
    assert info.value.reason == "connect_error"


@pytest.mark.parametrize(
    ("error", "kind", "reason"),
    [
        (
            requests.ConnectionError(
                urllib3.exceptions.NameResolutionError("h", None, socket.gaierror())  # type: ignore[arg-type]
            ),
            HostNotResolved,
            "dns_error",
        ),
        (requests.exceptions.SSLError("bad"), RequestNotSent, "tls_error"),
        (requests.ConnectionError("reset"), RequestNotSent, "connect_error"),
        # e.g., a timeout during the TLS handshake
        (requests.exceptions.ReadTimeout(), RequestNotSent, "connect_error"),
        (
            requests.ConnectionError(
                urllib3.exceptions.MaxRetryError(
                    None,  # type: ignore[arg-type]
                    "/",
                    reason=urllib3.exceptions.SSLError(ssl.SSLCertVerificationError()),
                )
            ),
            RequestNotSent,
            "tls_error",
        ),
        (requests.exceptions.ConnectTimeout(), RequestNotSent, "connect_error"),
    ],
)
def test_classify_not_sent(
    error: Exception, kind: type[HttpError], reason: str
) -> None:
    """Errors before sending are classified by their cause."""
    result = http._classify(error, "https://example.org", sent=False)  # type: ignore[arg-type]
    assert type(result) is kind
    assert result.reason == reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (requests.exceptions.ReadTimeout(), "read_timeout"),
        (
            requests.ConnectionError(
                urllib3.exceptions.ReadTimeoutError(None, "/", "timed out")  # type: ignore[arg-type]
            ),
            "read_timeout",
        ),
        (requests.ConnectionError("reset"), "connection_lost"),
        # may look like errors before sending, but aren't
        (requests.exceptions.SSLError("bad"), "connection_lost"),
        (requests.exceptions.ConnectTimeout(), "connection_lost"),
    ],
)
def test_classify_sent(error: Exception, reason: str) -> None:
    """Errors after sending may always have reached the server."""
    result = http._classify(error, "https://example.org", sent=True)  # type: ignore[arg-type]
    assert type(result) is RequestMaybeSent
    assert result.reason == reason


def test_tls_error_after_sending(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A TLS error while waiting for the response isn't "not sent"."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ssl.SSLError("bad record mac")

    monkeypatch.setattr(urllib3.connection.HTTPConnection, "getresponse", fail)
    with pytest.raises(RequestMaybeSent):
        local().post(f"{server}/", json={})


def test_value_error_after_sending(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other errors after sending aren't taken for invalid URLs."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(urllib3.connection.HTTPConnection, "getresponse", fail)
    with pytest.raises(RequestMaybeSent) as info:
        local().post(f"{server}/", json={})
    assert info.value.reason == "connection_lost"


def test_response_hooks_refused(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Handlers with response hooks, which read bodies without limit, are refused.

    Nothing is sent.
    """

    def send(*args: Any, **kwargs: Any) -> None:
        pytest.fail("sent")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(InvalidRequest) as info:
        local().get(f"{server}/", auth=requests.auth.HTTPDigestAuth("a", "b"))
    assert isinstance(info.value, RequestNotSent)


def test_basic_auth(server: str) -> None:
    """Handlers without response hooks work."""
    assert local().get(f"{server}/", auth=("a", "b")).status == 200


def test_connection_lost_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection lost before sending (e.g., during the handshake) isn't sent."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ConnectionResetError("reset")

    monkeypatch.setattr(urllib3.connection.HTTPSConnection, "connect", fail)
    with pytest.raises(RequestNotSent) as info:
        local().post("https://127.0.0.1:1/", json={})
    assert info.value.reason == "connect_error"


def test_connection_lost_after_sending(server: str) -> None:
    """A server that closes without answering may have got the request."""
    with pytest.raises(RequestMaybeSent) as info:
        local().get(f"{server}/no-answer")
    assert info.value.reason == "connection_lost"


@pytest.mark.parametrize("error", [ConnectionResetError("reset"), ValueError("bad")])
def test_deadline_before_sending(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A deadline passing before anything was sent is not "maybe sent"."""

    def fail(*args: Any, **kwargs: Any) -> None:
        time.sleep(0.2)
        raise error

    monkeypatch.setattr(urllib3.connection.HTTPSConnection, "connect", fail)
    with pytest.raises(DeadlineExceeded):
        local(timeout=0.05).post("https://127.0.0.1:1/", json={})


def test_classify_cycles() -> None:
    """Cyclic exception chains end."""
    error = requests.ConnectionError("x")
    error.__context__ = error
    assert http._classify(error, "u", sent=True).reason == "connection_lost"


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ChunkedEncodingError("lost"),
        requests.exceptions.SSLError("bad record mac"),
    ],
)
def test_read_errors(error: Exception) -> None:
    """Errors while reading mean that the request was sent."""

    class Response:
        def iter_content(self, chunk_size: int) -> Iterator[bytes]:
            raise error

    with pytest.raises(RequestMaybeSent):
        GuardedClient()._read(
            Response(),  # type: ignore[arg-type]
            "u",
            http._Guard(allow_private_addresses=False),
        )


def test_fetch_json(server: str) -> None:
    """JSON documents are fetched with status 200 only."""
    options: dict[str, Any] = {"allow_private_addresses": True, "allow_http": True}
    assert fetch_json(f"{server}/ok", 5, **options) == [1, 2]
    with pytest.raises(HttpError) as info:
        fetch_json(f"{server}/missing", 5, **options)
    assert info.value.reason == "http_404"
    with pytest.raises(HttpError) as info:
        fetch_json(f"{server}/redirect", 5, **options)
    assert info.value.reason == "http_302"
    with pytest.raises(HttpError) as info:
        fetch_json(f"{server}/text", 5, **options)
    assert info.value.reason == "invalid_json"


def test_json_too_deep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deeply nested JSON is invalid."""
    response = http.HttpResponse(status=200, content=b"[" * 100000)
    with pytest.raises(ValueError, match=r"deeply|Expecting"):
        response.json()

    def deep(content: bytes) -> None:
        raise RecursionError("maximum recursion depth exceeded")

    # whether the parser recurses depends on the Python version
    monkeypatch.setattr(http.json, "loads", deep)
    with pytest.raises(ValueError, match="deeply"):
        response.json()


def test_public_peer_connects(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Connections to public addresses pass the check."""
    monkeypatch.setattr(http, "is_public_address", lambda address: True)
    assert GuardedClient(allow_http=True).get(f"{server}/ok").status == 200


@pytest.fixture
def trickle() -> Iterator[str]:
    """Run a server that sends one byte at a time and never ends.

    Yields:
        Base URL of the server; the path `/headers` trickles the headers,
        any other path the body.
    """
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve(conn: socket.socket) -> None:
        with conn:
            request = conn.recv(65536)
            data = b"HTTP/1.1 200 OK\r\n"
            if b"/headers" not in request:
                conn.sendall(data + b"Content-Length: 1000000\r\n\r\n")
                data = b""
            try:
                while not stop.is_set():
                    conn.sendall(data[:1] or b"x")
                    data = data[1:]
                    time.sleep(0.02)
            except OSError:
                pass

    def accept() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    stop.set()
    listener.close()


@pytest.mark.parametrize("path", ["/headers", "/body"])
def test_deadline_bounds_reads(trickle: str, path: str) -> None:
    """Servers that send slowly cannot keep requests open."""
    started = time.monotonic()
    with pytest.raises(RequestMaybeSent) as info:
        local(deadline=time.monotonic() + CONNECT_ROOM).get(f"{trickle}{path}")
    assert info.value.reason == "read_timeout"
    assert time.monotonic() - started < 3


def test_resolution_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both callers time out before the shared system lookup finishes."""
    release = threading.Event()
    workers = []

    def blocked(*args: Any, **kwargs: Any) -> list[Any]:
        workers.append(threading.current_thread())
        release.wait(3)
        return [(None, None, None, "", ("8.8.8.8", 443))]

    fake_lookup(monkeypatch, blocked)
    started = time.monotonic()
    try:
        with pytest.raises(DeadlineExceeded):
            check_public_host("https://slow.example.org/", timeout=0.1)
        with pytest.raises(DeadlineExceeded):
            GuardedClient(deadline=time.monotonic() + 0.1).get(
                "https://slow.example.org/"
            )
        assert time.monotonic() - started < 1.5
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    assert len(workers) == 1


def test_fake_lookup_other_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lookups of other threads neither reach nor disturb a replaced lookup."""
    hosts = []

    def lookup(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        hosts.append(host)
        return [(None, None, None, "", ("8.8.8.8", 443))]

    fake_lookup(monkeypatch, lookup)
    assert socket.getaddrinfo("127.0.0.1", 80)[0][4][0] == "127.0.0.1"
    check_public_host("https://own.example.org/")
    assert hosts == ["own.example.org"]


def test_fake_lookup_specific_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A per-thread replacement ignores lookups of other threads."""
    hosts: list[str] = []
    other_results: list[str] = []
    other_errors: list[BaseException] = []

    def lookup(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        hosts.append(host)
        return [(None, None, None, "", ("8.8.8.8", 443))]

    def resolve_in_other_thread() -> None:
        try:
            other_results.append(str(socket.getaddrinfo("127.0.0.1", 80)[0][4][0]))
        except BaseException as exc:  # pragma: no cover - test diagnostic
            other_errors.append(exc)

    fake_lookup(monkeypatch, lookup, thread=threading.current_thread())
    other = threading.Thread(target=resolve_in_other_thread)
    other.start()
    other.join(timeout=2.0)
    assert not other.is_alive()
    assert not other_errors
    assert other_results == ["127.0.0.1"]
    assert not hosts
    assert socket.getaddrinfo("own.example.org", 443)[0][4][0] == "8.8.8.8"
    assert hosts == ["own.example.org"]


def test_resolution_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hosts that cannot be resolved are reported as such."""

    def resolve(*args: Any, **kwargs: Any) -> list[Any]:
        raise socket.gaierror("unknown")

    fake_lookup(monkeypatch, resolve)
    with pytest.raises(HostNotResolved) as info:
        GuardedClient(timeout=2).get("https://unknown.example.org/")
    assert info.value.reason == "dns_error"


def test_no_time_to_connect(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Connections are not opened once the deadline passed."""
    resolve = http._resolve

    def late(*args: Any) -> list[str]:
        time.sleep(0.2)
        return resolve(*args)

    monkeypatch.setattr(http, "_resolve", late)
    with pytest.raises(DeadlineExceeded, match="connect"):
        local(deadline=time.monotonic() + 0.1).get(f"{server}/ok")


def test_connect_timeout(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Connections that time out are not sent."""

    def timeout(*args: Any, **kwargs: Any) -> socket.socket:
        raise TimeoutError("timed out")

    monkeypatch.setattr(http.urllib3_connection, "create_connection", timeout)
    with pytest.raises(RequestNotSent) as info:
        local(timeout=2).get(f"{server}/ok")
    assert info.value.reason == "connect_error"


def test_address_fallback(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Checked addresses are tried in order until one connects."""
    port = int(server.rsplit(":", 1)[1])
    # nothing listens on 127.0.0.2 (the server binds 127.0.0.1 only)
    monkeypatch.setattr(http, "_resolve", lambda *args: ["127.0.0.2", "127.0.0.1"])
    response = local(timeout=2).get(f"http://dual.example.org:{port}/ok")
    assert response.json() == [1, 2]


def test_address_fallback_bounded(
    server: str, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    """All addresses share the connect budget; the last error counts."""
    timeouts: list[float] = []

    def slow(address: Any, timeout: float, **kwargs: Any) -> socket.socket:
        timeouts.append(timeout)
        clock.advance(min(timeout, 1.0))  # fails after up to 1 s
        if address[0] == "10.0.0.2":
            raise ConnectionRefusedError("refused")
        raise TimeoutError("timed out")

    def causes(error: BaseException | None) -> list[type[BaseException]]:
        found: list[type[BaseException]] = []
        while error is not None and type(error) not in found:
            found.append(type(error))
            error = error.__cause__ or error.__context__
        return found

    monkeypatch.setattr(http, "_resolve", lambda *args: ["10.0.0.1", "10.0.0.2"])
    monkeypatch.setattr(http.urllib3_connection, "create_connection", slow)
    with pytest.raises(RequestNotSent) as info:
        local(timeout=2).get(f"{server}/ok")
    assert info.value.reason == "connect_error"
    assert timeouts == [2.0, 1.0]  # the second address gets what is left
    assert ConnectionRefusedError in causes(info.value)  # the last error
    assert TimeoutError not in causes(info.value)
    timeouts.clear()
    with pytest.raises(RequestNotSent) as info:
        local(timeout=0.5).get(f"{server}/ok")
    assert timeouts == [0.5]  # no time left for the second address
    assert TimeoutError in causes(info.value)


def test_rebinding(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Peers are checked again after connecting."""
    port = int(server.rsplit(":", 1)[1])
    connect = http.urllib3_connection.create_connection
    monkeypatch.setattr(http, "_resolve", lambda *args: ["8.8.8.8"])
    monkeypatch.setattr(
        http.urllib3_connection,
        "create_connection",
        lambda address, *args, **kwargs: connect(("127.0.0.1", port), *args, **kwargs),
    )
    with pytest.raises(AddressNotAllowed, match=r"127\.0\.0\.1"):
        GuardedClient(allow_http=True, timeout=2).get(
            f"http://public.example.org:{port}/"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://[::1/",
        "https://" + "a" * 64 + ".example.org/",
        "https://" + "a." * 127 + "org/",
        "https://example.org:99999/",
    ],
)
def test_malformed_urls(url: str) -> None:
    """Malformed URLs are invalid, also for host checks."""
    with pytest.raises(InvalidRequestURL):
        GuardedClient(timeout=1).get(url)
    with pytest.raises(InvalidRequestURL):
        check_public_host(url)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"json": {"x": float("nan")}}, "invalid_request"),
        ({"json": {1, 2}}, "invalid_request"),
        ({"json": [object()]}, "invalid_request"),
        ({"headers": {"X": "a\r\nB: c"}}, "invalid_header"),
        ({"headers": {"X": " leading"}}, "invalid_header"),
        ({"headers": {"X": "euro \u20ac"}}, "invalid_header"),
        ({"headers": {"X-\u00e9": "a"}}, "invalid_header"),
        ({"auth": ("\u20ac", "password")}, "invalid_header"),
    ],
)
def test_invalid_requests(kwargs: dict[str, Any], reason: str) -> None:
    """Bodies that are no JSON and invalid headers are not sent."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(InvalidRequest) as info:
        local(timeout=2).post(f"http://127.0.0.1:{port}/", **kwargs)
    assert isinstance(info.value, RequestNotSent)
    assert info.value.reason == reason


@pytest.mark.parametrize("method", ["GET\r\nX-Injected: 1", "", "G ET", 1])
def test_invalid_methods(method: Any) -> None:
    """Methods must be tokens."""
    with pytest.raises(InvalidRequestURL, match="method"):
        GuardedClient(timeout=1).request(method, "https://example.org/")


class KeepAliveHandler(Handler):
    """Handler with persistent connections and slow paths.

    `/sleep/<seconds>` sends half of the body, waits, then sends the rest;
    `/drip` sends one byte every 50 ms and never ends.
    """

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Answer by path."""
        if self.path.startswith("/sleep/"):
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"x" * 5)
            self.wfile.flush()
            time.sleep(float(self.path.rsplit("/", 1)[1]))
            self.wfile.write(b"y" * 5)
            return
        if self.path == "/drip":
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass
            return
        super().do_GET()


@pytest.fixture(scope="module")
def keep_alive() -> Iterator[str]:
    """Run a local HTTP/1.1 server with persistent connections.

    Yields:
        Base URL of the server.
    """
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_concurrent_deadlines(keep_alive: str) -> None:
    """Concurrent requests of one client keep their own deadlines."""
    client = local(timeout=1.5)
    results: dict[str, Any] = {}

    def get(name: str, seconds: float, delay: float) -> None:
        time.sleep(delay)
        try:
            results[name] = client.get(f"{keep_alive}/sleep/{seconds}").content
        except HttpError as exc:
            results[name] = exc

    threads = [
        threading.Thread(target=get, args=("a", 1.0, 0)),
        # starts while a runs, ends 1.6 s after a starts (after a's
        # deadline), 0.6 s before its own: room for slow runners
        threading.Thread(target=get, args=("b", 0.9, 0.7)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == {"a": b"xxxxxyyyyy", "b": b"xxxxxyyyyy"}
    client.close()


def test_reused_connections_bounded(keep_alive: str) -> None:
    """Deadlines also stop requests on reused connections."""
    client = local(timeout=0.5)
    assert client.get(f"{keep_alive}/ok").status == 200
    started = time.monotonic()
    with pytest.raises(RequestMaybeSent) as info:
        client.get(f"{keep_alive}/drip")
    assert info.value.reason == "read_timeout"
    assert time.monotonic() - started < 2
    client.close()


def test_no_cookies(server: str) -> None:
    """Clients keep no cookies between requests."""
    client = GuardedClient(allow_private_addresses=True, allow_http=True)
    assert client.get(f"{server}/cookie").status == 200
    assert client.get(f"{server}/echo-cookie").content == b""
    client.close()


def test_session_once() -> None:
    """Concurrent first requests share one session."""
    client = GuardedClient()
    barrier = threading.Barrier(8)
    sessions: list[Any] = []

    def first() -> None:
        barrier.wait()
        sessions.append(client.session)

    threads = [threading.Thread(target=first) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({id(session) for session in sessions}) == 1
    client.close()


def test_redacted_messages() -> None:
    """Messages of errors give URLs without secrets and control characters."""
    client = GuardedClient(timeout=0)
    with pytest.raises(DeadlineExceeded) as info:
        client.get("https://user:pw@example.org/a\x1bb?token=s#frag")
    assert str(info.value) == "No time left for https://example.org/a\\x1bb"
    assert http._redact("https://[::1]:8443/p?q") == "https://[::1]:8443/p"
    assert http._redact("https://example.org:99999/") == "(invalid URL)"
    assert http._redact("example.org") == "example.org"


def test_guard_owns_connections() -> None:
    """Timers stop only the connections that their request still owns."""
    lock = threading.Lock()
    old = http._Guard(allow_private_addresses=True, lock=lock)
    new = http._Guard(allow_private_addresses=True, lock=lock)
    first, second = socket.socketpair()
    with first, second:
        conn = SimpleNamespace(sock=first, close=lambda: None)
        old.track(conn, first)
        new.track(conn)  # reused by another request
        old._stop()  # the old request's timer fires late
        first.setblocking(False)
        with pytest.raises(BlockingIOError):
            first.recv(1)  # still open
        new._stop()
        assert first.recv(1) == b""


def test_guard_stops_wrapped_sockets() -> None:
    """Timers stop the current socket of a connection (e.g., TLS)."""
    guard = http._Guard(allow_private_addresses=True)
    raw, peer = socket.socketpair()
    wrapped, other = socket.socketpair()
    with raw, peer, wrapped, other:
        conn = SimpleNamespace(sock=None, close=lambda: None)
        guard.track(conn, raw)
        conn.sock = wrapped  # e.g., urllib3 wraps the socket for TLS
        guard._stop()
        assert wrapped.recv(1) == b""
        assert raw.recv(1) == b""


def test_reuse_after_stop() -> None:
    """Connections stopped by an old timer are closed before reuse."""
    lock = threading.Lock()
    old = http._Guard(allow_private_addresses=True, lock=lock)
    new = http._Guard(allow_private_addresses=True, lock=lock)
    closed: list[bool] = []
    first, second = socket.socketpair()
    with first, second:
        conn = SimpleNamespace(sock=first, close=lambda: closed.append(True))
        old.track(conn, first)
        old._stop()
        new.track(conn)  # e.g., taken from the pool after the old timer
        assert closed == [True]


def test_guard() -> None:
    """Sockets of expired requests are shut down, also when added late."""
    guard = http._Guard(allow_private_addresses=True)
    guard.start(0.01)
    time.sleep(0.1)
    assert guard.expired
    first, second = socket.socketpair()
    with first, second:
        guard.track(SimpleNamespace(sock=None), first)
        assert first.recv(1) == b""
    guard.track(SimpleNamespace(sock=first))  # closed: fails silently
    guard.finish()
    guard.finish()
    assert guard.left() < 0
    finished = http._Guard(allow_private_addresses=True)
    finished.finish()  # never started
    finished._stop()  # e.g., a timer that fires late: stops nothing
    assert not finished.expired


def test_guards_per_thread() -> None:
    """Connections find the guard of their thread's request only."""
    guards = http._Guards(allow_private_addresses=False)
    with pytest.raises(RuntimeError, match="No guarded request"):
        guards.current()
    with guards.request(5) as guard:
        assert guards.current() is guard
        seen: list[Any] = []

        def other() -> None:
            try:
                guards.current()
            except RuntimeError as exc:
                seen.append(exc)

        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
        assert len(seen) == 1
    with pytest.raises(RuntimeError):
        guards.current()


def test_expired_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Errors of requests stopped at the deadline are read timeouts."""
    client = GuardedClient(timeout=2)

    def fail(error: Exception) -> Any:
        def request(*args: Any, **kwargs: Any) -> None:
            guard = client._guards.current()
            guard.sent = True
            guard.expired = True
            raise error

        return request

    for error in (ValueError("closed"), requests.ConnectionError("reset")):
        monkeypatch.setattr(client.session, "request", fail(error))
        with pytest.raises(RequestMaybeSent) as info:
            client.get("https://example.org/")
        assert info.value.reason == "read_timeout"

    class Expired:
        """Response whose reading the deadline stops."""

        def __init__(
            self, guard: Any, chunks: list[bytes], error: bool = False
        ) -> None:
            """Create the response.

            Args:
                guard: Guard of the request.
                chunks: Chunks of the body; the deadline passes before the
                    first.
                error: Whether reading fails at the end.
            """
            self.guard = guard
            self.chunks = chunks
            self.error = error

        def iter_content(self, chunk_size: int) -> Iterator[bytes]:
            """Read the body.

            Args:
                chunk_size: Ignored.

            Yields:
                Chunks.

            Raises:
                ChunkedEncodingError: If reading fails.
            """
            self.guard.expired = True
            yield from self.chunks
            if self.error:
                raise requests.exceptions.ChunkedEncodingError("lost")

    for chunks, fails in (([], False), ([], True), ([b"x", b"y"], False)):
        guard = http._Guard(allow_private_addresses=False)
        response = Expired(guard, chunks, error=fails)
        with pytest.raises(RequestMaybeSent, match="deadline"):
            client._read(response, "u", guard)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def fresh_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep jobs and cached failures local to each test."""
    monkeypatch.setattr(http, "_RESOLVER", http._ResolverPool())


def test_resolver_bounds_threads_and_reuses_slots(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Resolver thread count is bounded per process and slots are reused."""
    http.configure_resolver(threads=2)
    entered = threading.Barrier(3, timeout=2.0)
    release = threading.Event()
    calls: list[str] = []
    calls_lock = threading.Lock()

    def slow_lookup(host: str, port: int, **kwargs: Any) -> list[Any]:
        with calls_lock:
            calls.append(host)
        if host in ("one.example.org", "two.example.org"):
            entered.wait()
            release.wait(timeout=2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    fake_lookup(monkeypatch, slow_lookup)

    errors: list[BaseException] = []

    def resolve_host(host: str) -> None:
        try:
            check_public_host(f"https://{host}/", timeout=2.0)
        except BaseException as exc:  # pragma: no cover - test diagnostic
            errors.append(exc)

    t1 = threading.Thread(target=resolve_host, args=("one.example.org",))
    t2 = threading.Thread(target=resolve_host, args=("two.example.org",))
    t1.start()
    t2.start()
    try:
        entered.wait()
        started = time.monotonic()
        with pytest.raises(DeadlineExceeded, match="busy") as exc_info:
            GuardedClient(timeout=2.0).get("https://three.example.org/")
        assert isinstance(exc_info.value, RequestNotSent)
        # A reason of its own, apart from deadlines that passed
        assert isinstance(exc_info.value, ResolverBusy)
        assert exc_info.value.reason == "resolver_busy"
        assert time.monotonic() - started < 0.5
        with pytest.raises(ResolverBusy, match="busy"):
            fetch_json("https://four.example.org/", timeout=2.0)
        # One warning naming the setting, however many requests fail at once
        warnings = [
            record
            for record in caplog.records
            if record.levelname == "WARNING" and "resolve_threads" in record.message
        ]
        assert len(warnings) == 1
        assert "2" in warnings[0].message
        # Another one once the interval has passed
        http._RESOLVER._busy_warned_at -= http._BUSY_WARNING_INTERVAL
        with pytest.raises(ResolverBusy):
            fetch_json("https://five.example.org/", timeout=2.0)
        assert (
            sum("resolve_threads" in record.message for record in caplog.records) == 2
        )
        with calls_lock:
            assert sorted(calls) == ["one.example.org", "two.example.org"]
        active = [t for t in threading.enumerate() if t.name == "foca-http-resolve"]
        assert len(active) <= 2
    finally:
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

    assert not errors
    check_public_host("https://three.example.org/", timeout=2.0)
    with calls_lock:
        assert "three.example.org" in calls


def test_resolver_coalesces_concurrent_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent lookups of the same host share one resolver thread."""
    entered = threading.Event()
    release = threading.Event()
    two_waiting = threading.Event()
    wait_count = 0
    wait_lock = threading.Lock()
    calls = 0
    calls_lock = threading.Lock()
    real_job = http._ResolveJob

    class CountingEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal wait_count
            with wait_lock:
                wait_count += 1
                if wait_count >= 2:
                    two_waiting.set()
            return super().wait(timeout)

    monkeypatch.setattr(http, "_ResolveJob", lambda: real_job(done=CountingEvent()))

    def single_lookup(host: str, port: int, **kwargs: Any) -> list[Any]:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=2.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    fake_lookup(monkeypatch, single_lookup)

    errors: list[BaseException] = []

    def check(url: str) -> None:
        try:
            check_public_host(url, timeout=2.0)
        except BaseException as exc:  # pragma: no cover - test diagnostic
            errors.append(exc)

    http.configure_resolver(threads=1)
    t1 = threading.Thread(target=check, args=("https://Coalesce.example.org/",))
    t2 = threading.Thread(target=check, args=("https://coalesce.example.org:8443/",))
    t1.start()
    try:
        assert entered.wait(timeout=2.0)
        t2.start()
        assert two_waiting.wait(timeout=2.0)
        with pytest.raises(DeadlineExceeded):
            check_public_host("https://COALESCE.EXAMPLE.ORG/", timeout=0.05)
    finally:
        release.set()
        t1.join(timeout=2.0)
        if t2.ident is not None:
            t2.join(timeout=2.0)

    assert not errors
    assert calls == 1


def test_resolver_failure_cache(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed lookups can be cached briefly without caching successes."""
    calls = 0
    should_fail = True

    def flaky_lookup(host: str, port: int, **kwargs: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        if should_fail:
            raise socket.gaierror("unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    fake_lookup(monkeypatch, flaky_lookup)

    # Default TTL (0) does not cache failures
    for _ in range(2):
        with pytest.raises(HostNotResolved):
            check_public_host("https://uncached-fail.example.org/", timeout=1.0)
    assert calls == 2

    http.configure_resolver(failure_ttl=10)
    # Positive TTL caches failure until expiry, never caching successes
    calls = 0
    with pytest.raises(HostNotResolved):
        check_public_host("https://cached-fail.example.org/", timeout=1.0)
    with pytest.raises(HostNotResolved):
        check_public_host("https://cached-fail.example.org/", timeout=1.0)
    assert calls == 1

    calls = 0
    with pytest.raises(HostNotResolved):
        check_public_host("https://expiring-fail.example.org/", timeout=1.0)
    clock.advance(11)
    should_fail = False
    check_public_host("https://expiring-fail.example.org/", timeout=1.0)
    check_public_host("https://expiring-fail.example.org/", timeout=1.0)
    assert calls == 3

    # Failure cache evicts oldest entries once capped
    should_fail = True
    monkeypatch.setattr(http._RESOLVER, "_failures", {})
    monkeypatch.setattr(http, "_MAX_FAILURE_CACHE", 2)
    calls = 0
    for suffix in ("a", "b", "c"):
        with pytest.raises(HostNotResolved):
            check_public_host(
                f"https://evict-{suffix}.example.org/",
                timeout=1.0,
            )
    with pytest.raises(HostNotResolved):
        check_public_host("https://evict-a.example.org/", timeout=1.0)
    assert calls == 4


def test_resolver_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start failures free slots and give each caller its own guard error."""
    http.configure_resolver(threads=1)
    with pytest.raises(DeadlineExceeded, match="not resolved in time"):
        check_public_host("https://expired.example.org/", timeout=0)

    waiter_entered = threading.Event()
    waiter_errors: list[BaseException] = []
    real_job = http._ResolveJob

    class WaitNotifier(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waiter_entered.set()
            return super().wait(timeout)

    def make_job() -> http._ResolveJob:
        return real_job(done=WaitNotifier())

    monkeypatch.setattr(http, "_ResolveJob", make_job)

    def wait_same_host() -> None:
        try:
            check_public_host("https://start-fail.example.org/", timeout=2.0)
        except BaseException as exc:
            waiter_errors.append(exc)

    waiter = threading.Thread(target=wait_same_host)
    real_start = threading.Thread.start

    def intercepted_start(self: threading.Thread) -> None:
        if self is waiter:
            real_start(self)
            return
        waiter.start()
        assert waiter_entered.wait(timeout=2.0)
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", intercepted_start)
    with pytest.raises(DeadlineExceeded, match="cannot start resolver") as owner:
        check_public_host("https://start-fail.example.org/", timeout=2.0)
    waiter.join(timeout=2.0)
    assert len(waiter_errors) == 1
    assert isinstance(waiter_errors[0], DeadlineExceeded)
    assert waiter_errors[0] is not owner.value

    monkeypatch.setattr(threading.Thread, "start", real_start)
    fake_lookup(
        monkeypatch,
        lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    check_public_host("https://start-fail.example.org/", timeout=1.0)


@pytest.mark.parametrize("threads", [0, -1, True, 1.5])
def test_resolver_thread_limit(threads: Any) -> None:
    """Both configuration paths require a positive integer."""
    with pytest.raises(ValueError, match="resolve_threads"):
        http.configure_resolver(threads=threads)
    with pytest.raises(ValueError, match="resolve_threads"):
        HttpConfig(resolve_threads=threads)


def test_resolver_thread_limit_strict_in_python() -> None:
    """The Python API takes integers only; the setting, integral numbers."""
    with pytest.raises(ValueError, match="resolve_threads"):
        http.configure_resolver(threads=2.0)  # type: ignore[arg-type]
    assert HttpConfig(resolve_threads=2.0).resolve_threads == 2  # type: ignore[arg-type]


@pytest.mark.parametrize("ttl", [-1, True, float("inf"), float("-inf"), float("nan")])
def test_resolver_ttl(ttl: Any) -> None:
    """Failure cache lifetimes must be finite and non-negative."""
    with pytest.raises(ValueError, match="resolve_failure_ttl"):
        http.configure_resolver(failure_ttl=ttl)
    with pytest.raises(ValueError, match="resolve_failure_ttl"):
        HttpConfig(resolve_failure_ttl=ttl)


@pytest.mark.parametrize(
    "settings,expected",
    [
        # as rendered from `${VAR}` placeholders, like other numeric settings
        ({"resolve_threads": "8", "resolve_failure_ttl": "2.5"}, (8, 2.5)),
        ({"resolve_threads": 8.0, "resolve_failure_ttl": "0"}, (8, 0.0)),
        ({"resolve_threads": 8, "resolve_failure_ttl": 3}, (8, 3.0)),
    ],
)
def test_resolver_settings_from_text(
    settings: dict[str, Any], expected: tuple[int, float]
) -> None:
    """Resolver settings take numbers in text, as other numeric settings."""
    config = HttpConfig(**settings)
    assert (config.resolve_threads, config.resolve_failure_ttl) == expected
    assert type(config.resolve_threads) is int


@pytest.mark.parametrize(
    "settings",
    [
        {"resolve_threads": False},
        {"resolve_threads": "true"},
        {"resolve_threads": "1.5"},
        {"resolve_threads": "0"},
        {"resolve_failure_ttl": False},
        {"resolve_failure_ttl": "inf"},
        {"resolve_failure_ttl": "nan"},
        {"resolve_failure_ttl": "-1"},
    ],
)
def test_resolver_settings_invalid_text(settings: dict[str, Any]) -> None:
    """Booleans and invalid numbers in text are refused."""
    with pytest.raises(ValueError, match=next(iter(settings))):
        HttpConfig(**settings)


def test_resolver_unexpected_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception or a malformed answer cannot pass address validation."""

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("unexpected")

    fake_lookup(monkeypatch, broken)
    with pytest.raises(HostNotResolved, match="RuntimeError"):
        check_public_host("https://broken.example.org")
    fake_lookup(monkeypatch, lambda *a, **kw: [()])
    with pytest.raises(HostNotResolved, match="IndexError"):
        check_public_host("https://malformed.example.org")


def test_resolver_absolute_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Case folds, but the trailing dot distinguishes absolute DNS names."""
    calls = []

    def failed(host: str, *args: Any, **kwargs: Any) -> None:
        calls.append(host)
        raise socket.gaierror()

    fake_lookup(monkeypatch, failed)
    http.configure_resolver(failure_ttl=60)
    for name in ("service", "SERVICE", "service."):
        with pytest.raises(HostNotResolved):
            check_public_host(f"https://{name}")
    assert calls == ["service", "service."]
    http.configure_resolver()
    with pytest.raises(HostNotResolved):
        check_public_host("https://service")
    assert len(calls) == 3


def test_resolver_timeout_waves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Timed-out callers leave occupied slots across all HTTP entry points."""
    release = threading.Event()
    workers = []

    def blocked(*args: Any, **kwargs: Any) -> None:
        workers.append(threading.current_thread())
        release.wait(5)
        raise socket.gaierror()

    fake_lookup(monkeypatch, blocked)
    http.configure_resolver(threads=2)
    try:
        for name in ("one", "two"):
            with pytest.raises(DeadlineExceeded, match="in time"):
                check_public_host(f"https://{name}.example.org", timeout=0.05)
        with pytest.raises(RuntimeError, match="active resolver"):
            http.configure_resolver(threads=64)
        for wave in range(5):
            with pytest.raises(DeadlineExceeded, match="busy"):
                GuardedClient(timeout=1).get(f"https://client-{wave}.example.org")
            with pytest.raises(DeadlineExceeded, match="busy"):
                fetch_json(f"https://json-{wave}.example.org", timeout=1)
            with pytest.raises(DeadlineExceeded, match="busy"):
                registry._check_host(
                    "backend",
                    f"https://registry-{wave}.example.org",
                    {},
                    registry._Selection(),
                )
            assert (
                sum(t.name == "foca-http-resolve" for t in threading.enumerate()) == 2
            )
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    assert len(workers) == 2
    assert all(not worker.is_alive() for worker in workers)


def test_resolver_after_fork() -> None:
    """The child keeps the settings but inherits no jobs, cache or held lock."""
    http.configure_resolver(threads=1, failure_ttl=10)
    pool = http._RESOLVER
    pool._jobs["old"] = http._ResolveJob()
    pool._failures["old"] = (time.monotonic() + 10, "old")
    with pool._lock:
        http._after_fork()
        assert not pool._lock.locked()
    assert not pool._jobs and not pool._failures
    assert pool._settings == (1, 10)


def test_resolver_finishing_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count threads even between signaling completion and returning from run."""
    http.configure_resolver(threads=1)
    release = threading.Event()
    workers = []
    run = http._RESOLVER._run

    def delayed_exit(*args: Any) -> None:
        workers.append(threading.current_thread())
        run(*args)
        release.wait(3)

    monkeypatch.setattr(http._RESOLVER, "_run", delayed_exit)
    fake_lookup(
        monkeypatch,
        lambda *a, **kw: [(None, None, None, "", ("8.8.8.8", 443))],
    )
    try:
        check_public_host("https://first.example.org")
        with pytest.raises(DeadlineExceeded, match="busy"):
            check_public_host("https://second.example.org")
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    check_public_host("https://second.example.org")


@pytest.mark.parametrize("stage", ["construct", "start"])
def test_resolver_start_interrupted(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Interrupting thread construction or launch must leave the slot reusable."""
    http.configure_resolver(threads=1)

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as launch:
        if stage == "construct":
            launch.setattr(threading, "Thread", interrupted)
        else:
            launch.setattr(threading.Thread, "start", interrupted)
        with pytest.raises(KeyboardInterrupt):
            check_public_host("https://interrupted.example.org")
    assert not http._RESOLVER._jobs
    fake_lookup(
        monkeypatch,
        lambda *a, **kw: [(None, None, None, "", ("8.8.8.8", 443))],
    )
    check_public_host("https://interrupted.example.org")


def test_resolver_interrupt_after_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """An already running worker retains its slot even if its owner is interrupted."""
    http.configure_resolver(threads=1)
    release = threading.Event()
    workers = []
    start = threading.Thread.start

    def blocked(*args: Any, **kwargs: Any) -> list[Any]:
        release.wait(3)
        return [(None, None, None, "", ("8.8.8.8", 443))]

    def interrupted(worker: threading.Thread) -> None:
        workers.append(worker)
        start(worker)
        raise KeyboardInterrupt

    fake_lookup(monkeypatch, blocked)
    try:
        with monkeypatch.context() as launch:
            launch.setattr(threading.Thread, "start", interrupted)
            with pytest.raises(KeyboardInterrupt):
                check_public_host("https://first.example.org")
        with pytest.raises(DeadlineExceeded, match="busy"):
            check_public_host("https://second.example.org", timeout=1)
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    check_public_host("https://second.example.org")


def test_resolver_cancelled_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delayed target cannot consume a new reservation for the same key."""
    pool = http._RESOLVER
    cancelled = http._ResolveJob(start_failed=True)
    retry = http._ResolveJob()
    pool._jobs["service"] = retry
    fake_lookup(
        monkeypatch,
        lambda *a, **kw: pytest.fail("cancelled lookup ran"),
        thread=threading.current_thread(),
    )
    pool._run("service", "service", 443, cancelled)
    assert pool._jobs["service"] is retry


def test_resolver_interrupt_during_bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registered thread can still be waiting for its ident at interruption."""
    http.configure_resolver(threads=1)
    launching: list[threading.Thread] = []

    def interrupted(worker: threading.Thread) -> None:
        launching.append(worker)
        raise KeyboardInterrupt

    with monkeypatch.context() as launch:
        launch.setattr(threading.Thread, "start", interrupted)
        launch.setattr(threading, "enumerate", lambda: launching)
        with pytest.raises(KeyboardInterrupt):
            check_public_host("https://one.example.org")
        assert launching[0].ident is None
        with pytest.raises(DeadlineExceeded, match="busy"):
            check_public_host("https://two.example.org")

    fake_lookup(
        monkeypatch,
        lambda *a, **kw: [(None, None, None, "", ("8.8.8.8", 443))],
    )
    launching[0].start()
    launching[0].join(2)
    assert not launching[0].is_alive()
    check_public_host("https://two.example.org")
