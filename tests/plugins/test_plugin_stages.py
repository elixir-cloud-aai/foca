"""Tests of the `forward` phase for later stages of a resource (#878)."""

import copy
import json
import time
from typing import Annotated, Any, ClassVar

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
    ValidationError,
)

from foca.plugins import (
    Backend,
    BackendResponse,
    Context,
    ForwardSnapshot,
    FrozenMapping,
    InboundRequest,
    InvalidSelection,
    InvalidVia,
    LoopDetected,
    OutboundRequest,
    PipelineFailed,
    PipelineRejected,
    Plugin,
    PluginHost,
    Principal,
    Rejected,
    StageInfo,
    StageResult,
)
from foca.plugins.base import EmptyModel
from foca.plugins.config import PluginsConfig
from foca.plugins.engine import NoBackendAvailable, PipelineRun, _snapshot_hash
from foca.plugins.loader import load_plugins
from foca.plugins.stages import MAX_SNAPSHOT_STATES_SIZE, json_state
from foca.plugins.testing import (
    ContractViolation,
    PluginHarness,
    check_plugin_contract,
    fake_entry_points,
    make_inbound,
    make_response,
)
from tests.plugins.fakes import FAKES

BACKEND = Backend(id="a", url="https://a.example.org")
TOKEN = "eyJhbGciOiJSUzI1NiJ9.secret-token-of-alice.signature"  # noqa: S105
PRINCIPAL = Principal(
    subject="alice",
    issuer="https://issuer.example.org",
    acting_for="carol",
    groups=("members", "admins"),
    claims={"email": "alice@example.org", "sub": "alice"},
    token=TOKEN,
)
STAGE = StageInfo(name="normal", number=1)
ENABLED = {"enabled": True, "allowed": ["presets", "inline"]}
PRESETS = {"p": ["test.stage"]}


class StageParams(BaseModel):
    """Parameters of :py:class:`StagePlugin`.

    Attributes:
        label: Label written to the outbound request.
    """

    model_config = ConfigDict(extra="forbid")

    label: str = "default"


class StagePlugin(Plugin[EmptyModel, StageParams]):
    """Record what a `forward` hook gets, and change the payload."""

    Params = StageParams

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Change the outbound request; keep the subject in the state.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        params: Any = ctx.params
        if ctx.stage is None:
            ctx.state["subject"] = ctx.principal.subject
            ctx.state["calls"] = ctx.state.get("calls", 0) + 1
        else:
            ctx.state["later"] = True  # not kept beyond the call
        outbound.payload["resolved"] = params.label
        outbound.headers["X-Stage"] = (
            "first" if ctx.stage is None else f"{ctx.stage.name}:{ctx.stage.number}"
        )
        outbound.headers["X-State"] = json.dumps(ctx.state, sort_keys=True)
        outbound.headers["X-Task"] = str(ctx.task_id)
        outbound.headers["X-Request"] = str(ctx.request_id)
        outbound.headers["X-Token"] = str(ctx.principal.token)
        outbound.headers["X-Claims"] = str(len(ctx.principal.claims))
        outbound.headers["X-Caller"] = json.dumps(
            [
                ctx.principal.subject,
                ctx.principal.subject_type,
                ctx.principal.issuer,
                ctx.principal.acting_for,
                list(ctx.principal.groups),
            ]
        )
        outbound.headers["X-Original"] = json.dumps(ctx.original, sort_keys=True)

    def on_response(self, response: BackendResponse, ctx: Context) -> None:
        """Change the state after the `forward` phase.

        Args:
            response: Response.
            ctx: Context.
        """
        ctx.state["response"] = True


class FirstStageOnly(Plugin[EmptyModel, EmptyModel]):
    """Add a step to the first stage only."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Add the step, unless in a later stage.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        if ctx.stage is not None:
            return
        outbound.payload["hash_step"] = True


class TokenKeeper(Plugin[EmptyModel, EmptyModel]):
    """Keep the caller's token in the state (wrong)."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Keep the token.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        ctx.state["nested"] = {"auth": f"Bearer {ctx.principal.token}"}


class TupleKeeper(Plugin[EmptyModel, EmptyModel]):
    """Keep data that is no JSON in the state."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Keep a tuple.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        ctx.state["pair"] = (1, 2)


class BigKeeper(Plugin[EmptyModel, EmptyModel]):
    """Keep a large state."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Keep a long string.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        ctx.state["blob"] = "x" * (MAX_SNAPSHOT_STATES_SIZE + 1)


class LaterRejecter(Plugin[EmptyModel, EmptyModel]):
    """Reject later stages."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Reject a later stage.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            Rejected: In a later stage.
        """
        if ctx.stage is not None:
            raise Rejected("no later stages", status=403)


class LaterFailer(Plugin[EmptyModel, EmptyModel]):
    """Fail in later stages."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Fail in a later stage.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            RuntimeError: In a later stage.
        """
        if ctx.stage is not None:
            raise RuntimeError("needs the caller's token")


