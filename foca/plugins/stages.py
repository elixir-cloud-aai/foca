"""Snapshots of the `forward` phase, for later stages of a resource.

Some apps send a resource to its backend in several stages, for example, a task
again, changed, after its first stage finished. The `forward` phase then
runs for each later stage, long after the request, in another process and
without the caller's token: :py:meth:`foca.plugins.PipelineRun.forward_snapshot`
takes what it needs once a backend accepted the first stage, the app stores
it with the resource, and
:py:meth:`foca.plugins.PluginHost.forward_stage_result` (or
:py:meth:`foca.plugins.PluginHost.forward_stage`) runs the phase from it.

Snapshots are JSON data. They hold the resolved pipeline, the caller without
token or claims, each plugin's state (`ctx.state`) after the accepted
attempt's `forward` phase, and the identifiers and the method, path and
`Via` header of the request; never the payload, query or other headers.
"""

import json
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from foca.plugins.model import Principal
from foca.plugins.records import ResolvedPipeline
from foca.plugins.selection import check_i_json

SNAPSHOT_VERSION: Final = 1
"""Version of the snapshot format."""

MAX_SNAPSHOT_STATES_SIZE: Final = 64 * 1024
"""Maximum size of the plugins' states of a snapshot, as compact JSON, in
bytes."""

StepOrigin = Literal["pipeline", "prepend", "append", "preset", "client"]
"""Where a step of a snapshot's pipeline comes from: the admin's default
pipeline (`pipeline`), the admin's frame of chosen pipelines (`prepend`,
`append`), a preset (`preset`) or the client's own steps (`client`)."""

SOURCE_ORIGINS: Final[dict[str, frozenset[str]]] = {
    "default": frozenset({"pipeline"}),
    "preset": frozenset({"prepend", "preset", "append"}),
    "client": frozenset({"prepend", "client", "append"}),
}
"""Origins of the steps that each source of a pipeline may have."""


