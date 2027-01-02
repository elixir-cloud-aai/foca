"""Engine that runs the plugin pipelines of gateway requests.

Apps create one :py:class:`PluginHost` per process, at startup, and one
:py:class:`PipelineRun` per gateway request (for example, `POST /tasks`), after
authentication, validation, access control and their own sanitation:

```python
host = PluginHost.from_config(get_config(), api="tes", validate=check_task)

run = host.start(inbound, principal)          # for example, from foca.plugins.adapter
inbound = run.request()                       # phase `request`
candidates = run.route(backends)              # phase `route`
for attempt in run.attempts(candidates):      # phase `forward`, per backend
    try:
        result = send(attempt.outbound, timeout=attempt.remaining())
    except NotAccepted as exc:                # not accepted: next backend;
        attempt.report(exc)                   # OutcomeUnknown (a subclass):
        continue                              # stop, without raising
    response = attempt.succeeded(result, remote_id=result.payload["id"])
    break
if run.final_reason == "outcome_unknown":     # a backend may have it
    ...
record = run.provenance()                     # for example, with ProvenanceStore
```

Semantics:

- Each alternative of a step works on a copy of its input, which is kept
  only if the alternative succeeds; otherwise the next alternative runs on
  the unchanged input.
- `NotApplicable`, other exceptions, timeouts and invalid output (for example, a
  payload that the app's `validate` rejects) make the engine try the next
  alternative; `Rejected` stops the request at once.
- When all alternatives of a step failed, the request fails
  (:py:class:`PipelineFailed`, `500`), unless the step has
  `on_failure: skip`. In the `forward` phase, the attempt fails instead and
  the next backend is tried; in the `response` phase, the step is skipped,
  as the backend accepted the request already.
- Hooks run in a bounded thread pool and are abandoned at their deadline;
  as they work on copies, abandoned hooks cannot change the request.
- Outbound requests carry a `Via` header with the gateway's name, and
  inbound requests that already passed this gateway are refused
  (:py:class:`LoopDetected`); backends at or below the gateway's own public
  URL are never candidates.
"""

import copy
import json
import logging
import os
import re
import time
import uuid
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from packaging.utils import canonicalize_name
from pydantic import ValidationError
from pymongo.errors import OperationFailure, PyMongoError

from foca.plugins.base import (
    API_VERSION,
    InvalidParams,
    NotApplicable,
    PluginError,
    Rejected,
)
from foca.plugins.checks import (
    _check_forward,
    _check_response,
    _check_route,
    _via_names,
    default_outbound,
)
from foca.plugins.config import (
    BUILTIN_PLUGINS,
    DEFAULT_ROUTER,
    GATEWAY_ID_PATTERN,
    PRESET_PATTERN,
    STORE_KEY_SECRET_ENV,
    PluginsConfig,
    StepConfig,
    check_pipeline,
)
from foca.plugins.context import Context
from foca.plugins.errors import (
    ForwardTimeout,
    GatewayError,
    InvalidSelection,
    InvalidVia,
    LoopDetected,
    NoBackendAvailable,
    PipelineFailed,
    PipelineRejected,
)
from foca.plugins.executor import _Executor
from foca.plugins.loader import (
    LoadedPlugin,
    check_legacy_keys,
    close_plugins,
    load_plugins,
)
from foca.plugins.model import (
    Backend,
    BackendResponse,
    FrozenMapping,
    Headers,
    InboundRequest,
    OutboundRequest,
    Principal,
    StageInfo,
)
from foca.plugins.outcomes import (
    _REASON,
    NotAccepted,
    OutcomeUnknown,
    _AppError,
    _DeadlineExceededError,
    _InvalidOutputError,
    _NoEnabledPluginError,
    _StepFailedError,
    describe_error,
    sanitize_error,
)
from foca.plugins.provenance import (
    MAX_RUN_CHANGES_SIZE,
    build_key,
    clean_url,
    content_hash,
    describe_changes,
    limit_record,
)
from foca.plugins.records import (
    AttemptOutcome,
    AttemptRecord,
    Execution,
    ResolvedAlternative,
    ResolvedPipeline,
    ResolvedStep,
    _foca_version,
    _utc_now,
)
from foca.plugins.selection import (
    ClientSelection,
    apply_backend_selection,
    parse_client_pipeline,
    parse_client_tags,
    selects_unknown_only,
)
from foca.plugins.stages import (
    MAX_SNAPSHOT_STATES_SIZE,
    ForwardSnapshot,
    SnapshotPipeline,
    SnapshotPrincipal,
    SnapshotStep,
    json_state,
)
from foca.plugins.store import (
    STORE_COLLECTION,
    MemoryStoreBackend,
    MongoStoreBackend,
    Store,
    StoreBackend,
    StoreMode,
    StoreSettings,
)
from foca.plugins.tags import check_reserved_tags
from foca.plugins.wes import check_run_request
from foca.utils.http import GuardedClient
from foca.utils.misc import describe_validation_error

# Imported for type checking only: the config models import this module
if TYPE_CHECKING:
    from foca.models.config import MongoConfig

logger = logging.getLogger(__name__)

_STORE_SETUP_TIMEOUT: Final = 10.0
"""Seconds that capping the expiry of the store's entries may take at
startup, for all namespaces."""

_PERMANENT_STORE_ERRORS: Final = frozenset({13, 18, 85, 86})
"""MongoDB error codes of the store's setup that last until the operator
acts: `Unauthorized`, `AuthenticationFailed`, `IndexOptionsConflict` and
`IndexKeySpecsConflict`."""


def _store_setup_log(exc: PyMongoError) -> tuple[int, str]:
    """Get how to log an error of the store's setup at startup.

    Args:
        exc: Error.

    Returns:
        Log level (`ERROR` for errors in `_PERMANENT_STORE_ERRORS`, else
        `WARNING`) and the cause: the error type, with the code for errors
        of the server, and the server message for permanent errors only;
        other messages are left out, as they may name hosts (e.g., of
        shards; the messages of the permanent errors don't).
    """
    if not isinstance(exc, OperationFailure):
        return logging.WARNING, type(exc).__name__
    cause = f"{type(exc).__name__}, code {exc.code}"
    if exc.code not in _PERMANENT_STORE_ERRORS:
        return logging.WARNING, cause
    message = (exc.details or {}).get("errmsg", str(exc))
    return logging.ERROR, f"{cause}: {message}"


MAX_VIA_LENGTH = 1024
"""Maximum length of outbound `Via` headers (the inbound header plus this
gateway's entry), in characters."""

PAYLOAD_TAG_APIS = frozenset({"tes", "wes"})
"""APIs whose payloads have the request's tags as `tags`: TES tasks, and WES
runs as plugins see them (cf. :py:mod:`foca.plugins.wes`)."""

_GATEWAY_ID = re.compile(GATEWAY_ID_PATTERN)