class StageRecorder(Plugin[EmptyModel, EmptyModel]):
    """Annotate the call and add an executor in later stages."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Annotate the call; add an executor in a later stage.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        if ctx.stage is None:
            ctx.record("stage", "first")
            return
        ctx.record("stage", f"{ctx.stage.name}:{ctx.stage.number}")
        outbound.payload.setdefault("executors", []).append({"image": "hash"})


PLUGINS: dict[str, type[Plugin[Any, Any]]] = {
    **FAKES,
    "test.stage": StagePlugin,
    "test.first-only": FirstStageOnly,
    "test.token-keeper": TokenKeeper,
    "test.tuple-keeper": TupleKeeper,
    "test.big-keeper": BigKeeper,
    "test.later-rejecter": LaterRejecter,
    "test.later-failer": LaterFailer,
    "test.stage-recorder": StageRecorder,
}


def make_host(
    pipeline: list[dict[str, Any] | str],
    available: list[str] | None = None,
    **kwargs: Any,
) -> PluginHost:
    """Create a host with the plugins of these tests.

    Args:
        pipeline: Default pipeline.
        available: Plugins in the allowlist; defaults to all.
        kwargs: Other arguments of `PluginHost`, and `gateway_id`.

    Returns:
        Host.
    """
    names = PLUGINS if available is None else available
    settings = kwargs.pop("settings", {})
    conf = PluginsConfig.model_validate(
        {
            "available": {name: settings.get(name, {}) for name in names},
            "client_pipelines": kwargs.pop("client_pipelines", {}),
            "presets": kwargs.pop("presets", {}),
            "pipeline": pipeline,
            "gateway_id": kwargs.pop("gateway_id", None),
        }
    )
    plugins = load_plugins(
        conf, api="tes", find_entry_points=fake_entry_points(PLUGINS)
    )
    return PluginHost(conf, api="tes", plugins=plugins, **kwargs)


def accepted_run(
    host: PluginHost,
    principal: Principal = PRINCIPAL,
    payload: dict[str, Any] | None = None,
    task_id: str | None = "task-1",
) -> tuple[PipelineRun, OutboundRequest]:
    """Run a request until a backend accepts it.

    Args:
        host: Host.
        principal: Caller.
        payload: Payload of the request.
        task_id: Identifier of the gateway's resource.

    Returns:
        Run, and the outbound request of the accepted attempt.
    """
    run = host.start(
        InboundRequest(
            method="POST",
            path="/ga4gh/tes/v1/tasks",
            headers={"Via": "1.1 client-proxy"},  # type: ignore[arg-type]
            payload=payload or {"n": 1},
        ),
        principal,
        request_id="r1",
    )
    run.task_id = task_id
    run.request()
    for attempt in run.attempts([BACKEND]):
        attempt.succeeded(make_response(), remote_id="remote-1")
        return run, attempt.outbound
    raise AssertionError("unreachable")  # pragma: no cover


def snapshot_of(host: PluginHost, **kwargs: Any) -> ForwardSnapshot:
    """Get the snapshot of an accepted run.

    Args:
        host: Host.
        kwargs: Arguments of `accepted_run()`.

    Returns:
        Snapshot.
    """
    run, _ = accepted_run(host, **kwargs)
    return run.forward_snapshot()


def make_context(stage: StageInfo | None = None) -> Context:
    """Build a context by hand.

    Args:
        stage: Stage, if any.

    Returns:
        Context.
    """
    return Context(
        api="tes",
        plugin_id="x",
        principal=Principal(),
        params=EmptyModel(),
        original={},
        deadline=time.monotonic() + 10,
        state={},
        phase="forward",
        stage=stage,
    )


# StageInfo and Context.stage


def test_stage_info_valid() -> None:
    """Stages have a name and a number from 1."""
    stage = StageInfo(name="normal", number=2)
    assert (stage.name, stage.number) == ("normal", 2)
    with pytest.raises(AttributeError):
        stage.number = 3  # type: ignore[misc]


@pytest.mark.parametrize(
    ("name", "number"),
    [("", 1), (1, 1), ("normal", 0), ("normal", -1), ("normal", True), ("n", 1.0)],
)
def test_stage_info_invalid(name: Any, number: Any) -> None:
    """Names are non-empty strings; numbers integers from 1."""
    with pytest.raises((TypeError, ValueError)):
        StageInfo(name=name, number=number)


def test_context_stage() -> None:
    """The stage is `None` by default, and read-only."""
    assert make_context().stage is None
    ctx = make_context(STAGE)
    assert ctx.stage == STAGE
    with pytest.raises(AttributeError):
        ctx.stage = None  # type: ignore[misc]


# PipelineRun.forward_snapshot()


def test_snapshot_needs_accepted_attempt() -> None:
    """Without an accepted attempt, there is no snapshot."""
    host = make_host(["test.stage"])
    run = host.start(
        InboundRequest(method="POST", path="/ga4gh/tes/v1/tasks", payload={}),
        PRINCIPAL,
    )
    run.request()
    with pytest.raises(RuntimeError, match="accepted"):
        run.forward_snapshot()
    for attempt in run.attempts([BACKEND, Backend(id="b", url="https://b.org")]):
        attempt.failed("http_403")
        with pytest.raises(RuntimeError, match="accepted"):
            run.forward_snapshot()
        break


def test_snapshot_content() -> None:
    """Pipeline, caller without token, states, identifiers and request."""
    host = make_host(
        [
            {"id": "s", "plugin": "test.stage", "params": {"label": "phys"}},
            {"id": "t", "plugin": "test.tag", "on_failure": "skip"},
        ]
    )
    run, _ = accepted_run(host)
    snapshot = run.forward_snapshot()
    assert snapshot.version == 1
    assert snapshot.request_id == "r1"
    assert snapshot.task_id == "task-1"
    assert (snapshot.method, snapshot.path) == ("POST", "/ga4gh/tes/v1/tasks")
    assert snapshot.via == "1.1 client-proxy"
    assert snapshot.pipeline.source == "default"
    assert snapshot.pipeline.preset is None
    assert [step.model_dump() for step in snapshot.pipeline.steps] == (
        run.pipeline.describe()
    )
    assert snapshot.principal.model_dump() == {
        "subject": "alice",
        "subject_type": "user",
        "acting_for": "carol",
        "issuer": "https://issuer.example.org",
        "groups": ["members", "admins"],
    }
    # committed after the accepted attempt's forward phase, not after the
    # response phase; the `request` phase's state of another plugin too
    assert snapshot.states == {
        "test.stage": {"subject": "alice", "calls": 1},
        "test.tag": {"tagged": True},
    }


def test_snapshot_states_of_accepted_attempt() -> None:
    """States are those after the forward phase of the accepted attempt."""
    host = make_host(["test.stage"])
    run = host.start(
        InboundRequest(method="POST", path="/ga4gh/tes/v1/tasks", payload={}),
        PRINCIPAL,
    )
    run.request()
    second = Backend(id="b", url="https://b.example.org")
    for attempt in run.attempts([BACKEND, second]):
        if attempt.backend.id == "a":
            attempt.failed("http_403")
            continue
        attempt.succeeded(make_response(), remote_id="remote-2")
        break
    assert run.forward_snapshot().states["test.stage"]["calls"] == 2


def test_snapshot_json_round_trip() -> None:
    """Snapshots are JSON data, and are restored unchanged."""
    host = make_host(["test.stage"])
    snapshot = snapshot_of(host)
    data = json.loads(json.dumps(snapshot.model_dump(mode="json")))
    restored = ForwardSnapshot.model_validate(data)
    assert restored == snapshot
    assert ForwardSnapshot.model_validate_json(snapshot.model_dump_json()) == snapshot


def test_snapshot_has_no_token_or_claims() -> None:
    """Neither the caller's token nor its claims are in the snapshot."""
    host = make_host(["test.stage"])
    text = snapshot_of(host).model_dump_json()
    assert TOKEN not in text
    assert "secret-token" not in text
    assert "alice@example.org" not in text
    assert "claims" not in text
    assert "token" not in text


def test_snapshot_refuses_state_with_token() -> None:
    """A state that holds the caller's token makes the snapshot fail."""
    host = make_host(["test.token-keeper", "test.stage"])
    run, _ = accepted_run(host)
    with pytest.raises(ValueError, match=r"test\.token-keeper") as info:
        run.forward_snapshot()
    assert TOKEN not in str(info.value)


