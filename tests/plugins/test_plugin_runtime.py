"""Tests of the per-process plugin host (`foca.plugins.runtime`)."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from yaml import safe_dump

from foca import Foca
from foca import foca as foca_module
from foca.plugins import (
    BackendResponse,
    NotAccepted,
    OutcomeUnknown,
    runtime,
)
from foca.plugins.model import OutboundRequest
from foca.plugins.pytest_plugin import RegisterPlugins
from foca.plugins.runtime import GatewayApp
from foca.utils import http
from tests.plugins.fakes import FAKES, make_host
from tests.plugins.test_plugin_engine import BACKENDS, PRINCIPAL, inbound


@pytest.fixture
def fake_plugins(fake_plugin_entry_points: RegisterPlugins) -> Iterator[None]:
    """Use the fake plugins as installed entry points; reset the runtime."""
    fake_plugin_entry_points(FAKES)
    yield
    runtime.reset()


def write_config(tmp_path: Path, data: dict[str, Any]) -> Path:
    """Write a configuration file.

    Args:
        tmp_path: Directory.
        data: Configuration.

    Returns:
        Path of the file.
    """
    path = tmp_path / "config.yaml"
    path.write_text(safe_dump(data))
    return path


def test_app_info(tmp_path: Path, fake_plugins: None) -> None:
    """Hosts get the name and version of the app, for provenance."""
    config = write_config(
        tmp_path,
        {"plugins": {"available": {"test.tag": {}}, "pipeline": ["test.tag"]}},
    )
    for gateway, expected in (
        (GatewayApp(api="tes", name="x", version="1"), {"name": "x", "version": "1"}),
        (GatewayApp(api="tes"), {}),
    ):
        Foca(config_file=config, gateway=gateway).create_app()
        host = runtime.create_host()
        assert host.app_info == expected
        host.close()
        runtime.reset()


@pytest.mark.parametrize(
    ("extra", "plugins", "warned"),
    [
        ({}, {}, True),
        ({"server": {"public_url": "https://gateway.example.org/"}}, {}, False),
        ({}, {"gateway_id": "gateway.example.org"}, False),
    ],
)
def test_loop_detection_warning(
    tmp_path: Path,
    fake_plugins: None,
    extra: dict[str, Any],
    plugins: dict[str, Any],
    warned: bool,
) -> None:
    """Gateways without a name for `Via` headers are warned about."""
    config = write_config(
        tmp_path,
        {
            "plugins": {
                "available": {"test.tag": {}},
                "pipeline": ["test.tag"],
                **plugins,
            },
            **extra,
        },
    )
    foca = Foca(config_file=config, gateway=GatewayApp(api="tes"))
    with mock.patch.object(foca_module.logger, "warning") as warning:
        foca.create_app()
    messages = [str(call.args[0]) for call in warning.call_args_list]
    assert any("Routing loops are not detected" in msg for msg in messages) is warned


def test_gateway_app(tmp_path: Path, fake_plugins: None) -> None:
    """Gateway apps check their plugins on startup and get a host per process."""
    config = write_config(
        tmp_path,
        {"plugins": {"available": {"test.tag": {}}, "pipeline": ["test.tag"]}},
    )
    foca = Foca(config_file=config, gateway=GatewayApp(api="tes"))
    foca.create_app()
    host = runtime.get_host()
    assert runtime.get_host() is host
    assert list(host.plugins) == ["test.tag", "foca.routing.ordered"]
    runtime._runtime.forget()
    current = runtime.get_host()
    assert current is not host
    host.close()
    # equal settings; the configuration of the first app stays bound
    Foca(config_file=config, gateway=GatewayApp(api="tes"))
    assert runtime._runtime.binding == (GatewayApp(api="tes"), foca.conf)
    assert runtime.get_host() is current
    with pytest.raises(RuntimeError, match="one gateway app"):
        Foca(config_file=config, gateway=GatewayApp(api="wes"))
    runtime._close_at_exit()
    assert runtime._runtime.host is None
    runtime._close_at_exit()


def test_plain_foca_keeps_gateway(tmp_path: Path, fake_plugins: None) -> None:
    """Apps without gateway settings leave those of the process alone.

    E.g., a Celery worker module that creates a plain `Foca(...)` and is
    imported while the gateway app is created.
    """
    gateway_dir = tmp_path / "gateway"
    gateway_dir.mkdir()
    config = write_config(
        gateway_dir,
        {
            "plugins": {"available": {"test.tag": {}}, "pipeline": ["test.tag"]},
            "custom": {
                "backends": [{"type": "ga4gh-tes", "url": "https://tes.example.org"}]
            },
        },
    )
    gateway = Foca(
        config_file=config,
        gateway=GatewayApp(api="tes", backends=lambda conf: conf.custom["backends"]),
    )
    plain = Foca(config_file=write_config(tmp_path, {}))
    assert plain.gateway is None
    gateway.create_app()
    plain.create_app()  # the most recent app, without plugins or backends
    assert list(runtime.get_host().plugins) == ["test.tag", "foca.routing.ordered"]
    backends = runtime.get_backend_list()
    assert [backend.url for backend in backends.expand()] == ["https://tes.example.org"]
    assert list(runtime.plugin_classes()[1]) == ["test.tag", "foca.routing.ordered"]


def test_other_gateway_settings(tmp_path: Path, fake_plugins: None) -> None:
    """A process serves one gateway app, also before its host is created."""
    config = write_config(tmp_path, {})
    gateway = GatewayApp(api="tes", backends=lambda conf: [])
    first = Foca(config_file=config, gateway=gateway)
    second = Foca(config_file=config, gateway=gateway)
    first.create_app()
    with pytest.raises(RuntimeError, match="another FOCA app"):
        second.create_app()
    assert runtime._runtime.binding == (gateway, first.conf)
    for other in (
        GatewayApp(api="wes"),
        GatewayApp(api="tes", backends=lambda conf: []),
    ):
        with pytest.raises(RuntimeError, match="one gateway app"):
            Foca(config_file=config, gateway=other)
    runtime.reset()
    third = Foca(config_file=config, gateway=GatewayApp(api="wes"))
    third.create_app()
    assert runtime._runtime.binding == (GatewayApp(api="wes"), third.conf)


def test_create_app_needs_bound_config(tmp_path: Path, fake_plugins: None) -> None:
    """Only the app whose configuration is bound is served.

    E.g., apps retried after a failed startup, or created in tests without
    `runtime.reset()`, fail instead of using the configuration of another app.
    """
    (tmp_path / "invalid").mkdir()
    invalid = write_config(
        tmp_path / "invalid", {"plugins": {"available": {"test.none": {}}}}
    )
    valid = write_config(tmp_path, {})
    gateway = GatewayApp(api="tes")
    failed = Foca(config_file=invalid, gateway=gateway)
    with pytest.raises(ValueError, match="not installed"):
        failed.create_app()
    with pytest.raises(RuntimeError, match="another FOCA app"):
        Foca(config_file=valid, gateway=gateway).create_app()
    assert runtime._runtime.binding == (gateway, failed.conf)
    runtime.reset()
    Foca(config_file=valid, gateway=gateway).create_app()


def test_forget_keeps_settings(tmp_path: Path, fake_plugins: None) -> None:
    """Forked processes keep the settings, but not the host, of their parent."""
    foca = Foca(config_file=write_config(tmp_path, {}), gateway=GatewayApp(api="tes"))
    runtime.get_host()
    runtime._runtime.forget()
    assert runtime._runtime.host is None
    assert runtime._runtime.binding == (GatewayApp(api="tes"), foca.conf)


def test_no_gateway_after_reset(tmp_path: Path, fake_plugins: None) -> None:
    """Resetting the runtime forgets the settings."""
    gateway = GatewayApp(api="tes", backends=lambda conf: [])
    Foca(config_file=write_config(tmp_path, {}), gateway=gateway).create_app()
    runtime.reset()
    assert runtime._runtime.binding is None
    for function in (
        runtime.create_host,
        runtime.get_host,
        runtime.plugin_classes,
        runtime.get_backend_list,
    ):
        with pytest.raises(RuntimeError, match="No gateway app"):
            function()


def test_gateway_app_invalid_plugins(tmp_path: Path, fake_plugins: None) -> None:
    """Gateway apps with invalid plugins don't start."""
    config = write_config(tmp_path, {"plugins": {"available": {"test.none": {}}}})
    foca = Foca(config_file=config, gateway=GatewayApp(api="tes"))
    with pytest.raises(ValueError, match="not installed"):
        foca.create_app()