def _default_gateway_id(public_url: str | None) -> str | None:
    """Derive the name of the gateway in `Via` headers from its public URL.

    Args:
        public_url: Public URL of the app, if known.

    Returns:
        Host (IPv6 addresses in brackets) and port (if any) of the URL,
        lowercase, without user information; `None` if there is no URL, or
        the result does not match the pattern of `plugins.gateway_id`.
    """
    if not public_url:
        return None
    try:
        parts = urlsplit(public_url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    name = f"{host}:{port}" if port is not None else host
    return name if _GATEWAY_ID.fullmatch(name) else None


def _store_namespace(plugin: LoadedPlugin) -> str:
    """Get the namespace of a plugin's store entries.

    Args:
        plugin: Loaded plugin.

    Returns:
        `foca` for built-in plugins; otherwise the normalized name of the
        plugin's distribution (PEP 503), shared by all plugins of the
        distribution; without known distribution (for example, in tests),
        `plugin:` and the plugin identifier, which no distribution name
        can be.
    """
    if plugin.id in BUILTIN_PLUGINS:
        return "foca"
    if plugin.distribution:
        return canonicalize_name(plugin.distribution)
    return f"plugin:{plugin.id}"


def _store_settings(
    plugins: Mapping[str, LoadedPlugin],
    conf: PluginsConfig,
    backend: StoreBackend,
) -> dict[str, StoreSettings]:
    """Get the store settings of the loaded plugins.

    Args:
        plugins: Loaded plugins, by identifier.
        conf: Plugin configuration.
        backend: Backend of the stores.

    Returns:
        Settings, by plugin identifier. Plugins whose store is turned off
        share one memory backend.
    """
    memory = MemoryStoreBackend()
    secret = conf.defaults.store.key_secret
    key_secret = (secret.get_secret_value() if secret else "") or os.environ.get(
        STORE_KEY_SECRET_ENV
    )
    key_secret_bytes = key_secret.encode() if key_secret else None
    settings = {}
    for plugin_id, plugin in plugins.items():
        effective = plugin.available.store.apply(conf.defaults.store)
        mode: StoreMode
        plugin_backend: StoreBackend
        if not effective.enabled:
            mode, plugin_backend = "off", memory
        else:
            mode = "shared" if backend.shared else "local"
            plugin_backend = backend
        settings[plugin_id] = StoreSettings(
            namespace=_store_namespace(plugin),
            mode=mode,
            backend=plugin_backend,
            max_entry_size=effective.max_entry_size,
            max_ttl=effective.max_ttl,
            key_secret=key_secret_bytes,
            max_namespace_size=effective.max_namespace_size,
        )
    modes: dict[str, set[str]] = {}
    for item in settings.values():
        modes.setdefault(item.namespace, set()).add(item.mode)
    for namespace, found in modes.items():
        if len(found) > 1:
            logger.warning(
                "Plugins of namespace %s keep their store entries apart (%s):"
                " turn the store on or off for all plugins of a distribution",
                namespace,
                ", ".join(sorted(found)),
            )
    return settings


def _added_databases(config: Any) -> set[str]:
    """Get the databases that FOCA added to `db.dbs`, not the app.

    Args:
        config: FOCA configuration (:py:class:`foca.models.config.Config`).

    Returns:
        Names of the databases: the policy database of access control, if
        its registration added it (cf.
        :py:attr:`foca.models.config.AccessControlConfig.added_database`).
    """
    security = getattr(config, "security", None)
    access_control = getattr(security, "access_control", None)
    added = getattr(access_control, "added_database", None)
    return {added} if isinstance(added, str) else set()


def _mongo_store_backend(
    db: "MongoConfig | None", skip: Collection[str] = ()
) -> MongoStoreBackend | None:
    """Get the store backend of the app's database, if any.

    Args:
        db: `db` section of the FOCA configuration
            (:py:class:`foca.models.config.MongoConfig`), if any.
        skip: Databases of `db.dbs` that are not the app's own (cf.
            `_added_databases()`).

    Returns:
        Backend with the collection `STORE_COLLECTION` of the first
        database of `db.dbs` that is not skipped; `None` if there is none.
    """
    # imported here: the config models import the plugin modules
    from foca.database.register_mongodb import (  # noqa: PLC0415
        get_mongo_client,
        get_mongo_db_name,
    )

    if db is None or not db.dbs:
        return None
    own = [(name, conf) for name, conf in db.dbs.items() if name not in skip]
    if not own:
        return None
    name, db_conf = own[0]
    database = db_conf.client
    if database is None:  # not registered (yet), e.g., in tests
        database = get_mongo_client(db)[get_mongo_db_name(name)]
    return MongoStoreBackend(database[STORE_COLLECTION])


def _dropped(step: str, plugin: str, reason: str) -> dict[str, str]:
    """Describe an alternative left out of a later stage.

    Args:
        step: Identifier of the step.
        plugin: Identifier of the alternative's plugin.
        reason: Why it was left out.

    Returns:
        Record for the stage's provenance.
    """
    return {"step": step, "plugin": plugin, "reason": reason}


def _snapshot_hash(snapshot: ForwardSnapshot) -> str | None:
    """Hash the resolved pipeline of a snapshot, as provenance does.

    Args:
        snapshot: Snapshot.

    Returns:
        Hash of the steps as JSON data (equal to `resolved_hash` of the
        request's record); `None` if they are no I-JSON.
    """
    try:
        return content_hash(
            [step.model_dump(mode="json") for step in snapshot.pipeline.steps]
        )
    except (TypeError, ValueError, ArithmeticError, RecursionError):
        return None


class _Default(Enum):
    """Sentinels of default arguments."""

    FROM_PAYLOAD = "from_payload"


_FROM_PAYLOAD: Final = _Default.FROM_PAYLOAD
"""Default of `PluginHost.start(tags=...)`: the tags of the payload (TES)."""


def _has_role(roles: Sequence[str], principal: Principal) -> bool:
    """Check whether a caller has one of some roles.

    Args:
        roles: Roles; any caller has them if empty.
        principal: Authenticated caller.

    Returns:
        Whether the roles are empty or the caller is in one of them.
    """
    return not roles or bool(set(roles) & set(principal.groups))


def _is_default_route_step(step: ResolvedStep) -> bool:
    """Check whether a step is the default route step without params.

    Args:
        step: Resolved step.

    Returns:
        Whether all alternatives are the default router with default params.
    """
    return all(
        alternative.plugin == DEFAULT_ROUTER
        and not alternative.params.model_dump(exclude_defaults=True)
        for alternative in step.alternatives
    )


def _has_step(steps: Sequence[ResolvedStep], step: ResolvedStep) -> bool:
    """Check whether steps have a step with the same effect as another.

    Args:
        steps: Resolved steps.
        step: Resolved step.

    Returns:
        Whether a step has the same alternatives (plugins and params),
        `on_failure` and `timeout` (identifiers may differ).
    """
    return any(
        kept.alternatives == step.alternatives
        and kept.on_failure == step.on_failure
        and kept.timeout == step.timeout
        for kept in steps
    )


def _is_authenticated(principal: Principal) -> bool:
    """Check whether a caller is authenticated.

    Args:
        principal: Caller.

    Returns:
        Whether a token with the caller's identity was validated (i.e.,
        the caller has a subject); only such callers may choose pipelines
        and backends per request.
    """
    return principal.subject is not None


class PluginHost:
    """Plugins of a process, and the factory of pipeline runs.

    Attributes:
        conf: Plugin configuration.
        api: API of the app, for example, `tes`.
        plugins: Loaded plugins, by identifier.
        public_url: Public URL of the gateway, normalized, if known.
        gateway_id: Name of the gateway in `Via` headers, if known.
        app_info: Name and version of the app, for provenance.
        default_pipeline: Resolved default pipeline.
        presets: Resolved presets, by name; presets that need a disabled
            plugin are left out.
        validation_reasons: Whether clients get the messages of the JSON
            parser's own errors on their pipelines.
    """

    def __init__(
        self,
        conf: PluginsConfig,
        *,
        api: str,
        validate: Callable[[Any], None] | None = None,
        sanitize: Callable[[Any], Any] | None = None,
        validate_outbound: Callable[[OutboundRequest], None] | None = None,
        public_url: str | None = None,
        plugins: Mapping[str, LoadedPlugin] | None = None,
        app_info: Mapping[str, str] | None = None,
        http_client: Callable[..., GuardedClient] = GuardedClient,
        store_backend: StoreBackend | None = None,
        validation_reasons: bool = False,
    ) -> None:
        """Load the plugins and resolve the default pipeline.

        The app's callbacks (`validate`, `sanitize`, `validate_outbound`, and
        `build` of :py:meth:`PipelineRun.attempts`) are trusted code that
        runs outside the plugin deadlines, so they must be fast.

        Args:
            conf: Plugin configuration.
            api: API of the app (for example, `tes`, `wes`), which plugins must
                support.
            validate: Function that checks the payload of an inbound request
                (for example, against the app's model), raising an exception if it
                is invalid; called after each successful `request` hook. If
                it raises, the hook's output counts as invalid, and the next
                alternative is tried.
            sanitize: Function that returns the payload of an inbound
                request after the app's sanitation (for example, removing
                credentials from URLs); called after each successful
                `request` hook, before `validate`. Its exceptions (for example, a
                `413` for too much inline content) stop the request and
                reach the caller unchanged.
            validate_outbound: Function that checks the outbound request of
                an attempt after the `forward` phase (for example, that the app can
                serialize its payload), raising an exception if it is
                invalid; the attempt then counts as not accepted (reason
                `invalid_outbound`), and the next backend is tried.
            public_url: Public URL of the gateway, normalized (for example,
                `server.public_url`).
            plugins: Loaded plugins, for example, for tests (cf.
                :py:mod:`foca.plugins.testing`); by default, the plugins of
                the allowlist are loaded from their entry points.
            app_info: Name and version of the app, for provenance (for example,
                `{"name": "proTES", "version": "0.4.0"}`).
            http_client: Factory of the `ctx.http` clients of calls, called
                with the keyword arguments of
                :py:class:`foca.utils.http.GuardedClient` (for example, a fake for
                tests, cf. :py:class:`foca.plugins.testing.FakeHttp`).
            store_backend: Backend of the plugins' stores (`ctx.store`),
                for example, :py:class:`foca.plugins.store.MongoStoreBackend`; by
                default, each process keeps the entries in memory. Plugins
                whose store is turned off (`store.enabled`) keep theirs in
                memory anyway.
            validation_reasons: Pass on the messages of the JSON parser's
                own errors on clients' pipelines (cf.
                `exceptions.validation_reasons`); by default, they get a
                fixed message, as they may describe the value.

        Raises:
            ValueError: Plugins cannot be loaded (cf.
                :py:func:`foca.plugins.loader.load_plugins`), or the default
                pipeline is invalid; the plugins are closed then.
        """
        self.conf = conf
        self.api = api
        self.validation_reasons = validation_reasons
        self._validate = validate
        self._sanitize = sanitize
        self._validate_outbound = validate_outbound
        self.public_url = public_url.rstrip("/") if public_url else None
        self.app_info: dict[str, str] = dict(app_info or {})
        self._http_client = http_client
        self.gateway_id = conf.gateway_id or _default_gateway_id(public_url)
        self.plugins: dict[str, LoadedPlugin] = (
            dict(plugins) if plugins is not None else load_plugins(conf, api=api)
        )
        self._store_backend: StoreBackend = (
            MemoryStoreBackend() if store_backend is None else store_backend
        )
        self._stores = _store_settings(self.plugins, conf, self._store_backend)
        self._executor = _Executor(conf.defaults.workers)
        try:
            self.default_pipeline = ResolvedPipeline(
                steps=self.resolve_steps(conf.pipeline, origin="pipeline")
            )
            frame = conf.client_pipelines
            self._prepend = self.resolve_steps(frame.prepend, origin="prepend")
            self._append = [
                (step.if_missing_phase, resolved)
                for step in frame.append
                for resolved in self.resolve_steps([step], origin="append")
            ]
            self.presets: dict[str, tuple[ResolvedStep, ...]] = {}
            for name, steps in conf.presets.items():
                try:
                    self.presets[name] = self.resolve_steps(steps, origin="preset")
                except _NoEnabledPluginError as exc:
                    logger.warning("Preset %s is unavailable: %s", name, exc)
                    continue
                _, clashes = self._framed(self.presets[name])
                if clashes:
                    raise ValueError(
                        f"Step {clashes[0]!r} of presets.{name} has the identifier"
                        " of a step of 'client_pipelines.prepend' or 'append';"
                        " set an explicit `id`"
                    )
            self._warn_skippable_steps()
        except BaseException:
            self.close()
            raise

    def _warn_skippable_steps(self) -> None:
        """Warn about steps of the default pipeline that clients can skip.

        A client's pipeline or preset replaces the default pipeline, so a
        step of it runs for clients' choices only if the frame has the same
        step: a step of `client_pipelines.prepend`, or of `append` without
        `if_missing_phase` (which clients can make it drop), with the same
        alternatives (plugins and params), `on_failure` and `timeout`; or,
        if clients may choose presets only, if every preset has it. The
        default route step without params is exempt, as it only reorders
        the candidates (it filters none).
        """
        conf = self.conf.client_pipelines
        if not conf.enabled:
            return
        frame = [
            *self._prepend,
            *(step for phase, step in self._append if phase is None),
        ]
        # what clients can choose instead of the default pipeline
        choices = [()] if "inline" in conf.allowed else list(self.presets.values())
        skippable = [
            step.id
            for step in self.default_pipeline.steps
            if not _is_default_route_step(step)
            and any(not _has_step([*frame, *steps], step) for steps in choices)
        ]
        if skippable:
            logger.warning(
                "Client pipelines are enabled, so clients can skip steps of"
                " plugins.pipeline that client_pipelines.prepend (or append,"
                " without if_missing_phase) lacks: %s; repeat steps that must"
                " run for every request (e.g., policies) in prepend",
                ", ".join(skippable),
            )

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        api: str,
        validate: Callable[[Any], None] | None = None,
        sanitize: Callable[[Any], Any] | None = None,
        validate_outbound: Callable[[OutboundRequest], None] | None = None,
        app_info: Mapping[str, str] | None = None,
    ) -> "PluginHost":
        """Create the host from the FOCA configuration.

        Args:
            config: FOCA configuration (:py:class:`foca.models.config.Config`).
            api: API of the app.
            validate: Payload check (cf. :py:class:`PluginHost`).
            sanitize: Payload sanitation (cf. :py:class:`PluginHost`).
            validate_outbound: Outbound check (cf. :py:class:`PluginHost`).
            app_info: Name and version of the app (cf. :py:class:`PluginHost`).

        Returns:
            Host with the plugins of `plugins` (none if not configured); the
            plugins' stores keep their entries in the collection
            :py:data:`foca.plugins.store.STORE_COLLECTION` of the app's
            first database of `db.dbs`, if any, otherwise in memory; the
            policy database that access control adds without an app
            database of its name is not the app's. Clients get the messages
            of the JSON parser's own errors on their pipelines only with
            `exceptions.validation_reasons`.

        Raises:
            ValueError: The configuration has keys of earlier middleware
                stacks (cf. :py:func:`foca.plugins.loader.check_legacy_keys`),
                or the plugins cannot be loaded.
        """
        check_legacy_keys(config)
        conf = getattr(config, "plugins", None) or PluginsConfig()
        return cls(
            conf,
            api=api,
            validate=validate,
            sanitize=sanitize,
            validate_outbound=validate_outbound,
            public_url=config.server.public_url,
            app_info=app_info,
            store_backend=_mongo_store_backend(
                getattr(config, "db", None), skip=_added_databases(config)
            ),
            validation_reasons=config.exceptions.validation_reasons,
        )

    def store_settings(self, plugin_id: str) -> StoreSettings:
        """Get the store settings of a loaded plugin.

        Args:
            plugin_id: Identifier of the plugin.

        Returns:
            Settings: namespace, mode, backend and limits.

        Raises:
            KeyError: The plugin is not loaded.
        """
        return self._stores[plugin_id]

    def store(self, plugin_id: str, deadline: float | None = None) -> Store:
        """Get the store of a loaded plugin, for example, for tests and maintenance.

        Args:
            plugin_id: Identifier of the plugin.
            deadline: `time.monotonic()` value by which calls must end, if
                any.

        Returns:
            Store, as `ctx.store` of the plugin's hooks.

        Raises:
            KeyError: The plugin is not loaded.
        """
        return Store(self._stores[plugin_id], deadline=deadline)

    def _key_secret_set(self) -> bool:
        """Check whether the keys of the shared stores are keyed.

        Returns:
            `False` only if some plugin that declares stored data
            (`data_stored`) keeps its entries in the database (mode
            `shared`) and the operator set no key secret.
        """
        return all(
            settings.key_secret
            for plugin_id, settings in self._stores.items()
            if settings.mode == "shared" and self.plugins[plugin_id].cls.data_stored
        )

    def warn_store_settings(self) -> None:
        """Warn of settings of the stores that keep entries from being safe.

        Logs a warning if plugins that declare stored data (`data_stored`) keep it
        in memory as no database is configured, and one if they keep it in the
        database without a key secret.
        """
        local = sorted(
            plugin_id
            for plugin_id, settings in self._stores.items()
            if settings.mode == "local" and self.plugins[plugin_id].cls.data_stored
        )
        if local:
            logger.warning(
                "Plugins %s keep their store entries in the memory of each"
                " process, as no database is configured: entries are lost on"
                " restart, counters (e.g., budgets) hold per process (worker,"
                " replica), and memory use grows with the entries; configure a"
                " database (db.dbs) or a short plugins.defaults.store.max_ttl",
                ", ".join(local),
            )
        if not self._key_secret_set():
            logger.warning(
                "Plugins keep store entries in the database, and their keys"
                " (ctx.store.key_for()) are plain SHA-256 hashes that can be"
                " recomputed from guessed identifiers: set"
                " plugins.defaults.store.key_secret (or the environment"
                " variable FOCA_PLUGINS_STORE_KEY_SECRET) to key them with a"
                " secret",
            )

    def setup_store(self, strict: bool = False) -> None:
        """Prepare the backend of the stores at startup.

        Called once at startup (cf. `Foca.create_app()`); idempotent. Warns of
        settings (cf. :py:meth:`warn_store_settings`); creates the indexes of the
        backend; and cuts the expiry of the entries of each namespace to the
        current `max_ttl` (the longest of the namespace's plugins that
        share the backend), so that a lowered `max_ttl` applies to entries
        written before.

        Database errors are logged, not raised, so that the app starts
        anyway (cf. `_store_setup_log`): if the indexes cannot be created
        (for example, the database is down, an index conflicts with an existing
        one, or the database user may not create indexes), writes create
        them first; capping is tried anyway, and fails per namespace, within
        one deadline for all (`_STORE_SETUP_TIMEOUT`).

        Args:
            strict: Raise database errors rather than logging them, for when the
                setup is a step of its own (cf. `Foca.create_indexes()`).

        Raises:
            pymongo.errors.PyMongoError: A database error, if `strict` is set.
        """
        self.warn_store_settings()
        try:
            self._store_backend.setup()
        except PyMongoError as exc:
            if strict:
                raise
            level, cause = _store_setup_log(exc)
            logger.log(
                level,
                "Indexes of the plugin store not created at startup (%s):"
                " writes to the store create them first, failing until they"
                " can%s",
                cause,
                (
                    " (fix the cause, e.g., a conflicting index, the"
                    " credentials or missing rights)"
                    if level == logging.ERROR
                    else ""
                ),
            )
        # also without indexes: the database may be writable (e.g., with a
        # conflicting index)
        max_ttls: dict[str, float] = {}
        for settings in self._stores.values():
            if settings.backend is self._store_backend:
                max_ttls[settings.namespace] = max(
                    settings.max_ttl, max_ttls.get(settings.namespace, 0.0)
                )
        # one deadline for all namespaces, so that a slow database does not
        # stall the startup for long
        deadline = time.monotonic() + _STORE_SETUP_TIMEOUT
        now = datetime.now(UTC)
        namespaces = sorted(max_ttls)
        for index, namespace in enumerate(namespaces):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "Expiry of the plugin store entries of namespaces %s not"
                    " capped at max_ttl (no time left): entries keep their"
                    " expiry until a later start caps it",
                    ", ".join(namespaces[index:]),
                )
                break
            try:
                self._store_backend.cap_expiry(
                    namespace,
                    now + timedelta(seconds=max_ttls[namespace]),
                    remaining,
                )
            except PyMongoError as exc:
                if strict:
                    raise
                level, cause = _store_setup_log(exc)
                logger.log(
                    level,
                    "Expiry of the plugin store entries of namespace %s not"
                    " capped at max_ttl (%s): entries keep their expiry until"
                    " a later start caps it",
                    namespace,
                    cause,
                )

    def resolve_steps(
        self, steps: Sequence[StepConfig], origin: str
    ) -> tuple[ResolvedStep, ...]:
        """Resolve the steps of a pipeline: enabled plugins, validated params.

        Alternatives of disabled plugins are dropped; steps left without
        alternatives are dropped if they may be skipped.

        Args:
            steps: Steps, as configured.
            origin: Where the steps come from, for records; for `client`,
                messages name steps by their position (from 0), not by the
                client's identifiers.

        Returns:
            Resolved steps.

        Raises:
            ValueError: A plugin is not in the allowlist, the parameters of
                an alternative are invalid, or a step that may not be
                skipped has no enabled alternative.
        """
        resolved = []
        for index, step in enumerate(steps):
            alternatives = []
            label: int | str = index if origin == "client" else repr(step.id)
            for alternative in step.alternatives:
                available = self.conf.available.get(alternative.plugin)
                if available is None:
                    # admin steps only: client steps are checked (and named by
                    # position) in `_check_client_steps` before
                    raise ValueError(f"Plugin not available: {alternative.plugin}")
                loaded = self.plugins.get(alternative.plugin)
                if loaded is None:
                    continue
                invalid = (
                    f"Invalid params of plugin {alternative.plugin!r} in step {label}"
                )
                try:
                    params = loaded.cls.Params.model_validate(alternative.params)
                except ValidationError as exc:
                    raise ValueError(
                        f"{invalid}: {describe_validation_error(exc)}"
                    ) from None
                except Exception as exc:  # bugs of validators; may show the input
                    name = describe_validation_error(exc)
                    logger.error(
                        "Plugin %s failed to validate params: %s",
                        alternative.plugin,
                        name,
                    )
                    raise PluginError(
                        f"Plugin {alternative.plugin!r} failed to validate params:"
                        f" {name}"
                    ) from None
                try:
                    loaded.instance.check_params(params)
                except InvalidParams as exc:
                    raise ValueError(f"{invalid}: {exc}") from exc
                except (KeyboardInterrupt, GeneratorExit):
                    raise
                except BaseException as exc:  # e.g., `SystemExit`, bugs
                    logger.exception(
                        "Plugin %s failed to check params", alternative.plugin
                    )
                    raise PluginError(
                        f"Plugin {alternative.plugin!r} failed to check params"
                    ) from exc
                alternatives.append(
                    ResolvedAlternative(plugin=alternative.plugin, params=params)
                )
            if not alternatives:
                if step.on_failure == "skip":
                    logger.warning("Step %s has no enabled plugin; dropped", step.id)
                    continue
                raise _NoEnabledPluginError(f"Step {label} has no enabled plugin")
            resolved.append(
                ResolvedStep(
                    id=step.id or "",
                    alternatives=tuple(alternatives),
                    timeout=step.timeout or self.conf.defaults.timeout,
                    on_failure=step.on_failure,
                    origin=origin,
                )
            )
        return tuple(resolved)

    def start(
        self,
        inbound: InboundRequest,
        principal: Principal,
        *,
        request_id: str | None = None,
        tags: object | _Default = _FROM_PAYLOAD,
    ) -> "PipelineRun":
        """Start the pipeline run of a request.

        The client's choices of pipeline and backends are read from the
        reserved tags (cf. :py:mod:`foca.plugins.selection`) and checked
        before any plugin runs.

        Args:
            inbound: Inbound request, after the app's checks and sanitation.
            principal: Authenticated caller.
            request_id: Identifier of the request, for logs.
            tags: Tags of the request (a string map, or `None`); defaults
                to the `tags` of the payload for the APIs of
                :py:data:`PAYLOAD_TAG_APIS` (the task of TES, the parsed
                form of WES runs, cf. :py:mod:`foca.plugins.wes`), and is
                required for other APIs.

        Returns:
            Run of the request.

        Raises:
            InvalidVia: The `Via` header of the request is so long that the
                outbound one, with this gateway's entry, would be longer than
                :py:data:`MAX_VIA_LENGTH` characters.
            LoopDetected: The request already passed this gateway.
            foca.plugins.selection.InvalidSelection: The tags are not a
                mapping, or the client's choices are invalid or not allowed
                (`400`), for example, as the caller is not authenticated.
            TypeError: `tags` is not given for an API other than those of
                :py:data:`PAYLOAD_TAG_APIS`.
        """
        self._check_via(inbound.headers)
        if tags is _FROM_PAYLOAD:
            if self.api not in PAYLOAD_TAG_APIS:
                raise TypeError(f"Pass the tags of {self.api} requests: start(tags=)")
            payload = inbound.payload
            tags = payload.get("tags") if isinstance(payload, Mapping) else None
        conf = self.conf
        selection = parse_client_tags(
            tags,
            prefix=conf.tags.prefix,
            max_pipeline_size=conf.client_pipelines.max_size,
            max_backends=conf.client_backends.max_items,
            pipelines_enabled=conf.client_pipelines.enabled,
            backends_enabled=conf.client_backends.enabled,
        )
        if selection.backends is not None and not _is_authenticated(principal):
            raise InvalidSelection(
                "Choosing backends needs an authenticated caller",
                slug="invalid-backends",
            )
        return PipelineRun(
            self,
            pipeline=self.resolve(selection.pipeline, principal),
            inbound=inbound,
            principal=principal,
            request_id=request_id,
            selection=selection,
        )

    def resolve(self, value: str | None, principal: Principal) -> ResolvedPipeline:
        """Resolve the pipeline of a request from the client's choice.

        Args:
            value: Value of the pipeline tag, if any.
            principal: Authenticated caller.

        Returns:
            Default pipeline without a choice; otherwise the preset or the
            client's pipeline, framed by `client_pipelines.prepend` and
            `append`.

        Raises:
            foca.plugins.selection.InvalidSelection: The choice is invalid
                or not allowed, for example, as the caller is not authenticated
                (whether choices are enabled at all is checked when the tags
                are read, cf. :py:meth:`start`).
                Plugins that are unknown, not installed, disabled, not
                selectable or not allowed for the caller get the same
                message, as do presets that are unknown or need a role, so
                that clients cannot probe the setup.
        """
        if value is None:
            return self.default_pipeline
        conf = self.conf.client_pipelines
        if not _is_authenticated(principal):
            raise InvalidSelection("Choosing pipelines needs an authenticated caller")
        if not _has_role(conf.roles, principal):
            raise InvalidSelection("Choosing pipelines is not allowed")
        preset: str | None = None
        is_name = PRESET_PATTERN.fullmatch(value) is not None
        if is_name and "presets" in conf.allowed:
            if value not in self.presets or not self.may_use_preset(
                self.presets[value], principal
            ):
                raise InvalidSelection("Preset not available")
            preset = value
            resolved = self.presets[value]
        elif is_name:
            raise InvalidSelection("Presets are not allowed: pipelines are JSON")
        elif "inline" in conf.allowed:
            steps = parse_client_pipeline(value, reasons=self.validation_reasons)
            self._check_client_steps(steps, principal)
            try:
                check_pipeline(steps, by_position=True)
                resolved = self.resolve_steps(steps, origin="client")
            except ValueError as exc:
                # Without the cause, which may quote values, in tracebacks
                raise InvalidSelection(str(exc)) from None
        else:
            raise InvalidSelection("Pipelines are chosen by preset name only")
        return ResolvedPipeline(
            steps=self._frame(resolved),
            source="preset" if preset is not None else "client",
            preset=preset,
        )

    def may_use_preset(
        self, steps: Sequence[ResolvedStep], principal: Principal
    ) -> bool:
        """Check whether a caller has the roles of the plugins of a preset.

        Presets are admin-authored, so they may use plugins that clients
        cannot choose themselves (`client_selectable: false`), but not
        plugins restricted to roles that the caller lacks.

        Args:
            steps: Resolved steps of the preset.
            principal: Authenticated caller.

        Returns:
            Whether the caller may choose the preset.
        """
        return all(
            _has_role(self.conf.available[alternative.plugin].roles, principal)
            for step in steps
            for alternative in step.alternatives
        )

    def _check_client_steps(
        self, steps: Sequence[StepConfig], principal: Principal
    ) -> None:
        """Check the limits and plugins of a client's pipeline.

        Args:
            steps: Steps.
            principal: Authenticated caller.

        Raises:
            foca.plugins.selection.InvalidSelection: The pipeline exceeds the
                limits, or uses a plugin that the caller may not choose; the
                step is named by its position (from 0), not by its plugin.
        """
        conf = self.conf.client_pipelines
        if len(steps) > conf.max_steps:
            raise InvalidSelection(f"At most {conf.max_steps} steps are allowed")
        for index, step in enumerate(steps):
            if len(step.alternatives) > conf.max_alternatives:
                raise InvalidSelection(
                    f"At most {conf.max_alternatives} alternatives are allowed"
                )
            for alternative in step.alternatives:
                available = self.conf.available.get(alternative.plugin)
                if (
                    available is None
                    or alternative.plugin not in self.plugins
                    or not available.client_selectable
                    or not _has_role(available.roles, principal)
                ):
                    raise InvalidSelection(f"Plugin not available in step {index}")

    def _frame(self, steps: tuple[ResolvedStep, ...]) -> tuple[ResolvedStep, ...]:
        """Frame the steps of a client's choice with the admin's steps.

        Args:
            steps: Resolved steps of the preset or client pipeline.

        Returns:
            `client_pipelines.prepend`, the steps and `client_pipelines.append`;
            appended steps with `if_missing_phase` only if no other step
            implements the phase.

        Raises:
            foca.plugins.selection.InvalidSelection: A step of the client
                has the identifier of a framing step that is kept.
        """
        framed, clashes = self._framed(steps)
        if clashes:
            raise InvalidSelection(
                "A step identifier is reserved for the gateway's steps; set an"
                " explicit `id`"
            )
        return framed

    def _framed(
        self, steps: tuple[ResolvedStep, ...]
    ) -> tuple[tuple[ResolvedStep, ...], list[str]]:
        """Frame steps, and find those with identifiers of kept frame steps.

        `if_missing_phase` of appended steps checks the given steps only
        (not the prepended ones).

        Args:
            steps: Resolved steps of a preset or client pipeline.

        Returns:
            Framed steps (cf. :py:meth:`_frame`), and the identifiers of the
            steps that clash with the prepended or kept appended steps.
        """
        framed = [*self._prepend, *steps]
        kept = list(self._prepend)
        for phase, step in self._append:
            # only the preset's or client's own steps count, not the frame
            if phase is not None and any(
                phase in self.plugins[alt.plugin].cls.phases()
                for existing in steps
                for alt in existing.alternatives
            ):
                continue
            framed.append(step)
            kept.append(step)
        reserved = {step.id for step in kept}
        return tuple(framed), sorted(step.id for step in steps if step.id in reserved)

    def is_own_url(self, url: str) -> bool:
        """Check whether a URL is at or below the gateway's public URL.

        Args:
            url: Normalized URL.

        Returns:
            Whether the URL is the public URL or below it.
        """
        if self.public_url is None:
            return False
        url = url.rstrip("/")
        return url == self.public_url or url.startswith(f"{self.public_url}/")

    def forward_stage(
        self,
        snapshot: ForwardSnapshot,
        backend: Backend,
        payload: Any,
        stage: StageInfo,
        *,
        method: str | None = None,
        path: str | None = None,
    ) -> OutboundRequest:
        """Run the `forward` phase for a later stage of a resource.

        As :py:meth:`forward_stage_result`, but returns only the outbound
        request; the stage's run is available on failure only (as
        `error.run`).

        Args:
            snapshot: Snapshot of the request (cf.
                :py:meth:`PipelineRun.forward_snapshot`).
            backend: Backend of the stage.
            payload: Payload of the stage, for example, the task.
            stage: Name and number of the stage.
            method: HTTP method; defaults to the request's.
            path: Path below the backend's URL; defaults to the request's.

        Returns:
            The outbound request after the phase.

        Raises:
            TypeError: The stage is no :py:class:`foca.plugins.StageInfo`.
            InvalidSelection: As for :py:meth:`forward_stage_result`.
            LoopDetected: The request's `Via` header names this gateway.
            InvalidVia: The request's `Via` header would get too long.
            ValueError: The method or path is invalid.
            NoBackendAvailable: The backend is at or below the gateway's
                public URL.
            PipelineRejected: A plugin rejected the stage.
            PipelineFailed: As for :py:meth:`forward_stage_result`.
            Exception: The app's `validate_outbound` refused the outbound
                request (its exception).
        """
        return self.forward_stage_result(
            snapshot, backend, payload, stage, method=method, path=path
        ).outbound

    def forward_stage_result(
        self,
        snapshot: ForwardSnapshot,
        backend: Backend,
        payload: Any,
        stage: StageInfo,
        *,
        method: str | None = None,
        path: str | None = None,
    ) -> "StageResult":
        """Run the `forward` phase for a later stage, and return its run.

        Builds the outbound request for `backend` with `payload` (a copy),
        and runs the `forward` steps of the snapshot's pipeline, as for an
        attempt: hooks get `ctx.stage`, the snapshot's identifiers
        (`ctx.request_id`, `ctx.task_id`), the caller without token and
        claims (`ctx.principal`), the payload as `ctx.original`, and their
        plugin's state from the snapshot (a copy per call: changes are not
        kept beyond the stage). Alternatives whose plugin is no longer
        loaded, whose parameters are no longer valid, or, in the steps of a
        preset or the client's own steps, that the plugin's `roles` (for
        the caller's roles at the time of the request) or, for the client's
        own steps, `client_selectable` no longer allow, are dropped from
        the stage (cf. :py:meth:`_restore_steps`): unlike at request time,
        where such parameters raise and such a preset or client pipeline is
        refused as a whole, only that alternative is left out, and a step
        that may be skipped and has no alternative left is dropped with a
        warning. The engine sets the `Via` header and the app's
        `validate_outbound` checks the result; the app adds the backend's
        credentials.

        Args:
            snapshot: Snapshot of the request (cf.
                :py:meth:`PipelineRun.forward_snapshot`).
            backend: Backend of the stage.
            payload: Payload of the stage, for example, the task.
            stage: Name and number of the stage.
            method: HTTP method; defaults to the request's.
            path: Path below the backend's URL; defaults to the request's.

        Returns:
            The outbound request after the phase, and the stage's run, with
            the `executions` of the `forward` hooks (their annotations and
            changes) and the stage's provenance (`run.provenance()`, with
            `stage`), which apps add to the resource's provenance.

        Raises:
            TypeError: The stage is no :py:class:`foca.plugins.StageInfo`.
            InvalidSelection: The snapshot's pipeline is a preset or a
                client's own, and client pipelines are now disabled, or no
                longer allowed for the caller's roles or in that form, or
                the preset no longer exists.
            LoopDetected: The request's `Via` header names this gateway.
            InvalidVia: The request's `Via` header would get too long.
            ValueError: The method or path is invalid.
            NoBackendAvailable: The backend is at or below the gateway's
                public URL.
            PipelineRejected: A plugin rejected the stage.
            PipelineFailed: All alternatives of a required step failed, or
                a required step has no loaded plugin with valid parameters
                left.
            Exception: The app's `validate_outbound` refused the outbound
                request (its exception).
        """
        if not isinstance(stage, StageInfo):
            raise TypeError("Pass the stage as a StageInfo")
        principal = snapshot.principal.to_principal()
        source = snapshot.pipeline.source
        choice = (
            self._check_stage_choice(source, snapshot.pipeline.preset, principal)
            if source != "default"
            else None
        )
        steps: tuple[ResolvedStep, ...] = ()
        failed = None
        dropped: list[dict[str, str]] = []
        if choice is None:
            steps, failed = self._restore_steps(
                snapshot.pipeline.steps, principal, dropped
            )
        run = PipelineRun(
            self,
            pipeline=ResolvedPipeline(
                steps=steps, source=source, preset=snapshot.pipeline.preset
            ),
            inbound=InboundRequest(
                method=snapshot.method,
                path=snapshot.path,
                headers=Headers({"Via": snapshot.via} if snapshot.via else {}),
                payload=payload,
            ),
            principal=principal,
            request_id=snapshot.request_id,
            task_id=snapshot.task_id,
            stage=stage,
            states=snapshot.states,
        )
        run.stage_snapshot_hash = _snapshot_hash(snapshot)
        run.stage_dropped = dropped
        if choice is not None:
            raise InvalidSelection(choice, run=run)
        self._check_via(run.inbound.headers)
        if failed is not None:
            raise PipelineFailed(failed, run=run)
        return StageResult(outbound=run._forward_stage(backend, method, path), run=run)

    def _check_via(self, headers: Mapping[str, str]) -> None:
        """Check the `Via` header of a request for its length and loops.

        Args:
            headers: Headers of the inbound request.

        Raises:
            InvalidVia: The `Via` header is so long that the outbound one,
                with this gateway's entry, would be longer than
                :py:data:`MAX_VIA_LENGTH` characters.
            LoopDetected: The `Via` header names this gateway.
        """
        own = len(f", 1.1 {self.gateway_id}") if self.gateway_id is not None else 0
        if len(headers.get("Via", "")) > MAX_VIA_LENGTH - own:
            raise InvalidVia(f"Via header longer than {MAX_VIA_LENGTH} characters")
        if self.gateway_id is not None and self.gateway_id.lower() in _via_names(
            headers
        ):
            raise LoopDetected(f"Request already passed gateway {self.gateway_id}")

    def _check_stage_choice(
        self, source: str, preset: str | None, principal: Principal
    ) -> str | None:
        """Check that a caller may still choose a pipeline of a snapshot.

        As :py:meth:`resolve` does for the request, with the current
        configuration and the caller's roles at the time of the request.

        Args:
            source: Source of the pipeline: `preset` or `client`.
            preset: Name of the preset, if any.
            principal: Caller of the snapshot.

        Returns:
            Why the choice is refused (client pipelines are disabled, the
            caller's roles may not choose pipelines, the form, `presets` or
            `inline`, is no longer allowed, or the preset no longer exists);
            `None` if it is allowed.
        """
        conf = self.conf.client_pipelines
        form = "presets" if source == "preset" else "inline"
        if not conf.enabled:
            return "Client pipelines are disabled"
        if not _has_role(conf.roles, principal) or form not in conf.allowed:
            return "Choosing pipelines is not allowed"
        if source == "preset" and preset not in self.presets:
            return "Preset not available"
        return None

    def _restore_steps(
        self,
        steps: Sequence[SnapshotStep],
        principal: Principal,
        dropped: list[dict[str, str]],
    ) -> tuple[tuple[ResolvedStep, ...], str | None]:
        """Resolve the steps of a snapshot with the loaded plugins.

        Unlike :py:meth:`resolve_steps`, which fails at startup or for the
        client, plugins that are no longer loaded, invalid parameters
        (e.g., after a plugin's update) and errors of `check_params` leave
        the alternative out, as a failing alternative would be.

        Plugins of the steps of a preset or of the client's own steps must
        still be allowed for the caller's roles (at the time of the
        request), and plugins of the client's own steps still be selectable
        by clients; otherwise, the alternative is left out too, unlike at
        request time, where such a preset or client pipeline is refused as
        a whole. A step that may be skipped and has no alternative left is
        dropped with a warning. The admin's steps (`pipeline`, `prepend`,
        `append`) are not checked for roles, as at request time.

        Args:
            steps: Steps of the snapshot.
            principal: Caller, without token and claims.
            dropped: List to append what was left out to: per
                alternative, `step`, `plugin` and `reason` (`not_loaded`,
                `not_allowed`, `invalid_params` or `check_failed`), and per
                step without alternatives left, `step` and `reason`
                (`no_alternative_left`).

        Returns:
            Steps with the alternatives of loaded plugins whose parameters
            are still valid (steps without any are left out), and the first
            step that may not be skipped and has no alternative left, if
            any (all steps are checked, also after it).
        """
        resolved = []
        failed: str | None = None
        for step in steps:
            alternatives = []
            for alternative in step.alternatives:
                loaded = self.plugins.get(alternative.plugin)
                if loaded is None:
                    dropped.append(_dropped(step.id, alternative.plugin, "not_loaded"))
                    logger.warning(
                        "Plugin %s of step %s not loaded: left out of the stage",
                        alternative.plugin,
                        step.id,
                    )
                    continue
                available = loaded.available
                chosen = step.origin in ("preset", "client")
                if (chosen and not _has_role(available.roles, principal)) or (
                    step.origin == "client" and not available.client_selectable
                ):
                    dropped.append(_dropped(step.id, alternative.plugin, "not_allowed"))
                    logger.warning(
                        "Plugin %s of step %s no longer allowed for the caller:"
                        " left out of the stage",
                        alternative.plugin,
                        step.id,
                    )
                    continue
                try:
                    params = loaded.cls.Params.model_validate(alternative.params)
                    loaded.instance.check_params(params)
                except (ValidationError, InvalidParams) as exc:  # plugin updated
                    dropped.append(
                        _dropped(step.id, alternative.plugin, "invalid_params")
                    )
                    logger.warning(
                        "Params of plugin %s in step %s invalid: left out of"
                        " the stage: %s",
                        alternative.plugin,
                        step.id,
                        describe_validation_error(exc),
                    )
                    continue
                except Exception:  # bugs of validators or `check_params`
                    dropped.append(
                        _dropped(step.id, alternative.plugin, "check_failed")
                    )
                    logger.exception(
                        "Plugin %s failed to check params of step %s: left out"
                        " of the stage",
                        alternative.plugin,
                        step.id,
                    )
                    continue
                alternatives.append(
                    ResolvedAlternative(plugin=alternative.plugin, params=params)
                )
            if not alternatives:
                dropped.append({"step": step.id, "reason": "no_alternative_left"})
                if step.on_failure == "skip":
                    logger.warning("Step %s has no plugin left; dropped", step.id)
                    continue
                # the other steps still go into `dropped`
                failed = failed or step.id
                continue
            resolved.append(
                ResolvedStep(
                    id=step.id,
                    alternatives=tuple(alternatives),
                    timeout=step.timeout,
                    on_failure=step.on_failure,
                    origin=step.origin,
                )
            )
        return tuple(resolved), failed

    def check_payload(self, payload: Any) -> Any:
        """Sanitize and validate a payload, as after each `request` hook.

        Args:
            payload: Payload.

        Returns:
            Sanitized payload.

        Raises:
            _AppError: Sanitation failed (wrapping the app's exception, which
                the engine raises to the caller).
        """
        if self._sanitize is not None:
            try:
                payload = self._sanitize(payload)
            except Exception as exc:
                raise _AppError(exc) from exc
        if self._validate is not None:
            self._validate(payload)
        return payload

    def call(self, function: Callable[[], Any], timeout: float) -> Any:
        """Call a hook in the bounded thread pool.

        Args:
            function: Function calling the hook.
            timeout: Seconds to wait.

        Returns:
            Result of the hook.
        """
        return self._executor.call(function, timeout)

    def close(self) -> None:
        """Close the plugins and stop the thread pool, for example, at shutdown."""
        close_plugins(self.plugins.values())
        self._executor.shutdown()