def test_snapshot_without_token() -> None:
    """Callers without a token (or an empty one) are fine."""
    host = make_host(["test.token-keeper", "test.stage"])
    for principal in (Principal(subject="bob"), Principal(subject="bob", token="")):
        snapshot = snapshot_of(host, principal=principal)
        assert snapshot.principal.subject == "bob"


def test_snapshot_refuses_state_that_is_no_json() -> None:
    """States must be JSON data, which they are restored as."""
    host = make_host(["test.tuple-keeper"])
    run, _ = accepted_run(host)
    with pytest.raises(ValueError, match=r"test\.tuple-keeper"):
        run.forward_snapshot()


def test_snapshot_refuses_large_states() -> None:
    """States are limited in size."""
    host = make_host(["test.big-keeper"])
    run, _ = accepted_run(host)
    with pytest.raises(ValueError, match="exceed"):
        run.forward_snapshot()


def test_snapshot_is_a_copy() -> None:
    """Changes of the run's states don't change the snapshot, and back."""
    host = make_host(["test.stage"])
    run, _ = accepted_run(host)
    snapshot = run.forward_snapshot()
    snapshot.states["test.stage"]["subject"] = "mallory"
    assert run.forward_snapshot().states["test.stage"]["subject"] == "alice"


def test_snapshot_model_refuses_unknown_fields() -> None:
    """Stored snapshots with unknown fields (e.g., a token) are refused."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    with pytest.raises(ValidationError):
        ForwardSnapshot.model_validate({**data, "token": TOKEN})
    data["principal"]["token"] = TOKEN
    with pytest.raises(ValidationError):
        ForwardSnapshot.model_validate(data)
    with pytest.raises(ValidationError):
        ForwardSnapshot.model_validate({**data, "version": 2})


# PluginHost.forward_stage()


def test_forward_stage_runs_forward_phase() -> None:
    """Forward plugins change later stages, with their state restored."""
    host = make_host(
        [
            {"id": "s", "plugin": "test.stage", "params": {"label": "phys"}},
            "test.first-only",
        ],
        gateway_id="gw.example.org",
    )
    run, first = accepted_run(host)
    assert first.headers["X-Stage"] == "first"
    assert first.payload["hash_step"] is True
    snapshot = run.forward_snapshot()
    payload = {"n": 2}
    outbound = host.forward_stage(snapshot, BACKEND, payload, STAGE)
    assert payload == {"n": 2}  # not changed in place
    assert outbound.backend == BACKEND
    assert (outbound.method, outbound.path) == ("POST", "/ga4gh/tes/v1/tasks")
    assert outbound.payload == {"n": 2, "resolved": "phys"}  # no hash step
    assert outbound.headers["X-Stage"] == "normal:1"
    assert json.loads(outbound.headers["X-State"]) == {
        "subject": "alice",
        "calls": 1,
        "later": True,
    }
    assert outbound.headers["X-Task"] == "task-1"
    assert outbound.headers["X-Request"] == "r1"
    assert outbound.headers["X-Token"] == "None"
    assert outbound.headers["X-Claims"] == "0"
    assert json.loads(outbound.headers["X-Caller"]) == [
        "alice",
        "user",
        "https://issuer.example.org",
        "carol",
        ["members", "admins"],
    ]
    assert json.loads(outbound.headers["X-Original"]) == {"n": 2}
    assert outbound.headers["Via"] == "1.1 client-proxy, 1.1 gw.example.org"
    assert outbound.auth is None


def test_forward_stage_from_stored_snapshot() -> None:
    """A snapshot restored from JSON works as the original."""
    host = make_host(["test.stage"])
    snapshot = snapshot_of(host)
    stored = json.dumps(snapshot.model_dump(mode="json"))
    restored = ForwardSnapshot.model_validate(json.loads(stored))
    outbound = host.forward_stage(restored, BACKEND, {"n": 2}, STAGE)
    assert json.loads(outbound.headers["X-State"])["subject"] == "alice"


def test_forward_stage_method_and_path() -> None:
    """Method and path default to the request's; apps may set others."""
    host = make_host(["test.stage"])
    snapshot = snapshot_of(host)
    outbound = host.forward_stage(
        snapshot, BACKEND, {}, STAGE, method="PUT", path="/v1/tasks"
    )
    assert (outbound.method, outbound.path) == ("PUT", "/v1/tasks")


def test_forward_stage_state_isolation() -> None:
    """Restored states are per snapshot and call; none leaks into another."""
    host = make_host(["test.stage"])
    alice = snapshot_of(host)
    bob = snapshot_of(host, principal=Principal(subject="bob"), task_id="task-2")
    alice_before = copy.deepcopy(alice.model_dump())
    for snapshot, subject, task in ((alice, "alice", "task-1"), (bob, "bob", "task-2")):
        for _ in range(2):  # the later stage's change is not kept
            outbound = host.forward_stage(snapshot, BACKEND, {}, STAGE)
            assert json.loads(outbound.headers["X-State"]) == {
                "subject": subject,
                "calls": 1,
                "later": True,
            }
            assert outbound.headers["X-Task"] == task
    assert alice.model_dump() == alice_before
    assert "later" not in alice.states["test.stage"]
    # a snapshot without the plugin's state gives it an empty one
    empty = alice.model_copy(update={"states": {}})
    outbound = host.forward_stage(empty, BACKEND, {}, STAGE)
    assert json.loads(outbound.headers["X-State"]) == {"later": True}


def test_forward_stage_rejected() -> None:
    """A rejection stops the stage."""
    host = make_host(["test.stage", "test.later-rejecter"])
    snapshot = snapshot_of(host)
    with pytest.raises(PipelineRejected) as info:
        host.forward_stage(snapshot, BACKEND, {}, STAGE)
    assert info.value.code == 403
    assert info.value.step == "test.later-rejecter"
    assert info.value.run.stage == STAGE


def test_forward_stage_failed_step() -> None:
    """A failed required step fails the stage; skippable ones are skipped."""
    host = make_host(["test.stage", "test.later-failer"])
    with pytest.raises(PipelineFailed) as info:
        host.forward_stage(snapshot_of(host), BACKEND, {}, STAGE)
    assert info.value.step == "test.later-failer"
    executions = info.value.run.executions
    assert executions[-1].outcome == "error"
    assert executions[-1].phase == "forward"
    host = make_host(
        ["test.stage", {"plugin": "test.later-failer", "on_failure": "skip"}]
    )
    outbound = host.forward_stage(snapshot_of(host), BACKEND, {}, STAGE)
    assert outbound.payload == {"resolved": "default"}


