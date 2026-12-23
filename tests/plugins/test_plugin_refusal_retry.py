"""Tests of retries of refused attempts without a plugin's change (#874)."""

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError

from foca.plugins import (
    Backend,
    BackendResponse,
    Context,
    InboundRequest,
    OutboundRequest,
    Plugin,
    Principal,
    StageInfo,
)
from foca.plugins.base import EmptyModel
from foca.plugins.checks import _check_route
from foca.plugins.config import PluginsConfig
from foca.plugins.engine import (
    Attempt,
    ForwardTimeout,
    NoBackendAvailable,
    PipelineRun,
    PluginHost,
)
from foca.plugins.loader import load_plugins
from foca.plugins.tags import routing_tags
from foca.plugins.testing import (
    ContractViolation,
    PluginHarness,
    check_plugin_contract,
    fake_entry_points,
    make_backend,
    make_response,
)
from tests.plugins.fakes import FAKES

BACKENDS = [
    Backend(id="a", url="https://a.example.org"),
    Backend(id="b", url="https://b.example.org"),
    Backend(id="c", url="https://c.example.org"),
]
PRINCIPAL = Principal(subject="alice")


class StepPlugin(Plugin[EmptyModel, EmptyModel]):
    """Add a step to the payload; ask for a retry without it."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Add the step, unless this is the retry.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        ctx.state["calls"] = ctx.state.get("calls", 0) + 1
        outbound.headers["X-Calls"] = str(ctx.state["calls"])
        ctx.record("retry", ctx.refusal_retry)
        if ctx.refusal_retry:
            return
        ctx.retry_on_refusal()
        outbound.payload["step"] = True


class GreedyPlugin(Plugin[EmptyModel, EmptyModel]):
    """Ask for a retry in every forward call, also in the retry."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Ask for a retry.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        outbound.headers["X-Greedy"] = str(ctx.refusal_retry)
        ctx.retry_on_refusal()


class AskThenFail(Plugin[EmptyModel, EmptyModel]):
    """Ask for a retry, then fail (a failed call leaves no trace)."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Ask for a retry and fail.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            RuntimeError: Always.
        """
        ctx.retry_on_refusal()
        raise RuntimeError("failed after asking")


class FailInRetry(Plugin[EmptyModel, EmptyModel]):
    """Ask for a retry; fail in the retry."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Ask for a retry, or fail in it.

        Args:
            outbound: Outbound request.
            ctx: Context.

        Raises:
            RuntimeError: In the retry.
        """
        if ctx.refusal_retry:
            raise RuntimeError("fails without its change")
        ctx.retry_on_refusal()


class AskElsewhere(Plugin[EmptyModel, EmptyModel]):
    """Ask for a retry outside the forward phase (wrong)."""

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        """Ask for a retry.

        Args:
            request: Inbound request.
            ctx: Context.
        """
        ctx.retry_on_refusal()

    def on_response(self, response: BackendResponse, ctx: Context) -> None:
        """Ask for a retry.

        Args:
            response: Response.
            ctx: Context.
        """
        ctx.retry_on_refusal()


class HashStep(Plugin[EmptyModel, EmptyModel]):
    """Add a step; leave it out after a refusal, also in later stages.

    As the `AddHashStep` example of the docs.
    """

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        """Add the step, unless a backend refused it.

        Args:
            outbound: Outbound request.
            ctx: Context.
        """
        if ctx.refusal_retry or ctx.state.get("without_hash_step"):
            ctx.state["without_hash_step"] = True
            ctx.record("hash_step", False)
            return
        ctx.retry_on_refusal()
        outbound.payload["hash_step"] = True
        ctx.record("hash_step", True)


PLUGINS: dict[str, type[Plugin[Any, Any]]] = {
    **FAKES,
    "test.hash-step": HashStep,
    "test.step": StepPlugin,
    "test.greedy": GreedyPlugin,
    "test.ask-then-fail": AskThenFail,
    "test.fail-in-retry": FailInRetry,
    "test.ask-elsewhere": AskElsewhere,
}


def make_host(
    pipeline: list[dict[str, Any] | str],
    defaults: dict[str, Any] | None = None,
    **kwargs: Any,
) -> PluginHost:
    """Create a host with the plugins of these tests.

    Args:
        pipeline: Default pipeline.
        defaults: `plugins.defaults`.
        kwargs: Other arguments of `PluginHost`.

    Returns:
        Host.
    """
    conf = PluginsConfig.model_validate(
        {
            "available": {name: {} for name in PLUGINS},
            "pipeline": pipeline,
            "defaults": defaults or {},
        }
    )
    plugins = load_plugins(
        conf, api="tes", find_entry_points=fake_entry_points(PLUGINS)
    )
    return PluginHost(conf, api="tes", plugins=plugins, **kwargs)