class Attempt:
    """Forwarding attempt to one backend.

    Attributes:
        number: Number of the attempt, from 1.
        backend: Backend.
        outbound: Outbound request, after the `forward` phase.
        state: Outcome, once reported; `None` before.
        reason: Reason code of the outcome, once reported, if any.
        retry_of: Number of the refused attempt that this one retries at the
            same backend (cf. :py:meth:`foca.plugins.Context.retry_on_refusal`);
            `None` if it is no retry.
    """

    def __init__(
        self,
        run: "PipelineRun",
        number: int,
        outbound: OutboundRequest,
        budget_end: float,
        retry_of: int | None = None,
        retry_requested: bool = False,
    ) -> None:
        """Create the attempt.

        Args:
            run: Run of the request.
            number: Number of the attempt.
            outbound: Outbound request.
            budget_end: `time.monotonic()` value by which forwarding must
                end.
            retry_of: Number of the refused attempt that this one retries,
                if any.
            retry_requested: Whether a `forward` hook of the attempt asked
                for a retry on refusal.
        """
        self._run = run
        self.number = number
        self.backend = outbound.backend
        self.outbound = outbound
        self.state: AttemptOutcome | None = None
        self.reason: str | None = None
        self.retry_of = retry_of
        self._retry_requested = retry_requested
        # the plugins' states after the attempt's forward phase, for
        # `PipelineRun.forward_snapshot()`; the engine replaces, never
        # changes, them
        self._states = dict(run._states)
        self._budget_end = budget_end
        self._started = time.monotonic()
        self._started_at = _utc_now()

    def remaining(self) -> float:
        """Get the seconds left for this and further attempts.

        Returns:
            Seconds, at least 0; use them as timeout of the request.
        """
        return max(0.0, self._budget_end - time.monotonic())

    def _report(
        self, outcome: AttemptOutcome, reason: str | None, remote_id: str | None
    ) -> None:
        """Record the outcome of the attempt.

        Args:
            outcome: Outcome.
            reason: Reason code, if any.
            remote_id: Identifier of the resource at the backend, if any.

        Raises:
            RuntimeError: The outcome was reported before.
            ValueError: The reason code is invalid.
        """
        if self.state is not None:
            raise RuntimeError("The outcome of the attempt was reported already")
        if reason is not None and not _REASON.fullmatch(reason):
            raise ValueError("Reason codes match [a-z0-9_]{1,64}")
        self.state = outcome
        self.reason = reason
        self._run.attempt_records.append(
            AttemptRecord(
                number=self.number,
                backend=self.backend.id,
                url=self.backend.url,
                outcome=outcome,
                reason=reason,
                remote_id=remote_id,
                started_at=self._started_at,
                duration_ms=round((time.monotonic() - self._started) * 1000, 3),
                retry_of=self.retry_of,
            )
        )

    def _may_retry(self, reasons: Collection[str], budget_end: float) -> bool:
        """Check whether the engine retries this refused attempt.

        Args:
            reasons: Reason codes that are retried
                (`plugins.defaults.refusal_retry_reasons`).
            budget_end: `time.monotonic()` value by which forwarding must
                end.

        Returns:
            Whether the attempt was refused for one of the reasons, a
            `forward` hook asked for a retry, the attempt is no retry
            itself, and the budget is not used up.
        """
        return (
            self.state == "not_accepted"
            and self._retry_requested
            and self.retry_of is None
            and self.reason in reasons
            and time.monotonic() < budget_end
        )

    def failed(self, reason: str) -> None:
        """Report that the backend certainly did not accept the request.

        The engine then tries the next backend, or first the same backend
        once more without the changes of the `forward` hooks that asked for
        it (cf. :py:meth:`foca.plugins.Context.retry_on_refusal`), if the
        reason is in `plugins.defaults.refusal_retry_reasons`.

        Args:
            reason: Reason code, for example, `connect_error`, `tls_error`,
                `http_403` or `no_credentials`.
        """
        self._report("not_accepted", reason, None)

    def unknown(self, reason: str) -> None:
        """Report that the backend may have accepted the request.

        The engine then tries no other backend, so that the request is not
        executed twice (for example, after a read timeout or a `5xx` status).

        Args:
            reason: Reason code, for example, `read_timeout` or `http_502`.
        """
        self._report("unknown", reason, None)

    def report(self, outcome: NotAccepted) -> None:
        """Report the outcome of the attempt from an exception of the app.

        Args:
            outcome: :py:class:`OutcomeUnknown` (the backend may have
                accepted) or :py:class:`NotAccepted`.
        """
        if isinstance(outcome, OutcomeUnknown):
            self.unknown(outcome.reason)
        else:
            self.failed(outcome.reason)

    def succeeded(
        self, response: BackendResponse, remote_id: str | None = None
    ) -> BackendResponse:
        """Report that the backend accepted the request; run `response` hooks.

        Args:
            response: Response of the backend; `client_payload` and
                `client_headers` are what the client gets, unless plugins
                change them.
            remote_id: Identifier of the resource at the backend, if any;
                converted to a string (backends may send other JSON types).

        Returns:
            The response after the `response` phase.
        """
        self._report("accepted", None, None if remote_id is None else str(remote_id))
        self._run._accepted_states = self._states
        return self._run.respond(response, attempt=self.number)