class _Model(BaseModel):
    """Base of the snapshot models: unknown fields are refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class SnapshotAlternative(_Model):
    """Alternative of a step of a snapshot's pipeline.

    Attributes:
        plugin: Identifier of the plugin.
        params: Parameters, as JSON data (with defaults).
    """

    plugin: str
    params: dict[str, Any]


class SnapshotStep(_Model):
    """Step of a snapshot's pipeline, as in the provenance record.

    Attributes:
        id: Identifier of the step.
        origin: Where the step comes from (cf. :py:data:`StepOrigin`).
        alternatives: Alternatives, in order.
        timeout: Seconds per alternative and call.
        on_failure: What happens when all alternatives failed.
    """

    id: str
    origin: StepOrigin
    alternatives: list[SnapshotAlternative]
    timeout: float = Field(gt=0)
    on_failure: Literal["fail", "skip"]


class SnapshotPipeline(_Model):
    """Resolved pipeline of a snapshot.

    Attributes:
        source: `default`, `preset` or `client`.
        preset: Name of the preset, if any.
        steps: Steps, in order.
    """

    source: Literal["default", "preset", "client"]
    preset: str | None
    steps: list[SnapshotStep]

    @model_validator(mode="after")
    def _check_origins(self) -> "SnapshotPipeline":
        """Check that the steps' origins fit the source of the pipeline.

        The default pipeline has the admin's steps only; a preset or a
        client's pipeline has its own steps and the admin's frame. Later
        stages check roles and `client_selectable` by origin, so a stored
        snapshot with steps of another origin is refused (fail closed).

        Returns:
            The model.

        Raises:
            ValueError: A step's origin does not fit the source.
        """
        allowed = SOURCE_ORIGINS[self.source]
        for step in self.steps:
            if step.origin not in allowed:
                raise ValueError(
                    f"Step {step.id!r} has origin {step.origin!r}, which a"
                    f" pipeline of source {self.source!r} can't have"
                )
        return self

    @classmethod
    def from_pipeline(cls, pipeline: ResolvedPipeline) -> "SnapshotPipeline":
        """Describe a resolved pipeline.

        Args:
            pipeline: Resolved pipeline.

        Returns:
            Snapshot of the pipeline (cf.
            :py:meth:`foca.plugins.records.ResolvedPipeline.describe`).
        """
        return cls.model_validate(
            {
                "source": pipeline.source,
                "preset": pipeline.preset,
                "steps": pipeline.describe(),
            }
        )


class SnapshotPrincipal(_Model):
    """Caller of a snapshot, without token and claims.

    A :py:class:`foca.plugins.Principal` as plugins see it in later stages.

    Attributes:
        subject: Identity of the caller, if identified.
        subject_type: `user` or `client`; `None` without subject.
        acting_for: User that a service client acts for, if any.
        issuer: Issuer of the caller's token, if known.
        groups: Roles of the caller, as access control applied them.
    """

    subject: str | None
    subject_type: Literal["user", "client"] | None
    acting_for: str | None
    issuer: str | None
    groups: list[str]

    @model_validator(mode="after")
    def _check_subject(self) -> "SnapshotPrincipal":
        """Check that a subject type comes with a subject.

        Returns:
            The model.

        Raises:
            ValueError: A subject type is given without a subject.
        """
        if self.subject is None and self.subject_type is not None:
            raise ValueError("A subject type needs a subject")
        return self

    @classmethod
    def from_principal(cls, principal: Principal) -> "SnapshotPrincipal":
        """Describe a caller without token and claims.

        Args:
            principal: Caller.

        Returns:
            Snapshot of the caller.
        """
        return cls(
            subject=principal.subject,
            subject_type=principal.subject_type,
            acting_for=principal.acting_for,
            issuer=principal.issuer,
            groups=list(principal.groups),
        )

    def to_principal(self) -> Principal:
        """Get the caller as plugins see it in later stages.

        Returns:
            Caller without claims and token.
        """
        return Principal(
            subject=self.subject,
            subject_type=self.subject_type,
            acting_for=self.acting_for,
            issuer=self.issuer,
            groups=tuple(self.groups),
        )


class ForwardSnapshot(_Model):
    """What the `forward` phase of a later stage needs, as JSON data.

    Taken by :py:meth:`foca.plugins.PipelineRun.forward_snapshot`, used by
    :py:meth:`foca.plugins.PluginHost.forward_stage_result` (or
    :py:meth:`foca.plugins.PluginHost.forward_stage`). Store it with
    `model_dump(mode="json")` and read it with `model_validate()`; it holds
    no token or claims of the caller, but it does hold its identity and the
    plugins' states, so apps keep it from other users (for example, from the owner
    of the task, too).

    Attributes:
        version: Version of the snapshot format.
        request_id: Identifier of the request, for logs.
        task_id: Identifier of the gateway's resource, if set.
        method: HTTP method of the request.
        path: Path of the request, below the root path of the app.
        via: `Via` header of the request, if any.
        pipeline: Resolved pipeline.
        principal: Caller, without token and claims.
        states: State of each plugin (`ctx.state`) after the accepted
            attempt's `forward` phase, by plugin identifier.
    """

    version: Literal[1] = SNAPSHOT_VERSION  # change both together
    request_id: str | None
    task_id: str | None
    method: str
    path: str
    via: str | None
    pipeline: SnapshotPipeline
    principal: SnapshotPrincipal
    states: dict[str, dict[str, Any]]

    @model_validator(mode="after")
    def _check_states_size(self) -> "ForwardSnapshot":
        """Check the size of the states, e.g., of a stored snapshot.

        Returns:
            The model.

        Raises:
            ValueError: The states exceed `MAX_SNAPSHOT_STATES_SIZE` bytes.
        """
        size = len(json.dumps(self.states, separators=(",", ":")).encode())
        if size > MAX_SNAPSHOT_STATES_SIZE:
            raise ValueError(
                f"States of the plugins exceed {MAX_SNAPSHOT_STATES_SIZE} bytes"
            )
        return self


def json_state(plugin_id: str, state: dict[str, Any], token: str | None) -> Any:
    """Copy a plugin's state as JSON data, for a snapshot.

    Args:
        plugin_id: Identifier of the plugin, for messages.
        state: State.
        token: The caller's token, if any, which the state must not hold.

    Returns:
        Independent copy of the state.

    Raises:
        ValueError: The state is no I-JSON object (e.g., it holds tuples,
            sets, other objects or keys that are no strings, which would
            change on restore), or it holds the caller's token.
    """
    invalid = f"State of plugin {plugin_id} is no JSON data"
    try:
        # fails for cycles and objects that are no JSON data, before
        # `_strict_types` walks the state
        text = json.dumps(state, allow_nan=False, separators=(",", ":"))
        copied = json.loads(text)
        check_i_json(copied)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(invalid) from None
    if not _strict_types(state):  # e.g., tuples or keys that are no strings
        raise ValueError(invalid)
    if token and token in text:
        # names the plugin, never the token
        raise ValueError(f"State of plugin {plugin_id} holds the caller's token")
    return copied


def _strict_types(value: Any) -> bool:
    """Check that data has JSON types only, so that it is restored as it is.

    Args:
        value: Data.

    Returns:
        Whether objects are `dict`s with `str` keys, arrays `list`s, and
        scalars strings, numbers, booleans or `None`.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if type(item) is dict:
            if not all(type(key) is str for key in item):
                return False
            stack.extend(item.values())
        elif type(item) is list:
            stack.extend(item)
        elif type(item) not in (str, int, float, bool, type(None)):
            return False
    return True