def test_forward_stage_plugin_gone() -> None:
    """Plugins no longer loaded are left out, as when resolving pipelines."""
    old = make_host(
        [
            "test.stage",
            {"plugin": "test.first-only", "on_failure": "skip"},
            "test.later-rejecter",
        ]
    )
    snapshot = snapshot_of(old)
    new = make_host(
        ["test.stage"], available=["test.stage", "test.later-rejecter"]
    )  # without test.first-only
    outbound = new.forward_stage(
        snapshot.model_copy(
            update={
                "pipeline": snapshot.pipeline.model_copy(
                    update={"steps": snapshot.pipeline.steps[:2]}
                )
            }
        ),
        BACKEND,
        {},
        STAGE,
    )
    assert outbound.payload == {"resolved": "default"}
    gone = make_host(["test.stage"], available=["test.stage"])
    with pytest.raises(PipelineFailed) as info:  # required step without plugin
        gone.forward_stage(snapshot, BACKEND, {}, STAGE)
    assert info.value.step == "test.later-rejecter"


def test_forward_stage_invalid_params() -> None:
    """Parameters that are no longer valid leave the alternative out."""
    host = make_host([{"plugin": "test.stage", "params": {"label": "x"}}])
    data = snapshot_of(host).model_dump(mode="json")
    data["pipeline"]["steps"][0]["alternatives"][0]["params"] = {"unknown": 1}
    with pytest.raises(PipelineFailed):
        host.forward_stage(ForwardSnapshot.model_validate(data), BACKEND, {}, STAGE)


def test_forward_stage_own_url() -> None:
    """Backends at the gateway's own URL are refused."""
    host = make_host(["test.stage"], public_url="https://gw.example.org")
    snapshot = snapshot_of(host)
    own = Backend(id="own", url="https://gw.example.org/ga4gh/tes/v1")
    with pytest.raises(NoBackendAvailable):
        host.forward_stage(snapshot, own, {}, STAGE)


def test_forward_stage_validate_outbound() -> None:
    """The app's outbound check applies; its exception reaches the app."""
    seen: list[OutboundRequest] = []

    def check(outbound: OutboundRequest) -> None:
        seen.append(outbound)
        if outbound.payload.get("bad"):
            raise ValueError("not serializable")

    host = make_host(["test.stage"], validate_outbound=check)
    snapshot = snapshot_of(host)
    outbound = host.forward_stage(snapshot, BACKEND, {}, STAGE)
    assert seen[-1] is outbound
    with pytest.raises(ValueError, match="serializable"):
        host.forward_stage(snapshot, BACKEND, {"bad": True}, STAGE)


def test_forward_stage_checks_stage() -> None:
    """The stage must be a `StageInfo`."""
    host = make_host(["test.stage"])
    snapshot = snapshot_of(host)
    with pytest.raises(TypeError):
        host.forward_stage(snapshot, BACKEND, {}, None)  # type: ignore[arg-type]


def test_forward_stage_subject_type_without_subject() -> None:
    """A stored caller with a subject type but no subject is refused."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["principal"]["subject"] = None
    with pytest.raises(ValidationError):
        ForwardSnapshot.model_validate(data)


# PluginHost.forward_stage_result()


def test_forward_stage_result_returns_run() -> None:
    """A successful stage returns the outbound request and the stage's run."""
    host = make_host(["test.stage", "test.stage-recorder"])
    snapshot = snapshot_of(host)
    result = host.forward_stage_result(snapshot, BACKEND, {"n": 2}, STAGE)
    assert isinstance(result, StageResult)
    assert result.outbound.payload == {
        "n": 2,
        "resolved": "default",
        "executors": [{"image": "hash"}],
    }
    assert result.outbound.headers["X-Stage"] == "normal:1"
    run = result.run
    assert isinstance(run, PipelineRun)
    assert run.stage == STAGE
    assert (run.request_id, run.task_id) == ("r1", "task-1")
    assert run.original == {"n": 2}
    assert [(e.step, e.phase, e.outcome) for e in run.executions] == [
        ("test.stage", "forward", "ok"),
        ("test.stage-recorder", "forward", "ok"),
    ]
    assert run.executions[0].annotations == {}
    assert run.executions[1].annotations == {"stage": "normal:1"}
    assert run.executions[1].changes is not None
    assert run.executions[1].changes["paths"] == ["/payload/executors"]
    assert not run.attempt_records


def test_forward_stage_result_same_outbound_as_forward_stage() -> None:
    """`forward_stage()` returns the outbound request of the result."""
    host = make_host(["test.stage", "test.stage-recorder"], gateway_id="gw.x")
    snapshot = snapshot_of(host)
    outbound = host.forward_stage(snapshot, BACKEND, {"n": 2}, STAGE)
    result = host.forward_stage_result(snapshot, BACKEND, {"n": 2}, STAGE)
    assert isinstance(outbound, OutboundRequest)
    assert result.outbound == outbound


def test_forward_stage_result_provenance() -> None:
    """The stage's provenance names the stage, its plugins and executions."""
    host = make_host(["test.stage", "test.stage-recorder"])
    run, _ = accepted_run(host)
    assert "stage" not in run.provenance()  # the first stage has none
    result = host.forward_stage_result(run.forward_snapshot(), BACKEND, {"n": 2}, STAGE)
    record = result.run.provenance()
    assert record["stage"] == {
        "name": "normal",
        "number": 1,
        "snapshot_hash": run.provenance()["pipeline"]["resolved_hash"],
        "dropped": [],
    }
    assert record["request_id"] == "r1"
    assert record["pipeline"]["resolved"] == run.provenance()["pipeline"]["resolved"]
    assert sorted(record["plugins"].values()) == ["test.stage", "test.stage-recorder"]
    assert [e["annotations"] for e in record["executions"]] == [
        {},
        {"stage": "normal:1"},
    ]
    assert all("attempt" not in e for e in record["executions"])
    assert record["attempts"] == []
    assert record["selection"] is None
    assert record["route"]["candidates_in"] == record["route"]["candidates_out"] == []
    assert record["final_reason"] is None
    assert "stage" not in run.provenance()  # the request's record is unchanged