@dataclass(frozen=True)
class StageResult:
    """Result of the `forward` phase of a later stage.

    Cf. :py:meth:`PluginHost.forward_stage_result`.

    Attributes:
        outbound: Outbound request after the phase, for the app to send
            with the backend's credentials.
        run: Run of the stage: its `executions` (with the hooks'
            annotations and changes) and its provenance
            (`run.provenance()`, with `stage`).
    """

    outbound: OutboundRequest
    run: "PipelineRun"


class PipelineRun:
    """Run of the pipeline of one gateway request.

    Attributes:
        host: Plugin host.
        pipeline: Resolved pipeline.
        inbound: Inbound request; after `request()`, the committed one.
        principal: Authenticated caller.
        request_id: Identifier of the request.
        run_id: Random identifier of the run, the key of the record of a
            failed run.
        task_id: Identifier of the gateway's resource, once created; set by
            the app, passed to hooks of later phases.
        original: Payload of the inbound request before any plugin ran.
        executions: Records of the hook calls, in order.
        attempt_records: Records of the forwarding attempts, in order.
        candidates_in: Identifiers of the candidates before the `route`
            phase.
        candidates_out: Identifiers of the candidates after it and the
            client's backend selection.
        snapshots: Times of the registry reads of the candidates, by
            registry entry.
        selection: Client's choices, from the reserved tags.
        backends_discarded: Backends of the client's selection that were no
            candidates.
        final_reason: Why forwarding ended without an accepting backend
            (`forward_timeout`, `no_backend`, or `outcome_unknown` if a
            backend may have accepted), if it did.
        stage: Later stage that the run's `forward` phase is for (cf.
            :py:meth:`PluginHost.forward_stage`); `None` for the first.
        stage_snapshot_hash: For a later stage, the hash of the snapshot's
            resolved pipeline (as `resolved_hash` of the request's record),
            if it is I-JSON; `pipeline` of the stage's record is the
            pipeline as restored for the stage.
        stage_dropped: For a later stage, the alternatives and steps of
            the snapshot's pipeline that were left out of the stage (cf.
            :py:meth:`PluginHost._restore_steps`).
    """

    def __init__(
        self,
        host: PluginHost,
        *,
        pipeline: ResolvedPipeline,
        inbound: InboundRequest,
        principal: Principal,
        request_id: str | None,
        selection: ClientSelection | None = None,
        task_id: str | None = None,
        stage: StageInfo | None = None,
        states: Mapping[str, dict[str, Any]] | None = None,
    ) -> None:
        """Create the run.

        Args:
            host: Plugin host.
            pipeline: Resolved pipeline.
            inbound: Inbound request.
            principal: Authenticated caller.
            request_id: Identifier of the request.
            selection: Client's choices, from the reserved tags.
            task_id: Identifier of the gateway's resource, if known.
            stage: Later stage that the run is for, if any.
            states: States of the plugins to start with (copied), for example,
                from a snapshot; none by default.
        """
        self.host = host
        self.pipeline = pipeline
        self.inbound = inbound
        self.principal = principal
        self.request_id = request_id
        self.run_id = uuid.uuid4().hex
        self.task_id = task_id
        self.original = copy.deepcopy(inbound.payload)
        self._inbound_via = inbound.headers.get("Via")
        self.executions: list[Execution] = []
        self.attempt_records: list[AttemptRecord] = []
        self.candidates_in: list[str] = []
        self.candidates_out: list[str] = []
        self.snapshots: dict[str, str | None] = {}
        self.selection = selection or ClientSelection()
        # recorded in the provenance of the request (#488)
        self.backends_discarded: list[str] = []
        self.final_reason: str | None = None
        self.stage = stage
        self.stage_snapshot_hash: str | None = None
        self.stage_dropped: list[dict[str, str]] = []
        self._states: dict[str, dict[str, Any]] = copy.deepcopy(dict(states or {}))
        # the states after the accepted attempt's forward phase, if any
        self._accepted_states: dict[str, dict[str, Any]] | None = None
        # whether the current forward phase is a retry, and asked for one
        self._refusal_retry = False
        self._retry_requested = False
        self._changes_size = 0
        self._deadline = time.monotonic() + host.conf.defaults.pipeline_timeout

    def provenance(self) -> dict[str, Any]:
        """Describe the run so far as JSON data, for storage with the task.

        Holds no IP addresses, tokens, header values or claims; plugins are
        referenced by build key (cf. :py:class:`foca.plugins.provenance.ProvenanceStore`
        for storing builds and admin-defined pipelines once).

        Returns:
            Record with `engine` (FOCA, plugin API and app versions),
            `request_id`, the prospective `pipeline` (`source`, `preset`,
            `requested` as a reference to the client's tag, `resolved`,
            `resolved_hash`), the `plugins` that ran (names by build key),
            the `executions` of hooks, the `route` (candidates in and out),
            the client's backend `selection`, the forwarding `attempts` and
            the `final_reason`, if forwarding failed, and, for the run of a
            later stage (cf. :py:meth:`PluginHost.forward_stage_result`),
            the `stage` (`name`, `number`, `snapshot_hash`: the hash of
            the snapshot's pipeline, and `dropped`: what was left out of
            it for the stage); the first stage's record has no `stage`.
            URLs have no user info or query. Never raises for data that is
            no I-JSON: `resolved` and `resolved_hash` are then `None`,
            with `error: not_json` (the stage's `snapshot_hash` is `None`
            if the snapshot's steps are no I-JSON, without `error`).
            Records larger than
            :py:data:`foca.plugins.provenance.MAX_RECORD_SIZE` are cut
            (cf. :py:func:`foca.plugins.provenance.limit_record`).
        """
        builds = {
            plugin_id: build_key(loaded)
            for plugin_id, loaded in self.host.plugins.items()
        }
        ran = {execution.plugin for execution in self.executions if execution.plugin}
        resolved: list[dict[str, Any]] | None = self.pipeline.describe()
        try:
            resolved_hash: str | None = content_hash(resolved)
        except (TypeError, ValueError, ArithmeticError, RecursionError):
            # e.g., parameters that are no I-JSON, which might not be stored
            resolved_hash = resolved = None
        prefix = self.host.conf.tags.prefix
        selection = self.selection.backends
        return limit_record(
            {
                "engine": {
                    "foca": _foca_version(),
                    "plugin_api": API_VERSION,
                    "app": dict(self.host.app_info),
                },
                "request_id": self.request_id,
                "pipeline": {
                    "source": self.pipeline.source,
                    "preset": self.pipeline.preset,
                    "requested": (
                        f"tags[{prefix}pipeline]"
                        if self.selection.pipeline is not None
                        # a later stage's preset or client pipeline (the
                        # snapshot keeps no selection)
                        or (
                            self.stage is not None and self.pipeline.source != "default"
                        )
                        else None
                    ),
                    "resolved": resolved,
                    "resolved_hash": resolved_hash,
                    **({} if resolved_hash else {"error": "not_json"}),
                },
                "plugins": {builds[plugin]: plugin for plugin in sorted(ran)},
                "executions": [
                    execution.describe(builds) for execution in self.executions
                ],
                "route": {
                    "candidates_in": [clean_url(item) for item in self.candidates_in],
                    "candidates_out": [clean_url(item) for item in self.candidates_out],
                    "snapshots": self.snapshots,
                },
                "selection": (
                    {
                        "type": selection.type,
                        "backends": [clean_url(item) for item in selection.backends],
                        "discarded": [
                            clean_url(item) for item in self.backends_discarded
                        ],
                    }
                    if selection is not None
                    else None
                ),
                "attempts": [
                    {
                        "number": record.number,
                        "backend": clean_url(record.backend),
                        "outcome": record.outcome,
                        "reason": record.reason,
                        "remote_id": record.remote_id,
                        "started_at": record.started_at,
                        "duration_ms": record.duration_ms,
                        "retry_of": record.retry_of,
                    }
                    for record in self.attempt_records
                ],
                "final_reason": self.final_reason,
                **(
                    {
                        "stage": {
                            "name": self.stage.name,
                            "number": self.stage.number,
                            "snapshot_hash": self.stage_snapshot_hash,
                            "dropped": list(self.stage_dropped),
                        }
                    }
                    if self.stage is not None
                    else {}
                ),
            }
        )

    def forward_snapshot(self) -> ForwardSnapshot:
        """Take what the `forward` phase of a later stage needs.

        For apps that send the resource again in later stages (cf.
        :py:meth:`PluginHost.forward_stage`): call it after
        `attempt.succeeded()`, and store the snapshot with the resource
        (`model_dump(mode="json")`), out of reach of other users.

        Returns:
            Snapshot: the resolved pipeline, the caller without token and
            claims, each plugin's state after the accepted attempt's
            `forward` phase (states changed in the `response` phase keep
            the earlier value), and the request's identifiers, method,
            path and `Via` header (cf.
            :py:class:`foca.plugins.stages.ForwardSnapshot`).

        Raises:
            RuntimeError: No attempt was accepted.
            ValueError: A plugin's state is no JSON data or holds the
                caller's token, the states exceed
                :py:data:`foca.plugins.stages.MAX_SNAPSHOT_STATES_SIZE`
                bytes, the snapshot holds the caller's token elsewhere
                (for example, in parameters), or parameters of a step change in
                JSON (for example, secrets, which JSON masks, or excluded fields);
                messages name the plugin, never the token.
        """
        if self._accepted_states is None:
            raise RuntimeError("No attempt of the run was accepted")
        token = self.principal.token
        states = {
            plugin_id: json_state(plugin_id, state, token)
            for plugin_id, state in self._accepted_states.items()
        }
        self._check_params_json()
        size = len(json.dumps(states, separators=(",", ":")).encode())
        if size > MAX_SNAPSHOT_STATES_SIZE:
            raise ValueError(
                f"States of the plugins exceed {MAX_SNAPSHOT_STATES_SIZE} bytes"
            )
        snapshot = ForwardSnapshot(
            request_id=self.request_id,
            task_id=self.task_id,
            method=self.inbound.method,
            path=self.inbound.path,
            via=self._inbound_via,
            pipeline=SnapshotPipeline.from_pipeline(self.pipeline),
            principal=SnapshotPrincipal.from_principal(self.principal),
            states=states,
        )
        if token and token in snapshot.model_dump_json():
            raise ValueError("The snapshot holds the caller's token")
        return snapshot

    def _check_params_json(self) -> None:
        """Check that the parameters of the pipeline survive JSON.

        Raises:
            ValueError: Parameters of an alternative are not restored as they
                are from their JSON form (e.g., secrets, which are masked,
                or fields that are excluded from it).
        """
        for step in self.pipeline.steps:
            for alternative in step.alternatives:
                cls = self.host.plugins[alternative.plugin].cls
                try:
                    restored = cls.Params.model_validate(
                        alternative.params.model_dump(mode="json")
                    )
                    # `repr` tells, e.g., `1` from `True`, which `==` doesn't
                    same = restored == alternative.params and repr(
                        dict(restored)
                    ) == repr(dict(alternative.params))
                except Exception:  # e.g., types without a JSON form
                    same = False
                if not same:
                    raise ValueError(
                        f"Params of plugin {alternative.plugin} in step {step.id}"
                        " change in JSON (e.g., secrets)"
                    )

    def _forward_stage(
        self,
        backend: Backend,
        method: str | None,
        path: str | None,
    ) -> OutboundRequest:
        """Run the `forward` phase of a later stage (cf. `forward_stage()`).

        Args:
            backend: Backend of the stage.
            method: HTTP method; defaults to the request's.
            path: Path below the backend's URL; defaults to the request's.

        Returns:
            The outbound request after the phase.

        Raises:
            NoBackendAvailable: The backend is at or below the gateway's
                public URL.
            PipelineRejected: A plugin rejected the stage.
            PipelineFailed: All alternatives of a required step failed.
            Exception: The app's `validate_outbound` refused the outbound
                request (its exception).
        """
        if self.host.is_own_url(backend.url):
            self.final_reason = "no_backend"
            raise NoBackendAvailable("Backend at the gateway's own URL", run=self)
        outbound = default_outbound(backend, self.inbound)
        if method is not None:
            outbound.method = method
        if path is not None:
            outbound.path = path
        _check_forward(outbound, outbound)  # also without forward hooks
        deadline = time.monotonic() + self.host.conf.defaults.forward_timeout
        try:
            outbound = self._run_phase(
                "forward",
                outbound,
                check=self._check_forward_output,
                deadline=deadline,
            )
        except _StepFailedError as exc:
            raise PipelineFailed(exc.step, run=self) from None
        self._set_via(outbound)
        if self.host._validate_outbound is not None:
            self.host._validate_outbound(outbound)
        return outbound

    def _set_via(self, outbound: OutboundRequest) -> None:
        """Set the `Via` header of an outbound request (RFC 9110, 7.6.3).

        The header is the inbound request's, passed through verbatim, with
        this gateway's entry appended (together at most
        :py:data:`MAX_VIA_LENGTH` characters), whatever plugins or the app's
        builder set, so that loops through several gateways are detected.

        Args:
            outbound: Outbound request.
        """
        entries = [self._inbound_via] if self._inbound_via else []
        if self.host.gateway_id is not None:
            entries.append(f"1.1 {self.host.gateway_id}")
        if entries:
            outbound.headers["Via"] = ", ".join(entries)
        else:
            outbound.headers.pop("Via", None)

    def implements(self, phase: str) -> bool:
        """Check whether a step of the pipeline implements a phase.

        Args:
            phase: Phase.

        Returns:
            Whether a plugin of an alternative has the phase's hook.
        """
        return any(
            phase in self.host.plugins[alt.plugin].cls.phases()
            for step in self.pipeline.steps
            for alt in step.alternatives
        )

    def _check_run(self, payload: Any, given: Any) -> None:
        """Check the payload of a WES run after a hook, as for re-validation.

        Args:
            payload: Payload after the hook.
            given: Payload given to the hook.

        Raises:
            foca.plugins.wes.InvalidRunRequest: The host's API is WES, the
                hook got a run request (a mapping), and the payload is no
                valid run request (e.g., an unsafe filename), or exceeds
                the limits of `plugins.attachments`.
        """
        if self.host.api == "wes" and isinstance(given, Mapping):
            check_run_request(payload, self.host.conf.attachments)

    def _check_forward_output(
        self, candidate: OutboundRequest, given: OutboundRequest
    ) -> OutboundRequest:
        """Check the output of a `forward` hook.

        Args:
            candidate: Outbound request after the hook.
            given: Outbound request given to the hook.

        Returns:
            The outbound request, as checked by `foca.plugins.checks`.

        Raises:
            Exception: The output is invalid (cf. `foca.plugins.checks` and
                :py:meth:`_check_run`).
        """
        self._check_run(candidate.payload, given.payload)
        return _check_forward(candidate, given)

    def request(self) -> InboundRequest:
        """Run the `request` phase.

        Returns:
            The inbound request after the phase (also in `inbound`).

        Output that adds, changes or removes tags under the reserved prefix
        (cf. :py:func:`foca.plugins.tags.check_reserved_tags`) is invalid,
        and so are WES runs with unsafe filenames or more or larger
        attachments than `plugins.attachments` allows (cf.
        :py:func:`foca.plugins.wes.check_run_request`).

        Raises:
            PipelineRejected: A plugin rejected the request.
            PipelineFailed: All alternatives of a required step failed.
            Exception: The app's `sanitize` failed (its exception).
        """
        prefix = self.host.conf.tags.prefix

        def check(candidate: InboundRequest, given: InboundRequest) -> InboundRequest:
            # plugins must not forge (or drop) gateway tags
            check_reserved_tags(given.payload, candidate.payload, prefix)
            self._check_run(candidate.payload, given.payload)
            candidate.payload = self.host.check_payload(candidate.payload)
            # the app's sanitizer must keep the run valid, too
            self._check_run(candidate.payload, given.payload)
            return candidate

        self.inbound = self._run_phase(
            "request", self.inbound, check=check, deadline=self._deadline
        )
        return self.inbound

    def route(
        self,
        candidates: Sequence[Backend],
        snapshots: Mapping[str, str | None] | None = None,
        known: Sequence[Backend] | None = None,
    ) -> list[Backend]:
        """Run the `route` phase.

        Backends at or below the gateway's public URL are removed first;
        the client's backend selection, if any, applies to the result (cf.
        :py:func:`foca.plugins.selection.apply_backend_selection`). A
        selection of type `allow` of identifiers only (no URLs), none of
        which names a backend of `candidates` or `known`, is refused before
        the phase runs, as it can never yield a candidate (cf.
        :py:func:`foca.plugins.selection.selects_unknown_only`).

        Args:
            candidates: Candidate backends, in the server's order.
            snapshots: Times of the registry reads that the candidates come
                from, by registry entry, for provenance (cf. `snapshots` of
                :py:meth:`foca.plugins.backends.BackendList.expand`).
            known: Other backends of the app for the request's API, which it
                left out of `candidates` (for example, as they can't run the
                request), so that choosing them isn't refused as unknown.

        Returns:
            Candidates after the phase, in order.

        Raises:
            InvalidSelection: The client's selection is `allow` and names
                only unknown identifiers (`invalid-backends`).
            PipelineRejected: A plugin rejected the request.
            PipelineFailed: All alternatives of a required step failed.
        """
        own = [
            backend.id for backend in candidates if self.host.is_own_url(backend.url)
        ]
        if own:
            logger.warning("Backends at the gateway's own URL removed: %s", own)
        self.candidates_in = [backend.id for backend in candidates]
        self.snapshots = dict(snapshots or {})
        self._refuse_unknown_selection([*candidates, *(known or ())])
        routed: list[Backend] = self._run_phase(
            "route",
            [backend for backend in candidates if backend.id not in own],
            check=_check_route,
            deadline=self._deadline,
        )
        if self.selection.backends is not None:
            routed, self.backends_discarded = apply_backend_selection(
                routed, self.selection.backends
            )
        self.candidates_out = [backend.id for backend in routed]
        return routed

    def _refuse_unknown_selection(self, known: Sequence[Backend]) -> None:
        """Refuse a client's `allow` of unknown backends (cf. :py:meth:`route`).

        Args:
            known: All backends that the app knows for the request; those at
                the gateway's own URL don't count.

        Raises:
            InvalidSelection: The selection names only unknown identifiers;
                its items are recorded as discarded.
        """
        selection = self.selection.backends
        if selection is None or not selects_unknown_only(
            [backend for backend in known if not self.host.is_own_url(backend.url)],
            selection,
        ):
            return
        self.backends_discarded = list(selection.backends)
        self.candidates_out = []
        # names no values of the client (cf. `selection` module)
        raise InvalidSelection(
            "None of the chosen backends is known", slug="invalid-backends", run=self
        )

    def attempts(
        self,
        candidates: Sequence[Backend],
        build: Callable[[Backend, InboundRequest], OutboundRequest] = default_outbound,
    ) -> Iterator[Attempt]:
        """Run the `forward` phase for each candidate, until one accepts.

        Args:
            candidates: Candidates, in order (for example, from `route()`).
            build: Function building the outbound request for a backend
                (cf. :py:func:`default_outbound`).

        Yields:
            Attempts, after the `forward` phase; report the outcome of each
            (`failed()`, `unknown()` or `succeeded()`). Attempts whose
            `forward` step failed, or whose outbound request the app's
            `validate_outbound` rejects, are skipped (recorded as not
            accepted, reason `forward_plugin_failed` or `invalid_outbound`).
            After a success, or an attempt whose outcome is unknown, the
            loop ends without raising; in the latter case, `final_reason`
            is `outcome_unknown`, and the app must not retry elsewhere. A
            refused attempt (`failed()`) whose `forward` hooks asked for it
            (`ctx.retry_on_refusal()`) is retried once at the same backend
            first, if its reason is in
            `plugins.defaults.refusal_retry_reasons`: the next attempt has
            the same backend and `retry_of` set, and its `forward` hooks
            run with `ctx.refusal_retry` set.

        Raises:
            ForwardTimeout: `plugins.defaults.forward_timeout` passed before
                a backend accepted.
            NoBackendAvailable: No backend accepted the request.
            PipelineRejected: A plugin rejected the request.
            RuntimeError: The outcome of an attempt was not reported.
        """
        budget_end = time.monotonic() + self.host.conf.defaults.forward_timeout
        for backend in candidates:
            if self.host.is_own_url(backend.url):
                continue
            if time.monotonic() >= budget_end:
                timeout = self.host.conf.defaults.forward_timeout
                self.final_reason = "forward_timeout"
                raise ForwardTimeout(
                    f"No backend accepted within {timeout} s", run=self
                )
            if (yield from self._attempts_at(backend, build, budget_end)):
                return
        if time.monotonic() >= budget_end:
            timeout = self.host.conf.defaults.forward_timeout
            self.final_reason = "forward_timeout"
            raise ForwardTimeout(f"No backend accepted within {timeout} s", run=self)
        self.final_reason = "no_backend"
        raise NoBackendAvailable("No backend accepted the request", run=self)

    def _attempts_at(
        self,
        backend: Backend,
        build: Callable[[Backend, InboundRequest], OutboundRequest],
        budget_end: float,
    ) -> Generator[Attempt, None, bool]:
        """Run the attempts at one backend: one, and its retry, if any.

        A refused attempt is retried once, with the `forward` phase run anew
        (`ctx.refusal_retry` set, and the plugins' state from before the
        refused attempt), if a `forward` hook asked for it, the reason is
        in `plugins.defaults.refusal_retry_reasons` (cf.
        :py:meth:`Attempt._may_retry`), and the backend got no retry in
        this request yet (e.g., if the candidates list it twice).

        Args:
            backend: Backend.
            build: Function building the outbound request.
            budget_end: `time.monotonic()` value by which forwarding must
                end.

        Yields:
            Attempts, after the `forward` phase.

        Returns:
            Whether forwarding ends: a backend accepted the request, or may
            have.

        Raises:
            PipelineRejected: A plugin rejected the request.
            RuntimeError: The outcome of an attempt was not reported.
        """
        states = dict(self._states)  # the engine replaces, never changes, them
        reasons = frozenset(self.host.conf.defaults.refusal_retry_reasons)
        attempt = self._attempt(backend, build, budget_end)
        while attempt is not None:
            yield attempt
            if attempt.state is None:
                raise RuntimeError("Report the outcome of each attempt")
            if attempt.state == "unknown":
                self.final_reason = "outcome_unknown"
            if attempt.state != "not_accepted":
                return True
            retried = any(  # once per backend and request, even if listed twice
                record.backend == backend.id and record.retry_of is not None
                for record in self.attempt_records
            )
            if retried or not attempt._may_retry(reasons, budget_end):
                return False
            logger.info(
                "Attempt %d refused by %s (%s): retried without changes on request",
                attempt.number,
                backend.id,
                attempt.reason,
            )
            self._states = dict(states)
            attempt = self._attempt(backend, build, budget_end, retry_of=attempt.number)
        return False

    def _attempt(
        self,
        backend: Backend,
        build: Callable[[Backend, InboundRequest], OutboundRequest],
        budget_end: float,
        retry_of: int | None = None,
        refusal_retry: bool | None = None,
    ) -> Attempt | None:
        """Run the `forward` phase of one attempt.

        Args:
            backend: Backend.
            build: Function building the outbound request from the committed
                inbound request.
            budget_end: `time.monotonic()` value by which forwarding must
                end.
            retry_of: Number of the refused attempt that this one retries,
                if any.
            refusal_retry: Value of `ctx.refusal_retry` in the hooks; by
                default, whether the attempt is a retry.

        Returns:
            The attempt, or `None` if its `forward` step failed or the app's
            `validate_outbound` rejected its outbound request (recorded as
            not accepted, reason `forward_plugin_failed` or
            `invalid_outbound`).

        Raises:
            PipelineRejected: A plugin rejected the request.
        """
        number = len(self.attempt_records) + 1
        started, started_at = time.monotonic(), _utc_now()
        reason = None
        if refusal_retry is None:
            refusal_retry = retry_of is not None
        self._refusal_retry = refusal_retry
        self._retry_requested = False
        try:
            outbound = self._run_phase(
                "forward",
                build(backend, self.inbound),
                check=self._check_forward_output,
                deadline=budget_end,
                attempt=number,
            )
            self._set_via(outbound)
            if self.host._validate_outbound is not None:
                try:
                    self.host._validate_outbound(outbound)
                except Exception as exc:
                    logger.warning(
                        "Outbound request to %s invalid: %s",
                        backend.id,
                        describe_error(exc),
                    )
                    reason = "invalid_outbound"
        except _StepFailedError:
            reason = "forward_plugin_failed"
        finally:
            self._refusal_retry = False
        if reason is not None:
            self.attempt_records.append(
                AttemptRecord(
                    number=number,
                    backend=backend.id,
                    url=backend.url,
                    outcome="not_accepted",
                    reason=reason,
                    remote_id=None,
                    started_at=started_at,
                    duration_ms=round((time.monotonic() - started) * 1000, 3),
                    retry_of=retry_of,
                )
            )
            return None
        return Attempt(
            self,
            number=number,
            outbound=outbound,
            budget_end=budget_end,
            retry_of=retry_of,
            retry_requested=self._retry_requested,
        )

    def respond(self, response: BackendResponse, attempt: int) -> BackendResponse:
        """Run the `response` phase, in reverse step order.

        Steps whose alternatives all fail are skipped, as the backend has
        accepted the request already.

        Args:
            response: Response of the backend.
            attempt: Number of the attempt.

        Returns:
            The response after the phase.
        """
        return self._run_phase(
            "response",
            response,
            check=_check_response,
            deadline=float("inf"),
            attempt=attempt,
            reverse=True,
        )

    def _run_phase(
        self,
        phase: str,
        value: Any,
        check: Callable[[Any, Any], Any],
        deadline: float,
        attempt: int | None = None,
        reverse: bool = False,
    ) -> Any:
        """Run the steps of a phase on a value.

        Args:
            phase: Phase.
            value: Input of the first step.
            check: Function checking the output of a call against its input,
                returning the output to commit, or raising an exception if
                it is invalid.
            deadline: `time.monotonic()` value by which the phase must end.
            attempt: Number of the forwarding attempt, if any.
            reverse: Whether to run the steps in reverse order.

        Returns:
            Output of the last step.

        Raises:
            PipelineRejected: A plugin rejected the request.
            PipelineFailed: All alternatives of a required step failed
                (`request` and `route` phases).
            _StepFailedError: All alternatives of a required step failed
                (`forward` phase).
        """
        steps = reversed(self.pipeline.steps) if reverse else self.pipeline.steps
        for step in steps:
            value = self._run_step(phase, step, value, check, deadline, attempt)
        return value

    def _run_step(
        self,
        phase: str,
        step: ResolvedStep,
        value: Any,
        check: Callable[[Any, Any], Any],
        deadline: float,
        attempt: int | None,
    ) -> Any:
        """Run the alternatives of a step until one succeeds.

        Args:
            phase: Phase.
            step: Step.
            value: Input.
            check: Output check (cf. `_run_phase()`).
            deadline: `time.monotonic()` value by which the phase must end.
            attempt: Number of the forwarding attempt, if any.

        Returns:
            Output of the successful alternative, or the input if no
            alternative implements the phase or the step was skipped.

        Raises:
            PipelineRejected: A plugin rejected the request.
            PipelineFailed: All alternatives failed (`request`, `route`).
            _StepFailedError: All alternatives failed (`forward`).
        """
        tried = False
        for index, alternative in enumerate(step.alternatives):
            loaded = self.host.plugins[alternative.plugin]
            hook = getattr(loaded.instance, f"on_{phase}", None)
            if hook is None:
                continue
            tried = True
            execution, output = self._call(
                phase, step, index, alternative, hook, value, check, deadline, attempt
            )
            self.executions.append(execution)
            if execution.outcome == "ok":
                return output
        if not tried:
            return value
        if step.on_failure == "skip" or phase == "response":
            self.executions.append(
                Execution(
                    step=step.id,
                    phase=phase,
                    alternative=-1,
                    plugin=None,
                    outcome="skipped",
                    started_at=_utc_now(),
                    duration_ms=0.0,
                    attempt=attempt,
                )
            )
            return value
        if phase in ("request", "route"):
            raise PipelineFailed(step.id, run=self)
        raise _StepFailedError(step.id)

    def _call(
        self,
        phase: str,
        step: ResolvedStep,
        index: int,
        alternative: ResolvedAlternative,
        hook: Callable[[Any, Context], Any],
        value: Any,
        check: Callable[[Any, Any], Any],
        deadline: float,
        attempt: int | None,
    ) -> tuple[Execution, Any]:
        """Call the hook of one alternative on a copy of the input.

        Args:
            phase: Phase.
            step: Step.
            index: Index of the alternative.
            alternative: Alternative.
            hook: Hook of the plugin.
            value: Input.
            check: Output check (cf. `_run_phase()`).
            deadline: `time.monotonic()` value by which the phase must end.
            attempt: Number of the forwarding attempt, if any.

        Returns:
            Record of the call, and the checked output (`None` unless the
            call succeeded).

        Raises:
            PipelineRejected: The plugin rejected the request (except in
                the `response` phase, where rejections count as errors).
        """
        execution = Execution(
            step=step.id,
            phase=phase,
            alternative=index,
            plugin=alternative.plugin,
            outcome="ok",
            started_at=_utc_now(),
            duration_ms=0.0,
            attempt=attempt,
        )
        started = time.monotonic()
        output = None
        call_deadline = min(time.monotonic() + step.timeout, deadline)
        try:
            # copies per call, so that a failure fails this alternative only
            candidate = copy.deepcopy(value)
            state = copy.deepcopy(self._states.get(alternative.plugin, {}))
            ctx = Context(
                api=self.host.api,
                plugin_id=alternative.plugin,
                principal=replace(
                    self.principal,
                    claims=copy.deepcopy(FrozenMapping(self.principal.claims)),
                ),
                params=alternative.params.model_copy(deep=True),
                original=self.original,
                deadline=call_deadline,
                state=state,
                request_id=self.request_id,
                task_id=self.task_id,
                http=self.host._http_client(
                    deadline=call_deadline,
                    timeout=step.timeout,
                    **self.host.conf.defaults.http.model_dump(
                        exclude={"resolve_threads", "resolve_failure_ttl"}
                    ),
                ),
                store=self.host.store(alternative.plugin, deadline=call_deadline),
                phase=phase,
                refusal_retry=phase == "forward" and self._refusal_retry,
                stage=self.stage if phase == "forward" else None,
            )
        except Exception as exc:
            execution.outcome = "error"
            execution.error = sanitize_error(exc)
            execution.duration_ms = round((time.monotonic() - started) * 1000, 3)
            logger.warning(
                "Plugin %s not called in step %s (%s): %s",
                alternative.plugin,
                step.id,
                phase,
                describe_error(exc),
            )
            return execution, None
        try:
            result = self.host.call(
                lambda: hook(candidate, ctx), call_deadline - time.monotonic()
            )
            try:
                output = check(result if phase == "route" else candidate, value)
            except _AppError:
                raise
            except Exception as exc:
                logger.warning(
                    "Output of plugin %s in step %s (%s) invalid: %s",
                    alternative.plugin,
                    step.id,
                    phase,
                    describe_error(exc),
                )
                raise _InvalidOutputError(sanitize_error(exc)) from exc
        except _AppError as exc:
            execution.outcome = "error"
            execution.error = sanitize_error(exc.error)
            self._finish(execution, started, ctx)
            self.executions.append(execution)
            raise exc.error from None
        except Rejected as exc:
            execution.outcome = "rejected"
            execution.error = sanitize_error(exc)
            if phase != "response":
                self._finish(execution, started, ctx)
                self.executions.append(execution)
                # Without the cause, whose message (cf. `GatewayError`) and own
                # causes may quote URLs with secrets, in tracebacks
                raise PipelineRejected(exc, step=step.id, run=self) from None
        except NotApplicable:
            execution.outcome = "not_applicable"
        except _DeadlineExceededError as exc:
            execution.outcome = "timeout"
            execution.error = str(exc)
        except _InvalidOutputError as exc:
            execution.outcome = "invalid_output"
            execution.error = str(exc)
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except BaseException as exc:  # e.g., `SystemExit` of a hook
            execution.outcome = "error"
            execution.error = sanitize_error(exc)
            logger.warning(
                "Plugin %s failed in step %s (%s): %s",
                alternative.plugin,
                step.id,
                phase,
                describe_error(exc),
            )
        self._finish(execution, started, ctx)
        if execution.outcome != "ok":
            return execution, None
        self._states[alternative.plugin] = state
        if ctx._retry_requested:  # counts only for successful calls
            self._retry_requested = True
        execution.changes = self._describe_changes(phase, value, output)
        return execution, output

    def _describe_changes(self, phase: str, before: Any, after: Any) -> dict[str, Any]:
        """Describe the changes of a call within the run's size budget.

        Never raises: records must not fail requests, which backends may
        have accepted already.

        Args:
            phase: Phase.
            before: Input of the call.
            after: Committed output of the call.

        Returns:
            Changes (cf. :py:func:`foca.plugins.provenance.describe_changes`);
            without paths, and `truncated: true`, once the paths of the run
            exceed :py:data:`foca.plugins.provenance.MAX_RUN_CHANGES_SIZE`
            bytes; `error: internal` if they cannot be described.
        """
        try:
            changes = describe_changes(
                phase, before, after, self.host.conf.provenance.secret_headers
            )
            size = len(json.dumps(changes.get("paths", [])).encode())
        except Exception:
            logger.exception("Changes of a %s hook not described", phase)
            return {"error": "internal"}
        if self._changes_size + size > MAX_RUN_CHANGES_SIZE:
            changes["paths"] = []
            changes["truncated"] = True
        else:
            self._changes_size += size
        return changes

    @staticmethod
    def _finish(execution: Execution, started: float, ctx: Context) -> None:
        """Complete the record of a call and close its HTTP client.

        Args:
            execution: Record.
            started: `time.monotonic()` value at the start of the call.
            ctx: Context of the call.
        """
        if ctx.http is not None:  # always set by the engine
            ctx.http.close()
        execution.duration_ms = round((time.monotonic() - started) * 1000, 3)
        execution.annotations = dict(ctx.annotations)


__all__ = [
    "MAX_VIA_LENGTH",
    "Attempt",
    "AttemptRecord",
    "Execution",
    "ForwardTimeout",
    "GatewayError",
    "InvalidSelection",
    "InvalidVia",
    "LoopDetected",
    "NoBackendAvailable",
    "NotAccepted",
    "OutcomeUnknown",
    "PipelineFailed",
    "PipelineRejected",
    "PipelineRun",
    "PluginHost",
    "ResolvedAlternative",
    "ResolvedPipeline",
    "ResolvedStep",
    "default_outbound",
    "describe_error",
    "sanitize_error",
]