def test_plugins_without_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apps that are no gateways warn about a plugins section."""
    config = write_config(tmp_path, {"plugins": {}})
    runtime.reset()
    warnings: list[str] = []
    monkeypatch.setattr(
        foca_module.logger, "warning", lambda message, *args: warnings.append(message)
    )
    Foca(config_file=config).create_app()
    assert any("no gateway" in message for message in warnings)


def test_legacy_keys_before_custom_model(tmp_path: Path) -> None:
    """Legacy keys are refused before the app's custom model validates them."""
    config = write_config(tmp_path, {"custom": {"middlewares": [["x"]]}})
    with pytest.raises(ValueError, match=r"custom\.middlewares"):
        Foca(
            config_file=config,
            custom_config_model="tests.test_files.model_valid.CustomConfig",
            gateway=GatewayApp(api="tes"),
        )
    runtime.reset()
    assert Foca(config_file=config).gateway is None


def test_no_gateway() -> None:
    """Hosts need a gateway app."""
    runtime.reset()
    with pytest.raises(RuntimeError, match="No gateway app"):
        runtime.get_host()


@pytest.mark.filterwarnings("ignore:This process .* fork:DeprecationWarning")
def test_fork_forgets_host(fake_plugins: None, tmp_path: Path) -> None:
    """Forked processes create their own host."""
    config = write_config(tmp_path, {"plugins": {}})
    Foca(config_file=config, gateway=GatewayApp(api="tes")).create_app()
    host = runtime.get_host()
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover (child process)
        os.write(write, b"1" if runtime._runtime.host is None else b"0")
        os._exit(0)
    os.waitpid(pid, 0)
    assert os.read(read, 1) == b"1"
    assert runtime.get_host() is host