def start(host: PluginHost) -> PipelineRun:
    """Start a run of a task.

    Args:
        host: Host.

    Returns:
        Run.
    """
    return host.start(
        InboundRequest(method="POST", path="/ga4gh/tes/v1/tasks", payload={"n": 1}),
        PRINCIPAL,
        request_id="r1",
    )


def refuse_all(attempts: Iterator[Attempt], reason: str) -> list[Attempt]:
    """Report every attempt as refused.

    Args:
        attempts: Attempts of a run.
        reason: Reason code.

    Returns:
        The attempts.
    """
    seen = []
    with pytest.raises(NoBackendAvailable):
        for attempt in attempts:
            seen.append(attempt)
            attempt.failed(reason)
    return seen


def make_context(phase: str | None, refusal_retry: bool = False) -> Context:
    """Build a context by hand.

    Args:
        phase: Phase.
        refusal_retry: Whether the call is in the retry.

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
        phase=phase,
        refusal_retry=refusal_retry,
    )


def test_context_retry_on_refusal() -> None:
    """Only forward hooks may ask for a retry; the flag is read-only."""
    ctx = make_context("forward")
    assert ctx.refusal_retry is False
    assert ctx._retry_requested is False
    ctx.retry_on_refusal()
    ctx.retry_on_refusal()  # idempotent
    assert ctx._retry_requested is True
    assert make_context("forward", refusal_retry=True).refusal_retry is True
    for phase in ("request", "route", "response", None):
        with pytest.raises(RuntimeError, match="forward"):
            make_context(phase).retry_on_refusal()
    with pytest.raises(AttributeError):
        setattr(ctx, "refusal_retry", True)  # read-only property


def test_refused_attempt_retried_once() -> None:
    """A refused attempt is retried at the same backend without the change."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = run.attempts(BACKENDS[:2])
    first = next(attempts)
    assert (first.backend.id, first.number, first.retry_of) == ("a", 1, None)
    assert first.outbound.payload == {"n": 1, "step": True}
    first.failed("http_413")
    retry = next(attempts)
    assert (retry.backend.id, retry.number, retry.retry_of) == ("a", 2, 1)
    assert retry.outbound.payload == {"n": 1}
    retry.failed("http_413")  # a retry is never retried
    third = next(attempts)
    assert (third.backend.id, third.number, third.retry_of) == ("b", 3, None)
    assert third.outbound.payload == {"n": 1, "step": True}
    response = third.succeeded(BackendResponse(status=200), remote_id="t1")
    assert response.status == 200
    with pytest.raises(StopIteration):
        next(attempts)
    records = [
        (r.number, r.backend, r.outcome, r.reason, r.retry_of)
        for r in run.attempt_records
    ]
    assert records == [
        (1, "a", "not_accepted", "http_413", None),
        (2, "a", "not_accepted", "http_413", 1),
        (3, "b", "accepted", None, None),
    ]
    forwards = [
        (e.attempt, e.annotations) for e in run.executions if e.phase == "forward"
    ]
    assert forwards == [
        (1, {"retry": False}),
        (2, {"retry": True}),
        (3, {"retry": False}),
    ]
    provenance = run.provenance()
    assert [a["retry_of"] for a in provenance["attempts"]] == [None, 1, None]
    route = json.loads(routing_tags(run)["gateway.route"])
    assert [entry.get("retry_of") for entry in route] == [None, 1, None]
    host.close()


def test_retry_gets_state_before_refused_attempt() -> None:
    """The retry's hooks get the state from before the refused attempt."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_400")
    assert [a.outbound.headers["X-Calls"] for a in attempts] == ["1", "1", "2", "2"]
    assert [a.retry_of for a in attempts] == [None, 1, None, 3]
    host.close()


def test_no_retry_without_request() -> None:
    """Attempts of plugins that did not ask are not retried."""
    host = make_host([{"plugin": "test.header", "params": {"key": "X-H"}}])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_413")
    assert [a.backend.id for a in attempts] == ["a", "b"]
    assert all(r.retry_of is None for r in run.attempt_records)
    host.close()


def test_no_retry_for_failed_call() -> None:
    """A request of a call that then failed leaves no trace."""
    host = make_host(
        [
            {
                "id": "s",
                "alternatives": [
                    {"plugin": "test.ask-then-fail"},
                    {"plugin": "test.header", "params": {"key": "X-H"}},
                ],
            }
        ]
    )
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_413")
    assert [a.backend.id for a in attempts] == ["a", "b"]
    host.close()


@pytest.mark.parametrize(
    "reason", ["http_401", "http_403", "http_503", "connect_error"]
)
def test_no_retry_for_other_reasons(reason: str) -> None:
    """Refusals that a retry would not change are not retried."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), reason)
    assert [a.backend.id for a in attempts] == ["a", "b"]
    host.close()