def test_forward_stage_result_provenance_dropped_steps() -> None:
    """The stage's record names the snapshot's pipeline and what was dropped."""
    old = make_host(
        [
            {"id": "s1", "plugin": "test.stage", "on_failure": "skip"},
            "test.stage-recorder",
        ]
    )
    run, _ = accepted_run(old)
    snapshot = run.forward_snapshot()
    requested = run.provenance()["pipeline"]["resolved_hash"]
    same = old.forward_stage_result(snapshot, BACKEND, {}, STAGE).run.provenance()
    assert same["stage"]["snapshot_hash"] == requested
    assert same["stage"]["dropped"] == []
    new = make_host(["test.stage-recorder"], available=["test.stage-recorder"])
    record = new.forward_stage_result(snapshot, BACKEND, {}, STAGE).run.provenance()
    assert record["stage"]["snapshot_hash"] == requested
    assert record["pipeline"]["resolved_hash"] != requested  # restored
    assert record["stage"]["dropped"] == [
        {"step": "s1", "plugin": "test.stage", "reason": "not_loaded"},
        {"step": "s1", "reason": "no_alternative_left"},
    ]
    required = make_host(["test.stage", "test.stage-recorder"])
    failing = snapshot_of(required)
    with pytest.raises(PipelineFailed) as info:
        new.forward_stage_result(failing, BACKEND, {}, STAGE)
    resolved = info.value.run.provenance()["pipeline"]["resolved"]
    assert [step["id"] for step in resolved] == ["test.stage-recorder"]
    failed = info.value.run.provenance()["stage"]
    assert failed["dropped"] == [
        {"step": "test.stage", "plugin": "test.stage", "reason": "not_loaded"},
        {"step": "test.stage", "reason": "no_alternative_left"},
    ]


def test_forward_stage_result_dropped_invalid_params() -> None:
    """Alternatives whose params are no longer valid are named."""
    host = make_host(
        [{"id": "s", "plugin": "test.stage", "params": {"label": "x"}}],
    )
    snapshot = snapshot_of(host)
    step = snapshot.pipeline.steps[0]
    bad = step.model_copy(
        update={
            "alternatives": [
                step.alternatives[0].model_copy(update={"params": {"label": 1}}),
                step.alternatives[0],
            ]
        }
    )
    changed = snapshot.model_copy(
        update={"pipeline": snapshot.pipeline.model_copy(update={"steps": [bad]})}
    )
    record = host.forward_stage_result(changed, BACKEND, {}, STAGE).run.provenance()
    assert record["stage"]["dropped"] == [
        {"step": "s", "plugin": "test.stage", "reason": "invalid_params"}
    ]


def test_forward_stage_result_dropped_after_failed_step() -> None:
    """A failed required step doesn't hide what later steps left out."""
    old = make_host(["test.stage", "test.stage-recorder"])
    snapshot = snapshot_of(old)
    new = make_host(["test.stage-recorder"], available=["test.stage-recorder"])
    later = snapshot.pipeline.steps[1]
    gone = later.model_copy(
        update={
            "alternatives": [
                later.alternatives[0].model_copy(update={"plugin": "test.gone"})
            ]
        }
    )
    changed = snapshot.model_copy(
        update={
            "pipeline": snapshot.pipeline.model_copy(
                update={"steps": [snapshot.pipeline.steps[0], gone]}
            )
        }
    )
    with pytest.raises(PipelineFailed) as info:
        new.forward_stage_result(changed, BACKEND, {}, STAGE)
    assert info.value.step == "test.stage"
    assert info.value.run.provenance()["stage"]["dropped"] == [
        {"step": "test.stage", "plugin": "test.stage", "reason": "not_loaded"},
        {"step": "test.stage", "reason": "no_alternative_left"},
        {"step": "test.stage-recorder", "plugin": "test.gone", "reason": "not_loaded"},
        {"step": "test.stage-recorder", "reason": "no_alternative_left"},
    ]


def test_snapshot_hash_not_json() -> None:
    """Steps that are no I-JSON have no snapshot hash."""
    snapshot = snapshot_of(make_host(["test.stage"]))
    step = snapshot.pipeline.steps[0]
    big = step.model_copy(
        update={
            "alternatives": [
                step.alternatives[0].model_copy(update={"params": {"n": 2**60}})
            ]
        }
    )
    changed = snapshot.model_copy(
        update={"pipeline": snapshot.pipeline.model_copy(update={"steps": [big]})}
    )
    assert _snapshot_hash(snapshot) is not None
    assert _snapshot_hash(changed) is None


def test_forward_stage_result_errors_carry_run() -> None:
    """A failing stage raises as `forward_stage()` does, with the run."""
    host = make_host(["test.stage-recorder", "test.later-rejecter"])
    snapshot = snapshot_of(host)
    with pytest.raises(PipelineRejected) as info:
        host.forward_stage_result(snapshot, BACKEND, {}, STAGE)
    assert info.value.run.executions[0].annotations == {"stage": "normal:1"}
    assert info.value.run.provenance()["stage"]["number"] == 1
    with pytest.raises(TypeError):
        host.forward_stage_result(snapshot, BACKEND, {}, None)  # type: ignore[arg-type]


# PluginHarness.run_forward_stage()


def test_harness_run_forward_stage() -> None:
    """Plugin authors test their later-stage behaviour with the harness."""
    with PluginHarness(StagePlugin, params={"label": "h"}) as harness:
        outbound = harness.run_forward_stage(STAGE, payload={"n": 3})
    assert outbound.payload == {"n": 3, "resolved": "h"}
    assert outbound.headers["X-Stage"] == "normal:1"
    assert json.loads(outbound.headers["X-State"])["calls"] == 1


def test_harness_run_forward_stage_default_payload() -> None:
    """Without a payload, the stage gets the request's payload."""
    inbound = make_inbound({"n": 5})
    with PluginHarness(StagePlugin) as harness:
        outbound = harness.run_forward_stage(
            StageInfo(name="again", number=2), inbound=inbound
        )
    assert outbound.payload == {"n": 5, "resolved": "default"}
    assert json.loads(outbound.headers["X-Original"]) == {"n": 5}


def test_harness_run_forward_stage_result() -> None:
    """Plugin authors test what their hooks record in later stages."""
    with PluginHarness(StageRecorder) as harness:
        result = harness.run_forward_stage_result(STAGE, payload={"n": 3})
        assert harness.run is not result.run  # the first stage's run
        assert [e.annotations for e in harness.executions if e.phase == "forward"] == [
            {"stage": "first"}
        ]
    assert result.outbound.payload == {"n": 3, "executors": [{"image": "hash"}]}
    assert [e.annotations for e in result.run.executions] == [{"stage": "normal:1"}]
    assert result.run.provenance()["stage"]["name"] == "normal"


# json_state()


class _Dict(dict):  # type: ignore[type-arg]
    """Subclass of `dict`, which would be restored as a `dict`."""


def _cycle() -> dict[str, Any]:
    """Build a state that contains itself.

    Returns:
        State.
    """
    state: dict[str, Any] = {}
    state["self"] = state
    return state