def test_sanitize_errors_propagate() -> None:
    """Errors of the app's sanitation stop the request unchanged."""

    class TooLarge(Exception):
        code = 413

    def sanitize(payload: Any) -> Any:
        raise TooLarge("inline content")

    host = make_host([{"plugin": "test.tag"}], sanitize=sanitize)
    run = host.start(inbound(), PRINCIPAL)
    with pytest.raises(TooLarge):
        run.request()
    assert run.executions[0].outcome == "error"


def test_validate_outbound() -> None:
    """Outbound requests that the app rejects are not attempted."""

    def validate_outbound(outbound: OutboundRequest) -> None:
        if outbound.backend.id == "a":
            raise ValueError("cannot serialize")

    host = make_host([], validate_outbound=validate_outbound)
    run = host.start(inbound(), PRINCIPAL)
    attempt = next(run.attempts(BACKENDS))
    assert attempt.backend.id == "b"
    assert run.attempt_records[0].reason == "invalid_outbound"
    attempt.succeeded(BackendResponse(status=200))


def test_outcome_exceptions() -> None:
    """Apps report outcomes with exceptions carrying reason codes."""
    host = make_host([])
    run = host.start(inbound(), PRINCIPAL)
    attempts = run.attempts(BACKENDS)
    next(attempts).report(NotAccepted("http_403", "forbidden"))
    next(attempts).report(OutcomeUnknown("read_timeout"))
    with pytest.raises(StopIteration):
        next(attempts)
    assert [(r.outcome, r.reason) for r in run.attempt_records] == [
        ("not_accepted", "http_403"),
        ("unknown", "read_timeout"),
    ]
    with pytest.raises(ValueError, match="Reason"):
        NotAccepted("HTTP 403")


def test_backend_list(tmp_path: Path, fake_plugins: None) -> None:
    """Gateway apps get their backend list from the configuration."""
    config = write_config(
        tmp_path,
        {
            "server": {"public_url": "https://gw.example.org/ga4gh/tes/v1"},
            "custom": {
                "backends": [
                    {"type": "ga4gh-tes", "url": "https://tes.example.org"},
                    {"type": "ga4gh-tes", "url": "https://gw.example.org/ga4gh/tes/v1"},
                ]
            },
        },
    )
    gateway = GatewayApp(api="tes", backends=lambda conf: conf.custom["backends"])
    Foca(config_file=config, gateway=gateway).create_app()
    backends = runtime.get_backend_list()
    assert [backend.url for backend in backends.expand()] == ["https://tes.example.org"]
    runtime.reset()
    Foca(config_file=config, gateway=GatewayApp(api="tes")).create_app()
    with pytest.raises(RuntimeError, match="No backend list"):
        runtime.get_backend_list()
    runtime.reset()
    invalid = GatewayApp(api="tes", backends=lambda conf: [{"type": "x"}])
    with pytest.raises(ValueError):
        Foca(config_file=config, gateway=invalid).create_app()
    runtime.reset()


def test_backend_list_needs_public_url(tmp_path: Path, fake_plugins: None) -> None:
    """Backend lists with registries need the public URL (loop protection)."""
    registry = {
        "type": "ga4gh-service-registry",
        "url": "https://registry.example.org/ga4gh/registry/v1",
    }
    config = write_config(tmp_path, {})
    gateway = GatewayApp(api="tes", backends=lambda conf: [registry])
    with pytest.raises(ValueError, match="public_url"):
        Foca(config_file=config, gateway=gateway).create_app()
    runtime.reset()


def test_gateway_resolver(
    tmp_path: Path, fake_plugins: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first gateway binds one shared resolver policy until reset."""
    monkeypatch.setattr(http, "_RESOLVER", http._ResolverPool())
    config = write_config(
        tmp_path,
        {
            "plugins": {
                "defaults": {"http": {"resolve_threads": 2, "resolve_failure_ttl": 3}}
            }
        },
    )
    app = GatewayApp(api="tes")
    Foca(config_file=config, gateway=app).create_app()
    assert http._RESOLVER._settings == (2, 3)
    Foca(config_file=write_config(tmp_path, {}), gateway=app)
    assert http._RESOLVER._settings == (2, 3)
    host = runtime.get_host()
    with mock.patch.object(host, "close") as close, monkeypatch.context() as active:
        active.setitem(http._RESOLVER._jobs, "active", http._ResolveJob())
        with pytest.raises(RuntimeError, match="active resolver"):
            runtime.reset()
        close.assert_not_called()
        assert runtime.get_host() is host
    runtime.reset()
    assert http._RESOLVER._settings == (http.DEFAULT_RESOLVE_THREADS, 0)