def test_reasons_configurable() -> None:
    """`refusal_retry_reasons` sets the reasons; `[]` turns retries off."""
    host = make_host(["test.step"], defaults={"refusal_retry_reasons": []})
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_413")
    assert [a.backend.id for a in attempts] == ["a", "b"]
    host.close()
    host = make_host(["test.step"], defaults={"refusal_retry_reasons": ["http_409"]})
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:1]), "http_409")
    assert [(a.backend.id, a.retry_of) for a in attempts] == [("a", None), ("a", 1)]
    host.close()


@pytest.mark.parametrize("reasons", [["HTTP_413"], [""], ["a" * 65], "http_413"])
def test_reasons_validated(reasons: Any) -> None:
    """Reason codes in the setting are validated."""
    with pytest.raises(ValidationError):
        PluginsConfig.model_validate({"defaults": {"refusal_retry_reasons": reasons}})
    default = PluginsConfig.model_validate({}).defaults.refusal_retry_reasons
    assert default == ["http_400", "http_413", "http_422"]


def test_no_retry_after_unknown_or_success() -> None:
    """Unknown outcomes and successes end the loop without a retry."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = run.attempts(BACKENDS)
    next(attempts).unknown("http_413")
    with pytest.raises(StopIteration):
        next(attempts)
    assert run.final_reason == "outcome_unknown"
    assert len(run.attempt_records) == 1
    run = start(host)
    attempts = run.attempts(BACKENDS)
    next(attempts).succeeded(BackendResponse(status=200))
    with pytest.raises(StopIteration):
        next(attempts)
    assert len(run.attempt_records) == 1
    host.close()


def test_retry_not_retried() -> None:
    """A retry is never retried, even if a plugin asks again."""
    host = make_host(["test.greedy"])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_413")
    assert [(a.backend.id, a.retry_of) for a in attempts] == [
        ("a", None),
        ("a", 1),
        ("b", None),
        ("b", 3),
    ]
    assert [a.outbound.headers["X-Greedy"] for a in attempts] == [
        "False",
        "True",
    ] * 2
    host.close()


def test_one_retry_per_backend() -> None:
    """A backend listed twice gets one retry per request, not one per listing."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = refuse_all(run.attempts([BACKENDS[0], BACKENDS[0]]), "http_413")
    assert [(a.backend.id, a.retry_of) for a in attempts] == [
        ("a", None),
        ("a", 1),
        ("a", None),
    ]
    host.close()


def test_unreported_retry() -> None:
    """The outcome of a retry must be reported, too."""
    host = make_host(["test.step"])
    run = start(host)
    attempts = run.attempts(BACKENDS[:1])
    next(attempts).failed("http_413")
    next(attempts)
    with pytest.raises(RuntimeError, match="Report"):
        next(attempts)
    host.close()


def test_budget_shared() -> None:
    """The retry shares the forwarding budget; none after it ends."""
    host = make_host(["test.step"], defaults={"forward_timeout": 0.05})
    run = start(host)
    attempts = run.attempts(BACKENDS[:1])
    attempt = next(attempts)
    time.sleep(0.06)
    attempt.failed("http_413")
    with pytest.raises(ForwardTimeout):
        next(attempts)
    assert len(run.attempt_records) == 1
    assert run.final_reason == "forward_timeout"
    host.close()
    host = make_host(["test.step"])  # within the budget, the retry has its rest
    run = start(host)
    attempts = run.attempts(BACKENDS[:1])
    first = next(attempts)
    first.failed("http_413")
    budget = first.remaining()
    retry = next(attempts)
    assert retry.retry_of == 1
    assert retry.remaining() <= budget
    host.close()


def test_failing_retry_recorded() -> None:
    """A retry whose forward step fails is recorded; the loop moves on."""
    host = make_host(["test.fail-in-retry"])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_422")
    assert [a.backend.id for a in attempts] == ["a", "b"]
    records = [(r.backend, r.reason, r.retry_of) for r in run.attempt_records]
    assert records == [
        ("a", "http_422", None),
        ("a", "forward_plugin_failed", 1),
        ("b", "http_422", None),
        ("b", "forward_plugin_failed", 3),
    ]
    host.close()