@pytest.mark.parametrize(
    "state",
    [
        {"set": {1, 2}},
        {"claims": FrozenMapping({"sub": "alice"})},
        {"nan": float("nan")},
        {"big": 2**60},
        {"bytes": b"x"},
        {1: "int key"},
        {"nested": [{"pair": (1, 2)}]},
        {"sub": _Dict(a=1)},
        _cycle(),
    ],
)
def test_json_state_refuses(state: dict[str, Any]) -> None:
    """States that are no I-JSON, or would change on restore, are refused."""
    with pytest.raises(ValueError, match="no JSON data"):
        json_state("p", state, None)


def test_json_state_copies() -> None:
    """JSON states are copied."""
    state: dict[str, Any] = {"a": [1, 2.5, "x", None, True, {"b": []}]}
    copied = json_state("p", state, "token-value")
    assert copied == state
    copied["a"].append(3)
    assert len(state["a"]) == 6


def test_snapshot_refuses_token_in_params() -> None:
    """The caller's token is refused anywhere in the snapshot."""
    host = make_host([{"plugin": "test.stage", "params": {"label": TOKEN}}])
    run, _ = accepted_run(host)
    with pytest.raises(ValueError, match="token") as info:
        run.forward_snapshot()
    assert TOKEN not in str(info.value)


class PhaseRecorder(Plugin[EmptyModel, EmptyModel]):
    """Record `ctx.stage` per phase; ask for a retry on refusal."""

    seen: ClassVar[list[tuple[str, StageInfo | None]]] = []

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Record the stage.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        self.seen.append(("request", ctx.stage))

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Record the stage; ask for a retry.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        self.seen.append(("forward", ctx.stage))
        assert ctx.refusal_retry is False
        ctx.retry_on_refusal()

    def on_response(self, response: BackendResponse, ctx: Context) -> None:
        """Record the stage.

        Args:
            response: Response.
            ctx: Context.
        """
        self.seen.append(("response", ctx.stage))


def test_stage_only_in_forward_phase_of_stages() -> None:
    """`ctx.stage` is set only in the forward phase of a later stage."""
    PhaseRecorder.seen = []
    with PluginHarness(PhaseRecorder) as harness:
        harness.run_forward_stage(STAGE)
    assert PhaseRecorder.seen == [
        ("request", None),
        ("forward", None),
        ("response", None),
        ("forward", STAGE),
    ]


def test_harness_run_forward_stage_without_request() -> None:
    """The harness may skip the request phase."""
    PhaseRecorder.seen = []
    with PluginHarness(PhaseRecorder) as harness:
        harness.run_forward_stage(STAGE, request=False)
    assert [phase for phase, _ in PhaseRecorder.seen] == [
        "forward",
        "response",
        "forward",
    ]


def test_snapshot_model_refuses_invalid_states() -> None:
    """Stored states are objects, by plugin identifier."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    for states in ({"test.stage": [1]}, {"test.stage": "x"}, ["x"]):
        with pytest.raises(ValidationError):
            ForwardSnapshot.model_validate({**data, "states": states})
    with pytest.raises(ValidationError):
        ForwardSnapshot.model_validate({**data, "version": "1"})


class BuggyParams(Plugin[EmptyModel, StageParams]):
    """Fail to check parameters when a later stage restores them."""

    Params = StageParams
    fail = False

    def check_params(self, params: StageParams) -> None:
        """Fail if asked to.

        Args:
            params: Parameters.

        Raises:
            RuntimeError: If asked to.
        """
        if self.fail:
            raise RuntimeError("bug")

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Mark the payload.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        outbound.payload["buggy"] = True


def test_forward_stage_check_params_bug() -> None:
    """A plugin bug in `check_params` leaves the alternative out, logged."""
    with PluginHarness(BuggyParams, on_failure="skip") as harness:
        harness.plugin.instance.fail = False  # type: ignore[attr-defined]
        run = harness.start()
        run.request()
        for attempt in run.attempts([BACKEND]):
            attempt.succeeded(make_response())
        snapshot = run.forward_snapshot()
        harness.plugin.instance.fail = True  # type: ignore[attr-defined]
        result = harness.host.forward_stage_result(snapshot, BACKEND, {}, STAGE)
    assert "buggy" not in result.outbound.payload
    assert result.run.provenance()["stage"]["dropped"] == [
        {"step": "test", "plugin": "test.plugin", "reason": "check_failed"},
        {"step": "test", "reason": "no_alternative_left"},
    ]


class SecretParams(BaseModel):
    """Parameters with a secret and an excluded field.

    Attributes:
        key: Secret.
        hidden: Field left out of dumps.
    """

    model_config = ConfigDict(extra="forbid")

    key: SecretStr = SecretStr("")
    hidden: str = Field("default", exclude=True)


class SecretPlugin(Plugin[EmptyModel, SecretParams]):
    """Plugin with parameters that change in JSON."""

    Params = SecretParams

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Do nothing.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """


@pytest.mark.parametrize("params", [{"key": "real-secret"}, {"hidden": "set"}])
def test_snapshot_refuses_params_that_change_in_json(params: dict[str, Any]) -> None:
    """Secrets (masked in JSON) and excluded fields can't be in snapshots."""
    with (
        PluginHarness(SecretPlugin, params=params) as harness,
        pytest.raises(ValueError, match="change in JSON") as info,
    ):
        harness.run_forward_stage(STAGE)
    assert "real-secret" not in str(info.value)
    with PluginHarness(SecretPlugin) as harness:  # defaults are fine
        harness.run_forward_stage(STAGE)


def _as_client(snapshot: ForwardSnapshot) -> ForwardSnapshot:
    """Make a snapshot's pipeline a client's own.

    Args:
        snapshot: Snapshot.

    Returns:
        Snapshot with source `client` and steps of origin `client`.
    """
    data = snapshot.model_dump(mode="json")
    data["pipeline"]["source"] = "client"
    for step in data["pipeline"]["steps"]:
        step["origin"] = "client"
    return ForwardSnapshot.model_validate(data)


def test_forward_stage_rechecks_client_pipelines() -> None:
    """Client pipelines must still be enabled, their plugins selectable."""
    host = make_host(["test.stage"])
    client = _as_client(snapshot_of(host))
    with pytest.raises(InvalidSelection):
        host.forward_stage(client, BACKEND, {}, STAGE)
    enabled = make_host(
        ["test.stage"],
        client_pipelines=ENABLED,
        settings={"test.stage": {"client_selectable": True}},
    )
    outbound = enabled.forward_stage(client, BACKEND, {}, STAGE)
    assert outbound.payload == {"resolved": "default"}
    closed = make_host(
        ["test.stage"],
        client_pipelines=ENABLED,
        settings={"test.stage": {"client_selectable": False}},
    )
    with pytest.raises(PipelineFailed):
        closed.forward_stage(client, BACKEND, {}, STAGE)


