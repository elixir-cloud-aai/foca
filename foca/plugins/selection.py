"""Per-request choices of clients: pipelines and backends, via reserved tags.

Clients choose the pipeline and the backends of a request in two reserved
tags of the request's payload (TES and WES `tags`, a string map, so the
choice is spec-compliant and works with existing clients), under the
configurable prefix `plugins.tags.prefix` (default `gateway.`):

- `gateway.pipeline`: the name of a preset (`plugins.presets`), or a
  pipeline as JSON (a list of steps, cf.
  :py:class:`foca.plugins.config.StepConfig`, without `timeout`,
  `on_failure` and `if_missing_phase`);
- `gateway.backends`: a JSON object `{"type": "order" | "allow" | "forbid",
  "backends": [<backend identifiers or URLs>]}`.

All other tags under the prefix are written by the gateway only; clients
setting them get `400`, so that tags under the prefix can be trusted.
"""

import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from foca.plugins.config import AlternativeConfig, StepConfig
from foca.plugins.errors import InvalidSelection
from foca.plugins.model import Backend
from foca.utils.urls import normalize_url

PIPELINE_TAG = "pipeline"
"""Name of the tag with the client's pipeline, after the prefix."""

BACKENDS_TAG = "backends"
"""Name of the tag with the client's backend selection, after the prefix."""

MAX_BACKENDS_SIZE = 8192
"""Maximum size of the backends tag, in bytes."""

_MAX_BACKEND_ITEM_LENGTH = 2048


class ClientStepConfig(BaseModel):
    """Step of a client's pipeline: admin-only keys are not allowed.

    Args:
        id: Identifier of the step; defaults to the first plugin.
        plugin: Plugin of the short form (one alternative).
        params: Parameters of the short form.
        alternatives: Alternatives, in order.

    Attributes:
        id: Identifier of the step, if set.
        plugin: Plugin of the short form, if used.
        params: Parameters of the short form.
        alternatives: Alternatives, if not in the short form.
    """

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    plugin: str | None = None
    params: dict[str, Any] = {}
    alternatives: list[AlternativeConfig] | None = None

    def to_step(self) -> StepConfig:
        """Convert to a step configuration.

        Returns:
            Step with the admin defaults.
        """
        data: dict[str, Any] = self.model_dump(exclude_none=True)
        if self.plugin is None:
            data.pop("params", None)
        return StepConfig.model_validate(data)