def test_invalid_retry_recorded() -> None:
    """A retry whose outbound request is invalid is recorded; the loop moves on."""

    def validate(outbound: OutboundRequest) -> None:
        if "step" not in outbound.payload:
            raise ValueError("needs the step")

    host = make_host(["test.step"], validate_outbound=validate)
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:2]), "http_413")
    assert [a.backend.id for a in attempts] == ["a", "b"]
    records = [(r.backend, r.reason, r.retry_of) for r in run.attempt_records]
    assert records == [
        ("a", "http_413", None),
        ("a", "invalid_outbound", 1),
        ("b", "http_413", None),
        ("b", "invalid_outbound", 3),
    ]
    host.close()


def test_several_plugins_one_retry() -> None:
    """Several plugins asking get one retry, in which both leave out changes."""
    host = make_host(["test.step", "test.greedy"])
    run = start(host)
    attempts = refuse_all(run.attempts(BACKENDS[:1]), "http_413")
    assert [a.retry_of for a in attempts] == [None, 1]
    assert attempts[1].outbound.payload == {"n": 1}
    assert attempts[1].outbound.headers["X-Greedy"] == "True"
    host.close()


def test_retry_needs_no_route_duplicates() -> None:
    """Route output still lists each backend once; the retry needs no duplicate."""
    with pytest.raises(ValueError, match="twice"):
        _check_route([BACKENDS[0], BACKENDS[0]], BACKENDS)
    host = make_host(["test.step", "test.reverse"])
    run = start(host)
    routed = run.route(BACKENDS)
    assert run.candidates_out == ["c", "b", "a"]
    attempts = run.attempts(routed)
    next(attempts).failed("http_413")
    retry = next(attempts)
    assert (retry.backend.id, retry.retry_of) == ("c", 1)
    retry.succeeded(BackendResponse(status=200))
    assert run.candidates_out == ["c", "b", "a"]
    host.close()


def test_retry_outside_forward_fails_call() -> None:
    """Asking outside the forward phase is an error of the call."""
    host = make_host([{"plugin": "test.ask-elsewhere", "on_failure": "skip"}])
    run = start(host)
    run.request()
    next(run.attempts(BACKENDS[:1])).succeeded(BackendResponse(status=200))
    assert [(e.phase, e.outcome) for e in run.executions] == [
        ("request", "error"),
        ("request", "skipped"),
        ("response", "error"),
        ("response", "skipped"),
    ]
    host.close()


def test_harness_yields_retry() -> None:
    """The test kit runs refused attempts with their retry."""
    with PluginHarness(StepPlugin) as harness:
        outbounds = harness.run_refused()
        assert [o.payload.get("step") for o in outbounds] == [True, None]
        assert [r.retry_of for r in harness.run.attempt_records] == [None, 1]  # type: ignore[union-attr]
        assert len(harness.run_refused("http_503")) == 1
        retried = harness.run_forward(refusal_retry=True)
        assert retried is not None
        assert "step" not in retried.payload
        assert harness.executions[-1].annotations == {"retry": True}
    with PluginHarness(FailInRetry) as harness:
        assert len(harness.run_refused(backend=make_backend("x"))) == 1
        assert harness.run_forward(refusal_retry=True) is None


def test_contract_calls_retry() -> None:
    """The contract check calls forward hooks in a retry once."""
    check_plugin_contract(StepPlugin, threads=2)
    with pytest.raises(ContractViolation) as info:
        check_plugin_contract(FailInRetry, threads=1)
    assert any(
        "forward (refusal retry, once): outcome error" in item
        for item in info.value.problems
    ), info.value.problems


@pytest.mark.parametrize("refused", [True, False])
def test_refusal_retry_then_later_stage(refused: bool) -> None:
    """Later stages keep leaving out a change that the backend refused.

    Regression test: hooks written as the docs' example re-added the
    refused change in every later stage, as `ctx.refusal_retry` is false
    there; a flag in `ctx.state` reaches later stages through the snapshot.
    """
    host = make_host(["test.hash-step"])
    run = start(host)
    run.task_id = "task-1"
    attempts = run.attempts(BACKENDS[:1])
    first = next(attempts)
    assert first.outbound.payload == {"n": 1, "hash_step": True}
    if refused:
        first.failed("http_413")
        accepted = next(attempts)
        assert accepted.retry_of == 1
        assert accepted.outbound.payload == {"n": 1}
    else:
        accepted = first
    accepted.succeeded(make_response(), remote_id="remote-1")
    snapshot = run.forward_snapshot()
    stage = host.forward_stage(
        snapshot, BACKENDS[0], {"n": 2}, StageInfo(name="normal", number=1)
    )
    assert stage.payload == ({"n": 2} if refused else {"n": 2, "hash_step": True})