def test_forward_stage_rechecks_roles() -> None:
    """Plugins of presets need the caller's roles, also in later stages."""
    host = make_host(["test.stage"])
    data = snapshot_of(host).model_dump(mode="json")
    data["pipeline"]["source"] = "preset"
    data["pipeline"]["preset"] = "p"
    data["pipeline"]["steps"][0]["origin"] = "preset"
    preset = ForwardSnapshot.model_validate(data)
    members = make_host(
        ["test.stage"],
        client_pipelines=ENABLED,
        presets=PRESETS,
        settings={"test.stage": {"roles": ["members"]}},
    )
    outbound = members.forward_stage(preset, BACKEND, {}, STAGE)
    assert outbound.payload == {"resolved": "default"}
    others = make_host(
        ["test.stage"],
        client_pipelines=ENABLED,
        presets=PRESETS,
        settings={"test.stage": {"roles": ["others"]}},
    )
    with pytest.raises(PipelineFailed):
        others.forward_stage(preset, BACKEND, {}, STAGE)
    # the admin's framing steps are not checked for roles
    data["pipeline"]["steps"][0]["origin"] = "prepend"
    framed = ForwardSnapshot.model_validate(data)
    outbound = others.forward_stage(framed, BACKEND, {}, STAGE)
    assert outbound.payload == {"resolved": "default"}
    # the default pipeline applies to every caller
    default = snapshot_of(host)
    outbound = others.forward_stage(default, BACKEND, {}, STAGE)
    assert outbound.payload == {"resolved": "default"}


class OneWayParams(BaseModel):
    """Parameters whose JSON form is not valid input.

    Attributes:
        count: Number, written out as text.
    """

    count: Annotated[
        int, PlainSerializer(lambda value: f"n{value}", return_type=str)
    ] = 1


class OneWayPlugin(Plugin[EmptyModel, OneWayParams]):
    """Plugin with parameters that fail validation in JSON."""

    Params = OneWayParams

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Do nothing.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """


def test_snapshot_refuses_params_without_json_form() -> None:
    """Parameters whose JSON form fails validation are refused."""
    with (
        PluginHarness(OneWayPlugin) as harness,
        pytest.raises(ValueError, match="change in JSON"),
    ):
        harness.run_forward_stage(STAGE)


@pytest.mark.parametrize(
    ("source", "client_pipelines"),
    [
        ("client", {"enabled": True, "allowed": ["presets"]}),
        ("preset", {"enabled": True, "allowed": ["inline"]}),
        ("preset", {"enabled": False}),
        ("client", {**ENABLED, "roles": ["others"]}),
    ],
)
def test_forward_stage_rechecks_choice(
    source: str, client_pipelines: dict[str, Any]
) -> None:
    """Choosing presets or own pipelines must still be allowed."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["pipeline"]["source"] = source
    data["pipeline"]["preset"] = "p" if source == "preset" else None
    data["pipeline"]["steps"][0]["origin"] = source
    snapshot = ForwardSnapshot.model_validate(data)
    host = make_host(["test.stage"], client_pipelines=client_pipelines, presets=PRESETS)
    with pytest.raises(InvalidSelection) as info:
        host.forward_stage(snapshot, BACKEND, {}, STAGE)
    assert info.value.run.stage == STAGE


def test_forward_stage_refuses_removed_preset() -> None:
    """A preset that no longer exists isn't run for later stages."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["pipeline"]["source"] = "preset"
    data["pipeline"]["preset"] = "gone"
    data["pipeline"]["steps"][0]["origin"] = "preset"
    snapshot = ForwardSnapshot.model_validate(data)
    host = make_host(["test.stage"], client_pipelines=ENABLED, presets=PRESETS)
    with pytest.raises(InvalidSelection, match="Preset"):
        host.forward_stage(snapshot, BACKEND, {}, STAGE)


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "//attacker.example/x"), ("PO ST", None), (None, "/x?y=1"), (None, "x")],
)
def test_forward_stage_checks_method_and_path(
    method: str | None, path: str | None
) -> None:
    """Invalid methods and paths are refused, also without forward hooks."""
    host = make_host(["test.tag"])  # no forward hook
    snapshot = snapshot_of(host)
    with pytest.raises(ValueError, match=r"method|Path"):
        host.forward_stage(snapshot, BACKEND, {}, STAGE, method=method, path=path)


def test_forward_stage_checks_via() -> None:
    """Stored Via headers are checked for loops and length again."""
    host = make_host(["test.stage"], gateway_id="gw.example.org")
    snapshot = snapshot_of(host)
    looped = snapshot.model_copy(update={"via": "1.1 proxy, 1.1 GW.example.org"})
    with pytest.raises(LoopDetected):
        host.forward_stage(looped, BACKEND, {}, STAGE)
    long = snapshot.model_copy(update={"via": "1.1 " + "x" * 1100})
    with pytest.raises(InvalidVia):
        host.forward_stage(long, BACKEND, {}, STAGE)


def test_snapshot_model_refuses_large_states() -> None:
    """Stored snapshots with states beyond the limit are refused."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["states"] = {"test.stage": {"blob": "x" * MAX_SNAPSHOT_STATES_SIZE}}
    with pytest.raises(ValidationError, match="exceed"):
        ForwardSnapshot.model_validate(data)


def _as_bool(value: Any) -> bool:
    """Write a value out as a boolean.

    A function, as `PlainSerializer(bool)` fails with the oldest supported
    pydantic (no signature of builtins).

    Args:
        value: Value.

    Returns:
        Its truth value.
    """
    return bool(value)


class TypeChangingParams(BaseModel):
    """Parameters whose JSON form changes a value's type, not its value.

    Attributes:
        flag: Any value, written out as a boolean.
    """

    flag: Annotated[Any, PlainSerializer(_as_bool)] = 0


class TypeChangingPlugin(Plugin[EmptyModel, TypeChangingParams]):
    """Plugin with parameters that change type in JSON."""

    Params = TypeChangingParams

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Do nothing.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """


def test_snapshot_refuses_params_that_change_type() -> None:
    """`1` becoming `True` in JSON is a change, though `1 == True`."""
    with (
        PluginHarness(TypeChangingPlugin, params={"flag": 1}) as harness,
        pytest.raises(ValueError, match="change in JSON"),
    ):
        harness.run_forward_stage(STAGE)


# Origins of the snapshot's steps (L1 of the 0.25.0 pre-release review)


@pytest.mark.parametrize("origin", ["bogus", "Client", "PIPELINE", ""])
def test_snapshot_model_refuses_unknown_origin(origin: str) -> None:
    """Stored steps with an origin that FOCA never writes are refused."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["pipeline"]["steps"][0]["origin"] = origin
    with pytest.raises(ValidationError, match="origin"):
        ForwardSnapshot.model_validate(data)