class BackendSelection(BaseModel):
    """Client's choice of backends (tag `gateway.backends`).

    Args:
        type: `order`: the listed backends first, in the client's order,
            then the other candidates in the server's order; `allow`: only
            the listed backends, in the server's order; `forbid`: all but
            the listed backends, in the server's order.
        backends: Identifiers or URLs of backends.

    Attributes:
        type: Kind of selection.
        backends: Identifiers or URLs of backends.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["order", "allow", "forbid"]
    backends: list[str] = Field(min_length=1, max_length=1024)

    @field_validator("backends")
    @classmethod
    def _check_items(cls, backends: list[str]) -> list[str]:
        """Check the length of the items.

        Args:
            backends: Items.

        Returns:
            The items.

        Raises:
            ValueError: An item is empty or too long.
        """
        if any(not 0 < len(item) <= _MAX_BACKEND_ITEM_LENGTH for item in backends):
            raise ValueError(
                f"Backends are strings of 1 to {_MAX_BACKEND_ITEM_LENGTH} characters"
            )
        return backends


@dataclass(frozen=True)
class ClientSelection:
    """Choices of a client for a request, from its tags.

    Attributes:
        pipeline: Value of the pipeline tag, as sent, if any.
        backends: Backend selection, if any.
    """

    pipeline: str | None = None
    backends: BackendSelection | None = None


def parse_client_tags(
    tags: object,
    prefix: str,
    max_pipeline_size: int,
    max_backends: int,
    pipelines_enabled: bool = True,
    backends_enabled: bool = True,
) -> ClientSelection:
    """Read the client's choices from the tags of a payload.

    Args:
        tags: Tags of the payload (a string map), if any.
        prefix: Reserved prefix (`plugins.tags.prefix`).
        max_pipeline_size: Maximum size of the pipeline tag, in bytes.
        max_backends: Maximum number of backends in the backends tag.
        pipelines_enabled: Whether clients may choose pipelines.
        backends_enabled: Whether clients may choose backends.

    Returns:
        Choices; empty if there are no tags.

    Raises:
        InvalidSelection: The tags are not a mapping, a tag under the prefix
            other than the pipeline and backends tags is set
            (`reserved-tag`), a choice is disabled, or a tag value is
            invalid.
    """
    if tags is None:
        return ClientSelection()
    if not isinstance(tags, Mapping):
        raise InvalidSelection("Tags are a map of strings", slug="reserved-tag")
    pipeline_key, backends_key = f"{prefix}{PIPELINE_TAG}", f"{prefix}{BACKENDS_TAG}"
    allowed = {pipeline_key, backends_key}
    if any(str(key).startswith(prefix) and key not in allowed for key in tags):
        # name the allowed tags, never the client's key
        raise InvalidSelection(
            f"Tags under {prefix!r} other than {pipeline_key!r} and"
            f" {backends_key!r} are reserved for the gateway",
            slug="reserved-tag",
        )
    # present tags count, also with values that are no strings (e.g., null)
    has_pipeline = f"{prefix}{PIPELINE_TAG}" in tags
    has_backends = f"{prefix}{BACKENDS_TAG}" in tags
    pipeline = tags.get(f"{prefix}{PIPELINE_TAG}")
    raw = tags.get(f"{prefix}{BACKENDS_TAG}")
    if has_pipeline and not pipelines_enabled:
        raise InvalidSelection("Choosing pipelines per request is disabled")
    if has_backends and not backends_enabled:
        raise InvalidSelection(
            "Choosing backends per request is disabled", slug="invalid-backends"
        )
    if has_pipeline and (
        not isinstance(pipeline, str) or _size(pipeline) > max_pipeline_size
    ):
        raise InvalidSelection(
            f"Pipelines are UTF-8 strings of at most {max_pipeline_size} bytes"
        )
    backends = None
    if has_backends:
        backends = _parse_backends(raw, max_backends)
    return ClientSelection(pipeline=pipeline, backends=backends)


def _size(value: str) -> float:
    """Get the size of a tag value in UTF-8.

    Args:
        value: Tag value.

    Returns:
        Bytes; infinite if the value is no valid Unicode (e.g., has unpaired
        surrogates), so that it exceeds every limit.
    """
    try:
        return len(value.encode())
    except UnicodeEncodeError:
        return float("inf")


def _parse_backends(raw: object, max_backends: int) -> BackendSelection:
    """Parse the backends tag.

    Args:
        raw: Value of the tag.
        max_backends: Maximum number of backends.

    Returns:
        Backend selection.

    Raises:
        InvalidSelection: The value is not a valid selection.
    """
    if isinstance(raw, str) and _size(raw) > MAX_BACKENDS_SIZE:
        raise InvalidSelection(
            f"Backend selections are UTF-8 strings of at most {MAX_BACKENDS_SIZE}"
            " bytes",
            slug="invalid-backends",
        )
    try:
        if not isinstance(raw, str):
            raise TypeError("not a string")
        selection = BackendSelection.model_validate(json.loads(raw))
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidSelection(
            'Backends are selected as JSON {"type": "order" | "allow" | "forbid",'
            ' "backends": [...]}',
            slug="invalid-backends",
        ) from exc
    if len(selection.backends) > max_backends:
        raise InvalidSelection(
            f"At most {max_backends} backends can be selected",
            slug="invalid-backends",
        )
    return selection


class _JsonCheckError(ValueError):
    """Error of FOCA's own checks of a client's JSON; quotes no values."""


MAX_SAFE_INTEGER = 2**53 - 1
"""Largest integer that JSON numbers represent exactly (I-JSON, RFC 7493)."""

MAX_JSON_DEPTH = 32
"""Maximum nesting depth of client pipelines (arrays and objects)."""


def _reject_constant(name: str) -> None:
    """Reject the JSON extensions `NaN`, `Infinity` and `-Infinity`.

    Args:
        name: Constant.

    Raises:
        ValueError: Always (a private subclass, for FOCA's own checks); the
            message doesn't quote the constant, as for all values of clients.
    """
    raise _JsonCheckError("NaN, Infinity and -Infinity are not allowed")


def check_i_json(data: Any) -> None:
    """Check that parsed JSON is I-JSON (RFC 7493): finite, exact numbers.

    Numbers that hashes (RFC 8785) cannot represent exactly would make the
    records of different pipelines collide, or fail.

    Args:
        data: Parsed JSON.

    Raises:
        ValueError: A number is not finite, an integer is beyond
            :py:data:`MAX_SAFE_INTEGER`, a string has unpaired surrogates,
            or arrays and objects are nested more than
            :py:data:`MAX_JSON_DEPTH` levels deep.
    """
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, bool) or item is None:
            continue
        if isinstance(item, str):
            _check_string(item)
        elif isinstance(item, int):
            if abs(item) > MAX_SAFE_INTEGER:
                raise _JsonCheckError("Integers are at most 2^53 - 1")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise _JsonCheckError("Numbers must be finite")
        elif isinstance(item, dict | list):
            if depth > MAX_JSON_DEPTH:
                raise _JsonCheckError(
                    f"Nesting is at most {MAX_JSON_DEPTH} levels deep"
                )
            children: Iterable[Any]
            if isinstance(item, dict):
                for key in item:
                    _check_string(key)
                children = item.values()
            else:
                children = item
            stack.extend((child, depth + 1) for child in children)


def _check_string(value: str) -> None:
    """Check that a string is valid Unicode (no unpaired surrogates).

    Args:
        value: String.

    Raises:
        ValueError: The string has unpaired surrogates.
    """
    try:
        value.encode()
    except UnicodeEncodeError:
        raise _JsonCheckError("Strings must be valid Unicode") from None


def parse_client_pipeline(value: str, *, reasons: bool = False) -> list[StepConfig]:
    """Parse a client's pipeline given as JSON.

    Args:
        value: Value of the pipeline tag.
        reasons: Pass on the messages of the JSON parser's own errors (for example,
            on integers with too many digits), like the reasons of request
            validation (cf. `exceptions.validation_reasons`); otherwise, they
            are described by a fixed message, as they may describe the value.

    Returns:
        Steps.

    Raises:
        InvalidSelection: The value is not a valid pipeline.
    """
    try:
        data = json.loads(
            value, parse_constant=_reject_constant, object_pairs_hook=_unique_keys
        )
        if not isinstance(data, list):
            raise TypeError("not a list")
        check_i_json(data)
        steps = []
        for index, item in enumerate(data):
            try:
                steps.append(ClientStepConfig.model_validate(item).to_step())
            except ValidationError as exc:
                # Without the cause, which may quote values, in tracebacks
                raise InvalidSelection(
                    f"Invalid pipeline: {_describe_step_error(index, exc)}"
                ) from None
    except (TypeError, ValueError, RecursionError) as exc:
        detail = _first_error(exc, reasons=reasons)
        raise InvalidSelection(f"Invalid pipeline: {detail}") from None
    return steps


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, refusing duplicate keys (cf. I-JSON).

    Args:
        pairs: Keys and values, in order.

    Returns:
        Object.

    Raises:
        ValueError: A key occurs more than once.
    """
    data = dict(pairs)
    if len(data) < len(pairs):
        raise _JsonCheckError("Objects must not have duplicate keys")
    return data


def _describe_step_error(index: int, exc: ValidationError) -> str:
    """Describe the first error of a client's step by location and type.

    Like the invalid fields of requests (cf. `exceptions.validation_reasons`),
    without the message, as validators of steps quote the rejected values.

    Args:
        index: Position of the step in the pipeline, from 0.
        exc: Error of validating the step.

    Returns:
        Location in the pipeline and type of the error, e.g.,
        `0.alternatives.0.plugin (value_error)`; steps given in the short
        form are located by their keys (e.g., `0.params`), but invalid
        plugin identifiers as their one alternative.
    """
    error = exc.errors(include_url=False, include_context=False)[0]
    location = ".".join(str(part) for part in (index, *error["loc"]))
    return f"{location} ({error['type']})"


def _first_error(exc: BaseException, *, reasons: bool = False) -> str:
    """Describe a parsing error briefly, for clients.

    Args:
        exc: Error, other than of validating a step.
        reasons: Pass on the messages of the parser's own errors.

    Returns:
        Message of FOCA's checks of the JSON (which quote no values); for
        other errors of the parser (e.g., on too long integers), their
        message with `reasons`, otherwise a fixed one; or a generic message.
    """
    if isinstance(exc, json.JSONDecodeError):
        return "not a preset name or JSON"
    if isinstance(exc, _JsonCheckError) or (reasons and isinstance(exc, ValueError)):
        return str(exc)
    if isinstance(exc, ValueError):
        return "JSON cannot be parsed"
    return "a pipeline is a list of steps"