@pytest.mark.parametrize(
    ("source", "origin"),
    [
        ("default", "prepend"),
        ("default", "append"),
        ("default", "preset"),
        ("default", "client"),
        ("preset", "pipeline"),
        ("preset", "client"),
        ("client", "pipeline"),
        ("client", "preset"),
    ],
)
def test_snapshot_model_refuses_origin_of_other_source(
    source: str, origin: str
) -> None:
    """Steps must come from the snapshot's source (or the admin's frame)."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    data["pipeline"]["source"] = source
    data["pipeline"]["preset"] = "p" if source == "preset" else None
    data["pipeline"]["steps"][0]["origin"] = origin
    with pytest.raises(ValidationError, match="origin"):
        ForwardSnapshot.model_validate(data)


@pytest.mark.parametrize(
    ("source", "origins"),
    [
        ("default", ["pipeline"]),
        ("preset", ["prepend", "preset", "append"]),
        ("client", ["prepend", "client", "append"]),
    ],
)
def test_snapshot_model_accepts_origins_of_source(
    source: str, origins: list[str]
) -> None:
    """Steps of the snapshot's source and the admin's frame are accepted."""
    data = snapshot_of(make_host(["test.stage"])).model_dump(mode="json")
    step = data["pipeline"]["steps"][0]
    data["pipeline"]["source"] = source
    data["pipeline"]["preset"] = "p" if source == "preset" else None
    data["pipeline"]["steps"] = [
        {**step, "id": f"s{index}", "origin": origin}
        for index, origin in enumerate(origins)
    ]
    snapshot = ForwardSnapshot.model_validate(data)
    assert [s.origin for s in snapshot.pipeline.steps] == origins


def test_forward_stage_drops_alternative_no_longer_allowed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A preset's skippable step whose plugin roles no longer allow is dropped.

    Unlike at request time, where the preset would be refused as a whole.
    """
    host = make_host(
        ["test.stage", {"plugin": "test.first-only", "on_failure": "skip"}]
    )
    data = snapshot_of(host).model_dump(mode="json")
    data["pipeline"]["source"] = "preset"
    data["pipeline"]["preset"] = "p"
    for step in data["pipeline"]["steps"]:
        step["origin"] = "preset"
    preset = ForwardSnapshot.model_validate(data)
    others = make_host(
        ["test.stage"],
        client_pipelines=ENABLED,
        presets=PRESETS,
        settings={"test.first-only": {"roles": ["others"]}},
    )
    result = others.forward_stage_result(preset, BACKEND, {}, STAGE)
    assert result.outbound.payload == {"resolved": "default"}
    assert result.run.provenance()["pipeline"]["requested"] == "tags[gateway.pipeline]"
    default = others.forward_stage_result(snapshot_of(others), BACKEND, {}, STAGE)
    assert default.run.provenance()["pipeline"]["requested"] is None
    assert result.run.provenance()["stage"]["dropped"] == [
        {
            "step": "test.first-only",
            "plugin": "test.first-only",
            "reason": "not_allowed",
        },
        {"step": "test.first-only", "reason": "no_alternative_left"},
    ]
    assert "no longer allowed" in caplog.text
    assert "has no plugin left; dropped" in caplog.text


# Contract check of later stages (L7 of the 0.25.0 pre-release review)


@pytest.mark.parametrize("plugin", [StagePlugin, FirstStageOnly, LaterRejecter])
def test_contract_runs_later_stage(plugin: type[Plugin[Any, Any]]) -> None:
    """Plugins that work in later stages, or reject them, meet the contract."""
    check_plugin_contract(plugin, threads=2)


@pytest.mark.parametrize(
    ("plugin", "problem"),
    [
        (TupleKeeper, "State of plugin test.plugin is no JSON data"),
        (TokenKeeper, "holds the caller's token"),
        (BigKeeper, "exceed"),
        (LaterFailer, "forward (later stage, once): outcome error"),
        (LaterFailer, "forward (later stage, threads): outcome error"),
    ],
)
def test_contract_reports_later_stage_problems(
    plugin: type[Plugin[Any, Any]], problem: str
) -> None:
    """States that can't be in a snapshot and failing stages break the contract.

    Regression test: a plugin keeping a tuple in `ctx.state` passed the
    contract check, but no app could take a snapshot for later stages.
    """
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(plugin, threads=2)
    assert any(problem in item for item in info.value.problems), info.value.problems
    later = [item for item in info.value.problems if "later stage" in item]
    assert later, info.value.problems


def test_contract_reports_other_stage_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Errors of a later stage that are no gateway errors are problems too."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("validate_outbound refused")

    monkeypatch.setattr(PluginHost, "forward_stage", fail)
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(StagePlugin, threads=1)
    assert info.value.problems == [
        "forward (later stage, once): RuntimeError: validate_outbound refused",
        "forward (later stage, threads): RuntimeError: validate_outbound refused",
    ]


class TokenOnlyFailer(Plugin[EmptyModel, EmptyModel]):
    """Fail in the request phase for callers with a token."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Fail for callers with a token.

        Args:
            request: Inbound request.
            ctx: Context.

        Raises:
            RuntimeError: The caller has a token.
        """
        if ctx.principal.token is not None:
            raise RuntimeError("fails with a token")


def test_contract_reports_first_stage_failure_of_later_stage_run() -> None:
    """A required step failing before the snapshot is a problem, not a crash.

    Regression test: `PipelineFailed` of the first stage of the later-stage
    run escaped `check_plugin_contract`.
    """
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(TokenOnlyFailer, threads=1)
    assert any(
        item.startswith("request (later stage, once): outcome error")
        for item in info.value.problems
    ), info.value.problems


class TokenOnlyForwardFailer(Plugin[EmptyModel, EmptyModel]):
    """Fail in the forward phase for callers with a token."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Fail for callers with a token.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            RuntimeError: The caller has a token.
        """
        if ctx.principal.token is not None:
            raise RuntimeError("fails with a token")


def test_contract_reports_first_stage_forward_failure_of_later_stage_run() -> None:
    """A forward hook failing only in the later-stage run's first stage counts."""
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(TokenOnlyForwardFailer, threads=1)
    assert info.value.problems == [
        "forward (later stage, once): outcome error (RuntimeError)",
        "forward (later stage, threads): outcome error (RuntimeError)",
    ]


def test_contract_names_gateway_errors_without_failed_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway errors of a stage without failed calls are named as such."""

    def fail(*args: Any, **kwargs: Any) -> None:
        raise PipelineFailed("s")

    monkeypatch.setattr(PluginHost, "forward_stage", fail)
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(StagePlugin, threads=1)
    assert info.value.problems[0].startswith("later stage, once: PipelineFailed")