def _key(item: str) -> str:
    """Get the comparison key of a backend item: its normalized URL if valid.

    Args:
        item: Backend identifier or URL.

    Returns:
        Normalized URL, or the item as given.
    """
    try:
        return normalize_url(item)
    except ValueError:
        return item


def apply_backend_selection(
    candidates: Sequence[Backend], selection: BackendSelection
) -> tuple[list[Backend], list[str]]:
    """Apply a client's backend selection to the routed candidates.

    Items with `://` are URLs and match the candidates' (normalized) URLs
    only; other items match their identifiers only. Items that are not
    candidates (unknown, unverified, of another type, or removed by routing)
    are discarded; the server never adds backends.

    Args:
        candidates: Candidates after the `route` phase, in order.
        selection: Client's selection.

    Returns:
        Candidates after the selection, in order, and the items that matched
        no candidate.
    """
    match = _matcher(candidates)
    listed: list[Backend] = []
    discarded: list[str] = []
    for item in selection.backends:
        found = match(item)
        if found is None:
            discarded.append(item)
        elif found not in listed:
            listed.append(found)
    if selection.type == "order":
        return listed + [b for b in candidates if b not in listed], discarded
    if selection.type == "allow":
        return [b for b in candidates if b in listed], discarded
    return [b for b in candidates if b not in listed], discarded


def selects_unknown_only(known: Sequence[Backend], selection: BackendSelection) -> bool:
    """Check whether an `allow` selection names only unknown identifiers.

    Such a selection can never yield a candidate, whatever routing does, so
    the request can be refused as invalid rather than as unavailable. Only
    identifiers count: URLs may name backends of a registry that is
    unavailable for now (discovered backends have their URL as identifier),
    so a selection with a URL is never refused. `order` and `forbid` never
    empty the candidates on their own, and are never refused.

    Args:
        known: All backends that the gateway knows for the request's API
            (e.g., also ones that can't run the request).
        selection: Client's selection.

    Returns:
        Whether the selection is `allow`, has no URLs, and none of its items
        matches a known backend (as in :py:func:`apply_backend_selection`).
    """
    if selection.type != "allow" or any("://" in item for item in selection.backends):
        return False
    match = _matcher(known)
    return all(match(item) is None for item in selection.backends)


def _matcher(backends: Sequence[Backend]) -> Callable[[str], Backend | None]:
    """Build the matcher of selection items against backends.

    Items with `://` are URLs and match the backends' (normalized) URLs
    only; other items match their identifiers only; the first backend with
    an identifier or URL wins.

    Args:
        backends: Backends, in order.

    Returns:
        Function returning the backend that an item matches, if any.
    """
    ids: dict[str, Backend] = {}
    urls: dict[str, Backend] = {}
    for backend in backends:
        ids.setdefault(backend.id, backend)
        urls.setdefault(_key(backend.url), backend)

    def match(item: str) -> Backend | None:
        """Find the backend of an item.

        Args:
            item: Backend identifier or URL.

        Returns:
            The backend, if any.
        """
        return urls.get(_key(item)) if "://" in item else ids.get(item)

    return match
