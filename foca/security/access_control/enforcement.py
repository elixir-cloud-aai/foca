"""Enforcement of access control policies and helpers for managing them."""

import inspect
import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import TYPE_CHECKING, Any, Literal

from casbin import Enforcer
from casbin.model import Model
from connexion.exceptions import BadRequestProblem
from connexion.operations import AbstractOperation
from connexion.resolver import Resolution, Resolver
from flask import Flask, Response, current_app, g

from foca.api.routes import _match_rule
from foca.audit import log as audit_log
from foca.config.access import get_config
from foca.context import _get_request_key, current_request
from foca.errors import Forbidden, InvalidFieldsProblem, RequestValidationProblem
from foca.security.access_control.constants import (
    CLIENT_PREFIX,
    GROUP_PREFIX,
    SUBJECT_TYPE_PREFIXES,
)
from foca.security.access_control.enforcer_cache import (
    EnforcerCache,
    ResourceRoleManager,
    get_resource_role_ptypes,
)
from foca.security.access_control.foca_casbin_adapter.adapter import Adapter
from foca.security.access_control.foca_casbin_adapter.casbin_rule import (
    validate_rule,
    validate_rule_value,
)
from foca.security.resolvers import _normalize_resolver
from foca.utils.logging import _UNKNOWN_ROUTE, escape_log_value

if TYPE_CHECKING:  # import cycle
    from foca.models.config import AccessControlConfig, ServiceClientConfig

logger = logging.getLogger(__name__)

# Rules of an audit event of revoking all roles on a resource
_MAX_RULES_PER_AUDIT_EVENT = 50

# Policy type of resource-scoped role rules: subject, role, resource
RESOURCE_ROLE_PTYPE = "g2"

# Key of the app config marking that loaded resource-scoped roles were
# checked for roles that are subjects
_SUBJECT_ROLES_CHECKED_KEY = "FOCA_ACCESS_CONTROL_SUBJECT_ROLES_CHECKED"
_subject_roles_check_lock = threading.Lock()

# Key of the app's extensions holding the app's enforcer cache
_ENFORCER_CACHE_KEY = "foca_enforcer_cache"
_enforcer_cache_lock = threading.Lock()

# Attribute marking the wrappers of `enforce_access_control()`
_ENFORCING_ATTRIBUTE = "_foca_enforces_access_control"
# Attribute of `flask.g` holding the key of the request that policies allowed
# (cf. `foca.context._get_request_key()`); the app context can outlive a
# request
_ENFORCED_MARK = "_foca_access_control_enforced"

SubjectType = Literal["user", "group", "client"]
"""Types of subjects of resource role helpers: users, groups or service clients."""


def _get_access_control_config() -> "AccessControlConfig":
    """Get access control configuration of current app."""
    return get_config().security.access_control


def _get_claims() -> dict[str, Any]:
    """Get claims of the validated token of the current request.

    Returns:
        Claims of the token validated for the current request, not copied, or
        an empty dictionary if there are none (cf.
        :py:func:`foca.security.auth.current_claims`).
    """
    # Import cycle: `models.config` -> `access_control` -> here -> `auth`
    from foca.security.auth import _get_claims  # noqa: PLC0415

    return _get_claims()


def get_current_claims() -> dict[str, Any]:
    """Get the claims of the current request.

    Same as :py:func:`foca.security.auth.current_claims`.

    Returns:
        Copy of the claims of the token validated for the current request
        (including claims added from the user info, if configured), or an
        empty dictionary if there is none.
    """
    from foca.security.auth import current_claims  # noqa: PLC0415 (import cycle)

    return current_claims()


def get_current_subject() -> str | None:
    """Get subject of the current request.

    Returns:
        Value of the claim configured via `access_control.claim_identity`
        (default: `auth.claim_identity`) of the validated token of the
        current request, namespaced by its issuer
        (`<namespace>|<subject>`, by default with the issuer as namespace,
        unless the issuer keeps its subjects bare; cf.
        :py:func:`foca.security.auth.namespace_subject`), or
        `None` if not available, or if it cannot be namespaced. The value
        is returned without `access_control.subject_prefix`.
    """
    from foca.security.auth import namespace_subject  # noqa: PLC0415 (import cycle)

    claim = _get_access_control_config().claim_identity
    if claim is None:
        claim = get_config().security.auth.claim_identity
    claims = _get_claims()
    subject = claims.get(claim)
    if subject is None:
        return None
    return namespace_subject(str(subject), claims.get("iss"))


def _get_subject_prefix(subject_type: SubjectType) -> str:
    """Get prefix of subjects of a type, as used in policy rules.

    Args:
        subject_type: Type of subjects: `user` for user identifiers (prefixed
            with `access_control.subject_prefix`), `group` for group claim
            values (prefixed with `group:`) or `client` for client IDs of
            service clients (prefixed with `client:`).

    Returns:
        Prefix of subjects of the type.

    Raises:
        ValueError: The subject type is not supported.
    """
    if subject_type == "user":
        return _get_access_control_config().subject_prefix
    if subject_type == "group":
        return GROUP_PREFIX
    if subject_type == "client":
        return CLIENT_PREFIX
    raise ValueError(
        f"Unsupported subject type '{subject_type}': expected 'user', 'group' "
        "or 'client'"
    )


def _prefix_subject(subject: str, subject_type: SubjectType = "user") -> str:
    """Add prefix of a subject type to a subject, as used in policy rules."""
    return f"{_get_subject_prefix(subject_type)}{subject}"


def _get_current_service_client() -> "ServiceClientConfig | None":
    """Get the service client of the current request.

    Returns:
        Service client (cf. `auth.service_clients`) if the validated token of
        the current request is a service token (cf.
        :py:func:`foca.security.auth.get_service_client`), otherwise `None`.
    """
    from foca.security.auth import get_service_client  # noqa: PLC0415 (import cycle)

    claims = _get_claims()
    if not claims:
        return None
    return get_service_client(claims=claims, conf=get_config().security.auth)


def get_current_client() -> str | None:
    """Get the service client of the current request.

    Use this, for example, to make a service client the owner of a resource it
    creates (with `subject_type="client"`, cf. :py:func:`add_resource_role`),
    unless it acts for a user (cf. :py:func:`get_on_behalf_of_user`).

    Returns:
        Client ID of the service client (cf. `auth.service_clients`) if the
        validated token of the current request is a service token, otherwise
        `None` (for example, for user tokens, also of service clients).
    """
    client = _get_current_service_client()
    return None if client is None else client.client_id


def get_on_behalf_of_user(user: str | None = None) -> str | None:
    """Get the user that the service client of the current request acts for.

    Service clients allowed to (cf. `auth.service_clients[].on_behalf_of`)
    may name the user they act for, in the header configured via
    `auth.on_behalf_of_header` or in a value that the app passes (for example,
    from a request field), so that the app can, for example, make that user the
    owner of a resource the client creates. Other callers must not name
    users; their requests are rejected rather than the named user ignored,
    so that clients notice. FOCA does not check whether the named user
    exists or consented; the service client is trusted to name the user
    whose request it handles.

    Args:
        user: User identifier named by the caller (for example, from a request
            field). If `None`, the value of the header configured via
            `auth.on_behalf_of_header`, if any, is used.

    Returns:
        Named user identifier, without `access_control.subject_prefix`,
        namespaced by the issuer of the service client (cf.
        :py:func:`get_current_subject`), as service clients
        name users of their issuer; or `None` if the caller names no user.

    Raises:
        foca.errors.RequestValidationProblem: The named user is not a
            string, is empty or blank, has surrounding whitespace, cannot
            be namespaced (cf.
            :py:func:`foca.security.auth.namespace_subject`), or, prefixed
            with `access_control.subject_prefix`, is not a valid value of
            policy rules (cf.
            :py:func:`validate_rule_value`, for example, as it contains a comma
            or line break); for a user
            named in the header, an
            :py:class:`foca.errors.InvalidFieldsProblem` that names the
            header, but not the user.
        foca.errors.Forbidden: The caller names a user, but is not a
            service client allowed to act for users.
    """
    header: str | None = None
    if user is None:
        header = get_config().security.auth.on_behalf_of_header
        if header is None or _get_request_key() is None:
            return None
        user = current_request().headers.get(header)
        if user is None:
            return None
    client = _get_current_service_client()
    if client is None or not client.on_behalf_of:
        # Without the user, a value of the client
        logger.info(
            "Request naming a user rejected: not a service client allowed "
            "to act for users"
        )
        raise Forbidden(description="Only allowed service clients may act for users")
    # Values passed by the app may come from request fields of any type
    if not isinstance(user, str) or not user.strip():
        raise _invalid_user("The user acted for must not be empty", header)
    if user != user.strip():
        raise _invalid_user(
            "The user acted for must not have surrounding whitespace", header
        )
    from foca.security.auth import (  # noqa: PLC0415 (import cycle)
        get_client_issuer,
        namespace_subject,
    )

    auth = get_config().security.auth
    namespaced = namespace_subject(user, get_client_issuer(client, auth), auth)
    if namespaced is None:
        # Service clients have a trusted issuer (cf. AuthConfig), so only
        # bare users that look namespaced cannot be identified
        raise _invalid_user(
            "The user acted for cannot be identified: users of issuers with "
            "bare subjects must not contain '|' if other issuers' subjects are "
            "namespaced",
            header,
        )
    # As policy rules, e.g. of owners (cf. `add_owner`), which would fail
    # with a server error otherwise; the messages quote no values
    try:
        validate_rule_value(_prefix_subject(namespaced))
    except ValueError as exc:
        raise _invalid_user(
            f"The user acted for cannot be stored in policy rules: {exc}", header
        ) from None
    logger.debug(
        "Service client '%s' acts for user '%s'",
        escape_log_value(client.client_id),
        escape_log_value(namespaced),
    )
    return namespaced


def _invalid_user(detail: str, header: str | None) -> BadRequestProblem:
    """Describe an invalid user acted for, without the user.

    Args:
        detail: Description of the problem, without the user.
        header: Header that named the user, if any; otherwise, the app
            passed the user, from a field that FOCA doesn't know.

    Returns:
        Invalid field of the header, so that clients learn what to fix also
        without `exceptions.validation_reasons`; without a header, a request
        validation problem with the description.
    """
    if header is None:
        return RequestValidationProblem(detail=detail)
    from foca.errors.fields import FieldError  # noqa: PLC0415 (import cycle)

    return InvalidFieldsProblem(
        [FieldError(detail=detail, code="invalid-value", parameter=header)]
    )


def _get_current_identity_and_roles() -> tuple[list[str], list[str]]:
    """Get the identity and the roles of the current request, for policies.

    Returns:
        The identity: for service tokens (cf. :py:func:`get_current_client`),
        the client ID prefixed with `client:`; for other tokens, the subject
        (cf. :py:func:`get_current_subject`) prefixed with
        `access_control.subject_prefix`, if identified (otherwise none).
        And the roles: the role of the service client
        (`access_control.client_mapping`), if mapped, followed by the roles
        from group claims (cf. :py:func:`get_current_groups`), without
        duplicates.
    """
    client = _get_current_service_client()
    roles: list[str] = []
    if client is None:
        subject = get_current_subject()
        identity = [] if subject is None else [_prefix_subject(subject)]
    else:
        identity = [_prefix_subject(client.client_id, "client")]
        mapping = _get_access_control_config().client_mapping or {}
        if client.client_id in mapping:
            roles.append(mapping[client.client_id])
    return identity, list(dict.fromkeys([*roles, *get_current_groups()]))


def _get_current_policy_subjects() -> list[str]:
    """Get the subjects of the current request as used in policy rules.

    Returns:
        The identity of the current request, followed by its roles (cf.
        :py:func:`_get_current_identity_and_roles`), without duplicates.
    """
    identity, roles = _get_current_identity_and_roles()
    return list(dict.fromkeys([*identity, *roles]))


def _has_global_roles(enforcer: Enforcer) -> bool:
    """Check whether the model of an enforcer defines global roles (`g`).

    Args:
        enforcer: Casbin enforcer.

    Returns:
        Whether the model has a role definition `g`.
    """
    return "g" in enforcer.get_model().model.get("g", {})


def get_current_roles() -> list[str]:
    """Get the roles of the current request, as access control applies them.

    Use this, for example, to restrict features of an app to roles, consistently
    with the policies (cf. :py:func:`is_permitted`).

    Returns:
        The role of the service client (`access_control.client_mapping`),
        if mapped, and the roles from group claims (cf.
        :py:func:`get_current_groups`), followed by the roles that global
        role rules (`g`, for example, `g, user:alice, admin`) grant to the
        identity or these roles, also transitively, if access control is
        enabled and its model defines global roles; without duplicates.
        Empty if the request has neither a user nor a service client
        (for example, a token without the identity claim).

    Raises:
        pymongo.errors.PyMongoError: The stored rules could not be read.
    """
    identity, roles = _get_current_identity_and_roles()
    if not identity:
        # As for `is_admin()`: unidentified callers have no roles (access
        # control refuses them, cf. `is_permitted()`)
        return []
    if not _get_access_control_config().enabled:
        return roles
    subjects = [*identity, *roles]
    granted: list[str] = []
    with locked_enforcer() as enforcer:
        if _has_global_roles(enforcer):
            # Global roles only (not, e.g., resource-scoped roles or object
            # groups of other role definitions), within Casbin's maximum
            # hierarchy level, as enforcement applies them
            role_manager = enforcer.get_role_manager()
            queue = list(subjects)
            while queue:
                for role in role_manager.get_roles(queue.pop(0)):
                    if role not in granted:
                        granted.append(role)
                        queue.append(role)
            granted = [
                role
                for role in granted
                if any(role_manager.has_link(subject, role) for subject in subjects)
            ]
    # Rules may lead back to the identity (e.g., `g, admin, user:alice`),
    # which is no role
    return [role for role in dict.fromkeys([*roles, *granted]) if role not in identity]


def get_claim_groups(issuer: Any) -> str | None:
    """Get the group claim of the tokens of an issuer.

    Args:
        issuer: Issuer (`iss` claim); any value, as claims are untyped.

    Returns:
        The `claim_groups` of the issuer's settings in `auth.issuers`, or by
        default (also for untrusted issuers) `access_control.claim_groups`;
        `None` if no group claim applies (for example, an empty `claim_groups` of
        the issuer).
    """
    claim_groups = _get_access_control_config().claim_groups
    if isinstance(issuer, str):
        conf = get_config().security.auth.get_issuer_configs().get(issuer)
        if conf is not None and conf.claim_groups is not None:
            claim_groups = conf.claim_groups
    return claim_groups or None


def get_current_group_values() -> list[str]:
    """Get values of the group claim of the current request.

    Use this, for example, to only let users grant roles to groups they are members
    of (cf. :py:func:`add_resource_role`).

    Returns:
        Values of the group claim of the validated token of the current
        request (`claim_groups` of its issuer, by default
        `access_control.claim_groups`; cf. :py:func:`get_claim_groups`), as
        is, i.e., neither mapped nor prefixed, and without duplicates. Empty
        if the claim is not configured or not available, or if its value is
        neither a string nor a list.
    """
    claims = _get_claims()
    claim_groups = get_claim_groups(claims.get("iss"))
    if claim_groups is None:
        return []
    values = claims.get(claim_groups, [])
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(str(value) for value in values))


def _get_mapped_roles() -> list[str]:
    """Get the roles that the group claim values of the current request map to.

    Returns:
        Roles of `access_control.group_mapping` of the values of the group
        claim (cf. :py:func:`get_current_group_values`), including opt-in
        roles that the request does not ask for, without duplicates.
    """
    mapping = _get_access_control_config().group_mapping or {}
    return list(
        dict.fromkeys(
            mapping[value] for value in get_current_group_values() if value in mapping
        )
    )


def _get_requested_roles() -> set[str]:
    """Get the roles that the current request asks for.

    Returns:
        Roles listed in the header `access_control.opt_in_header` (comma
        separated, also in several header lines), or none if no opt-in
        roles are configured or there is no request.
    """
    conf = _get_access_control_config()
    if not conf.opt_in_roles or _get_request_key() is None:
        return set()
    return {
        role.strip()
        for value in current_request().headers.getlist(conf.opt_in_header)
        for role in value.split(",")
        if role.strip()
    }


def get_available_opt_in_roles() -> list[str]:
    """Get the opt-in roles that the subject of the current request may use.

    Use this, for example, to let a `/me` endpoint report whether a user may switch
    to admin mode, together with :py:func:`get_active_opt_in_roles`.

    Returns:
        Roles of `access_control.opt_in_roles` that the group claim values
        of the current request map to (`access_control.group_mapping`),
        whether or not the request asks for them, in the order of
        `opt_in_roles`.
    """
    mapped = _get_mapped_roles()
    return [
        role for role in _get_access_control_config().opt_in_roles if role in mapped
    ]


def get_active_opt_in_roles() -> list[str]:
    """Get the opt-in roles that apply to the current request.

    Returns:
        Opt-in roles that the subject may use (cf.
        :py:func:`get_available_opt_in_roles`) and that the request asks for
        in the header `access_control.opt_in_header`, in the order of
        `access_control.opt_in_roles`. Asking for other roles has no effect.
    """
    requested = _get_requested_roles()
    return [role for role in get_available_opt_in_roles() if role in requested]


def get_current_groups() -> list[str]:
    """Get roles of the subject of the current request from group claims.

    Returns:
        Values of the claim configured via `access_control.claim_groups` of
        the validated token of the current request (cf.
        :py:func:`get_current_group_values`), mapped to roles via
        `access_control.group_mapping`, if set; opt-in roles
        (`access_control.opt_in_roles`) only if the request asks for them
        (cf. :py:func:`get_active_opt_in_roles`). Values without a mapping
        are dropped if a mapping is set. Without a mapping, values are
        prefixed with `group:` (for example, `group:vo-members`), so that they
        cannot collide with role names. If a mapping and
        `access_control.keep_group_subjects` are set, all values are
        additionally returned with that prefix, after the mapped roles.
    """
    conf = _get_access_control_config()
    values = get_current_group_values()
    groups = []
    if conf.group_mapping is not None:
        active = set(get_active_opt_in_roles())
        opt_in = set(conf.opt_in_roles)
        groups = [
            role for role in _get_mapped_roles() if role not in opt_in or role in active
        ]
    if conf.group_mapping is None or conf.keep_group_subjects:
        groups.extend(_prefix_subject(value, "group") for value in values)
    return list(dict.fromkeys(groups))


def grants_opt_in_role(
    subject: str, role: str, opt_in_roles: Iterable[str] | None = None
) -> bool:
    """Check whether a role rule grants an opt-in role.

    Rules must not grant opt-in roles to any subject, also not to other
    opt-in roles: the role would then apply without opt-in, or with the
    opt-in of another role, which :py:func:`get_active_opt_in_roles` would
    not report. Role rules are those of policy types `g*` (for example, `g`,
    `g2`), whose first values are a subject and a role. Object groupings of
    other models (for example, `g2` of `default_model.conf`) are checked alike, so
    they must not use names of opt-in roles.

    Args:
        subject: Subject of the rule (for example, `user:alice` or a role); not
            used, as no subject may be granted an opt-in role.
        role: Role that the rule grants.
        opt_in_roles: Opt-in roles; default to `access_control.opt_in_roles`
            of the current app.

    Returns:
        Whether `role` is an opt-in role.
    """
    del subject  # any subject
    if opt_in_roles is None:
        opt_in_roles = _get_access_control_config().opt_in_roles
    return role in opt_in_roles


def register_opt_in_header(app: Flask, header: str) -> None:
    """Mark responses as depending on the header of opt-in roles.

    Responses then have the header in `Vary`, so that caches do not serve
    a response to a request that asked for opt-in roles (e.g., admin
    views) to one that did not, or vice versa.

    Args:
        app: Flask app.
        header: Header of opt-in roles (`access_control.opt_in_header`).
    """

    def _vary(response: Response) -> Response:
        response.vary.add(header)
        return response

    app.after_request(_vary)


def _warn_opt_in_grants(enforcer: Enforcer) -> None:
    """Warn about loaded role rules that grant opt-in roles without opt-in.

    Args:
        enforcer: Casbin enforcer with loaded policy rules.
    """
    if not _get_access_control_config().opt_in_roles:
        return
    for ptype in enforcer.get_model().model.get("g", {}):
        for rule in enforcer.get_named_grouping_policy(ptype):
            if len(rule) >= 2 and grants_opt_in_role(rule[0], rule[1]):
                # Values are quoted, so that they cannot forge log lines
                logger.warning(
                    "Policy rule (%s, %r, %r, ...) grants the opt-in role %r "
                    "to %r, which then has it without asking for it. Revoke "
                    "it via the permissions API and map groups to the role "
                    "instead.",
                    ptype,
                    rule[0],
                    rule[1],
                    rule[1],
                    rule[0],
                )


def _warn_subject_like_roles(enforcer: Enforcer) -> None:
    """Warn about loaded resource-scoped roles that are subjects.

    Granting a subject a resource-scoped role that is itself a subject
    (e.g., `g2, user:alice, group:auditors, /services/1`) gives it the
    rights of that subject on the resource, as Casbin resolves roles
    transitively. Such rules are rejected by :py:func:`add_resource_role`,
    but may have been stored before, or directly. They are not removed
    automatically. Role rules that grant opt-in roles without opt-in (cf.
    :py:func:`grants_opt_in_role`), e.g., stored before the roles were made
    opt-in, are warned about, too. Checked on the first policy load of each
    app instance (per worker process), on the policy rules already loaded
    by `enforcer`, i.e., without accessing the database.

    Args:
        enforcer: Casbin enforcer with loaded policy rules.
    """
    # Locked, so that concurrent first requests do not warn twice
    with _subject_roles_check_lock:
        checked = current_app.config.get(_SUBJECT_ROLES_CHECKED_KEY, False)
        current_app.config[_SUBJECT_ROLES_CHECKED_KEY] = True
    if checked:
        return
    _warn_opt_in_grants(enforcer)
    prefixes = (_get_subject_prefix("user"), *SUBJECT_TYPE_PREFIXES.values())
    for ptype in get_resource_role_ptypes(enforcer.get_model()):
        for subject, role, resource in enforcer.get_named_grouping_policy(ptype):
            if role.startswith(prefixes):
                # Values are quoted, so that they cannot forge log lines
                logger.warning(
                    "Policy rule (%s, %r, %r, %r) grants a role that is a "
                    "subject, giving %r the rights of %r on %r. Revoke it, if "
                    "not intended, via `remove_resource_role()` or the "
                    "permissions API.",
                    ptype,
                    subject,
                    role,
                    resource,
                    subject,
                    role,
                    resource,
                )


def _get_enforcer_cache() -> EnforcerCache:
    """Get the enforcer cache of the current app instance.

    Returns:
        Cache of the app's enforcer; created on first use, and again if the
        app's model, adapter or `access_control.resource_roles_cover_subpaths`
        changed since.
    """
    model = current_app.config["CASBIN_MODEL"]
    adapter = _get_adapter()
    conf = _get_access_control_config()
    cover_subpaths = conf.resource_roles_cover_subpaths
    cover_custom_methods = conf.resource_roles_cover_custom_methods
    with _enforcer_cache_lock:
        cache = current_app.extensions.get(_ENFORCER_CACHE_KEY)
        if not isinstance(cache, EnforcerCache) or not cache.is_for(
            model, adapter, cover_subpaths, cover_custom_methods
        ):
            cache = EnforcerCache(model, adapter, cover_subpaths, cover_custom_methods)
            current_app.extensions[_ENFORCER_CACHE_KEY] = cache
    return cache


@contextmanager
def locked_enforcer() -> Iterator[Enforcer]:
    """Use the Casbin enforcer of the app, with current policies.

    The enforcer is shared by the threads of the app instance (for example, of a
    gunicorn worker) and updated when stored policy rules change, so it is
    used while holding a lock: other threads wait for the lock to use the
    enforcer meanwhile. Use it briefly, for example, without waiting for other
    services. Do not store it for later use, and do not change it
    directly; change policy rules via the adapter (for example, via FOCA's
    helpers), which records the changes for all app instances.

    Before the enforcer is used, the changes of stored rules made since the
    last use (for example, via FOCA's helpers, the permissions API, or another app
    instance) are applied, so that a rule granted or revoked applies from
    the next use in any app instance. Rules changed in the database
    directly are only noticed after
    :py:meth:`foca.security.access_control.foca_casbin_adapter.adapter.Adapter.mark_changed`.

    If `access_control.resource_roles_cover_subpaths` is set, roles of
    resource-scoped role definitions (with three fields, for example,
    `g2 = _, _, _`) also apply to sub-paths of the resource path they were
    granted on. When policies are first loaded, a warning is logged for
    each stored resource-scoped role that is a subject (cf.
    :py:func:`add_resource_role`).

    Yields:
        Casbin enforcer for the app's model with the policies stored in the
        app's access control database.

    Raises:
        pymongo.errors.PyMongoError: The stored rules could not be read.
    """
    cache = _get_enforcer_cache()
    with cache.lock:
        enforcer = cache.get_enforcer()
        _warn_subject_like_roles(enforcer)
        yield enforcer


def enforce_access_control(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator enforcing access control policies on a controller.

    The subject (cf. :py:func:`get_current_subject`), prefixed with
    `access_control.subject_prefix`, and any roles derived from its group
    claims (cf. :py:func:`get_current_groups`) are checked
    against the request path and HTTP method. Access is granted if any of
    them is allowed.

    Args:
        fn: The function to be decorated.

    Returns:
        The decorated function.

    Raises:
        foca.errors.Unauthorized: The subject could not be
            identified.
        foca.errors.Forbidden: The subject is not allowed to access
            the resource, or it is not a valid value for policy rules (cf.
            :py:func:`validate_rule_value`).
    """

    @wraps(fn)
    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        if not is_permitted():
            raise Forbidden
        setattr(g, _ENFORCED_MARK, _get_request_key())
        return fn(*args, **kwargs)

    setattr(_wrapper, _ENFORCING_ATTRIBUTE, True)
    return _wrapper


def _enforces_access_control(fn: Callable[..., Any]) -> bool:
    """Check whether a function enforces access control policies.

    Args:
        fn: Function, e.g., the view function of a route.

    Returns:
        Whether the function is a wrapper of :py:func:`enforce_access_control`,
        or wraps one (via `functools.wraps()`, e.g., Connexion's decorators).
    """

    def _is_enforcing(function: Callable[..., Any]) -> bool:
        return getattr(function, _ENFORCING_ATTRIBUTE, False) is True

    return _is_enforcing(inspect.unwrap(fn, stop=_is_enforcing))


def is_permitted() -> bool:
    """Check whether the current request is allowed by the policies.

    The subject (cf. :py:func:`get_current_subject`), prefixed with
    `access_control.subject_prefix`, and any roles derived from its group
    claims (cf. :py:func:`get_current_groups`) are checked against the
    request path and HTTP method. For service tokens (cf.
    :py:func:`get_current_client`), the client ID, prefixed with `client:`,
    and the role of the client (`access_control.client_mapping`), if mapped,
    are checked instead of the prefixed subject.

    Returns:
        `True` if the subject or any of its roles is allowed to access the
        resource, `False` if not, or if the subject is not a valid value for
        policy rules (cf. :py:func:`validate_rule_value`).

    Raises:
        foca.errors.Unauthorized: The subject of a token that is not
            a service token could not be identified.
    """
    client = _get_current_service_client()
    # Service tokens are identified by their client, also if they lack the
    # identity claim of access control (e.g., a claim only users have)
    subject = get_current_subject() if client is None else client.client_id
    if subject is None:
        from foca.security.auth import _unauthorized  # noqa: PLC0415 (import cycle)

        # No `invalid_token` error code for validated tokens lacking the
        # identity claim, as clients cannot get tokens with the claim by
        # logging in again
        raise _unauthorized("Subject could not be identified", invalid_token=False)
    request = current_request()
    return _is_permitted_on(subject, request.path, request.method, request.route)


def _is_permitted_on(
    subject: str,
    path: str,
    method: str,
    route: str | None,
    denied_level: int = logging.INFO,
) -> bool:
    """Check whether the current caller is allowed by the policies on a path.

    Denials are logged at `denied_level` with the route rather than the path,
    which holds values of the request (e.g., path parameters); the path is
    logged at `DEBUG` only.

    Args:
        subject: Identified subject or client of the current caller, for logs.
        path: Request path, not percent-encoded.
        method: HTTP method.
        route: Path template of the operation serving the path, for logs, or
            `None` if no operation serves it.
        denied_level: Level of the log message if the caller is denied.

    Returns:
        `True` if the identity of the caller or any of its roles is allowed
        to access the path, `False` if not, or if the identity is not a valid
        value for policy rules (cf. :py:func:`validate_rule_value`).
    """
    subjects = _get_current_policy_subjects()
    try:
        validate_rule_value(subjects[0])
    except ValueError as exc:
        logger.info("Access denied: invalid subject: %s", exc)
        return False
    with locked_enforcer() as enforcer:
        granted = next(
            (
                _subject
                for _subject in subjects
                if enforcer.enforce(_subject, path, method)
            ),
            None,
        )
    # Escaped, so that request paths and claims cannot forge log lines
    _request = escape_log_value(f"{method} {path}")
    if granted is not None:
        logger.debug(
            "Access granted: %s to '%s' as '%s'",
            _request,
            escape_log_value(subject),
            escape_log_value(granted),
        )
        return True
    logger.log(
        denied_level,
        "Access denied: %s to '%s'",
        escape_log_value(f"{method} {_UNKNOWN_ROUTE if route is None else route}"),
        escape_log_value(subject),
    )
    logger.debug(
        "Path of the denied request: %s to '%s'", _request, escape_log_value(subject)
    )
    return False


def is_permitted_for(path: str, method: str = "GET") -> bool:
    """Check whether the current caller may access another path.

    The decision of policies for a request with the token and the opt-in
    roles of the current request (cf. :py:func:`is_permitted`) to another
    path, for example, for showing only what a caller may open. The route of the
    path decides whether policies apply: if it doesn't enforce them (for example,
    public operations, those that set `x-foca-access-control: false` and
    self-service ones), the caller is permitted. This is a decision of
    policies only: operations that don't enforce policies may still require
    a token, and controllers may check more. `OPTIONS` requests that Flask
    answers itself are permitted, as no policy applies to them.

    The caller is who the current operation validated: on public operations
    (`security: []`), tokens aren't validated, so callers count as anonymous;
    use optional authentication (for example, `[{bearerAuth: []}, {}]`) there.
    Denials are logged as `DEBUG`, as no request was denied. Each call on a
    route enforcing policies checks for changes of rules in the database, so
    avoid calling it for many resources in one request.

    Can also be called without a request, for example, on startup, in an app
    context: there is no caller then.

    Args:
        path: Request path, not percent-encoded, including the base path of
            the API (cf. :py:func:`foca.utils.urls.get_resource_path`).
        method: HTTP method, in any case.

    Returns:
        `True` if the route of the path and method doesn't enforce policies,
        or if they allow the caller (cf. :py:func:`is_permitted`); `False`
        if they don't, if the caller can't be identified (for example, without a
        token), or if no route serves the path and method directly (for example,
        if it would redirect, or the method is empty and the path doesn't
        start with one slash).
    """
    method = method.upper()
    found = _match_rule(path, method)
    if found is None:
        return False
    (route, _), automatic = found
    if automatic or not _enforces_access_control(route.function):
        return True
    client = _get_current_service_client()
    subject = get_current_subject() if client is None else client.client_id
    if subject is None:
        return False
    return _is_permitted_on(
        subject, path, method, route.path, denied_level=logging.DEBUG
    )


def _requires_authentication(security: list[dict[str, Any]] | None) -> bool:
    """Check whether security requirements require authentication.

    Args:
        security: Effective security requirements of an operation.

    Returns:
        `True` if there are security requirements and none of the
        alternatives is empty; an empty alternative (e.g., `[{}]`) allows
        anonymous access.
    """
    if not security:
        return False
    return all(security)


class AccessControlResolver(Resolver):
    """Connexion resolver enforcing access control policies.

    Resolved functions are wrapped with :py:func:`enforce_access_control`.
    As Connexion's security handlers wrap the resolved functions, policies are
    enforced after token validation. Whether to enforce policies is decided
    for each operation as resolved by Connexion, i.e., with references
    resolved and security requirements inherited from the specification.

    Args:
        resolver: Resolver to resolve functions with (any object with a
            `resolve()` method), or a function resolving operation
            identifiers to functions, as accepted by Connexion. Defaults to
            Connexion's default resolver.
        enforce_all: Whether to enforce policies on all operations. If
            `False`, policies are only enforced on operations that require
            authentication and do not set `x-foca-access-control: false`.
        self_service: Whether to leave enforcement to the controllers of
            operations that set `x-foca-self-service: true`, even if
            `enforce_all` is set. Such controllers must restrict access
            themselves (e.g., via :py:func:`is_permitted`).

    Attributes:
        resolver: Resolver to resolve functions with.
        enforce_all: Whether to enforce policies on all operations.
        self_service: Whether to leave enforcement to the controllers of
            operations that set `x-foca-self-service: true`.
    """

    def __init__(
        self,
        resolver: Resolver | Callable[..., Any] | None = None,
        enforce_all: bool = False,
        self_service: bool = False,
    ):
        """Construct resolver."""
        super().__init__()
        self.resolver = _normalize_resolver(resolver)
        self.enforce_all = enforce_all
        self.self_service = self_service

    def _is_enforced(self, operation: AbstractOperation) -> bool:
        """Check whether to enforce policies on an operation.

        Args:
            operation: Connexion operation.

        Returns:
            Whether to enforce policies on the operation.
        """
        # Connexion only exposes vendor extensions via the operation object
        if (
            self.self_service
            and operation._operation.get("x-foca-self-service") is True
        ):
            return False
        if self.enforce_all:
            return True
        if operation._operation.get("x-foca-access-control") is False:
            return False
        return _requires_authentication(operation.security)

    def resolve(self, operation: AbstractOperation) -> Resolution:
        """Resolve operation and wrap function with policy enforcement.

        Args:
            operation: Connexion operation to resolve.

        Returns:
            Resolution of the operation.
        """
        resolution = self.resolver.resolve(operation)
        if not self._is_enforced(operation):
            return resolution
        logger.debug(
            "Enforcing access control: %s %s", operation.method.upper(), operation.path
        )
        return Resolution(
            function=enforce_access_control(resolution.function),
            operation_id=resolution.operation_id,
        )


@contextmanager
def _resource_role_enforcer(ptype: str) -> Iterator[Enforcer]:
    """Use Casbin enforcer and check model for resource-scoped roles.

    Args:
        ptype: Policy type of resource-scoped role rules.

    Yields:
        Casbin enforcer (cf. :py:func:`locked_enforcer`).

    Raises:
        ValueError: The model does not define `ptype` as a role definition
            with three fields (subject, role, resource).
    """
    with locked_enforcer() as enforcer:
        _check_resource_role_model(ptype, enforcer.get_model())
        yield enforcer


def _get_role_rules(
    enforcer: Enforcer, ptype: str, field_index: int, *field_values: str
) -> list[list[str]]:
    """Get the role rules of an enforcer that match a filter.

    Args:
        enforcer: Casbin enforcer (cf. :py:func:`locked_enforcer`).
        ptype: Policy type of role rules.
        field_index: Index of the value that `field_values` start at.
        field_values: Values the rules have, starting at `field_index`.

    Returns:
        Values of the matching rules, as returned by Casbin's
        `get_filtered_named_grouping_policy()`, but looked up via the index
        of the role manager, if it has one for the filter (cf.
        :py:meth:`foca.security.access_control.enforcer_cache.ResourceRoleManager.get_rules`).
    """
    role_manager = enforcer.rm_map.get(ptype)
    if isinstance(role_manager, ResourceRoleManager):
        rules = role_manager.get_rules(field_index, *field_values)
        if rules is not None:
            return rules
    return enforcer.get_filtered_named_grouping_policy(
        ptype, field_index, *field_values
    )


def _check_resource_role_model(ptype: str, model: Model) -> None:
    """Check that a model defines resource-scoped roles.

    Args:
        ptype: Policy type of resource-scoped role rules.
        model: Casbin model.

    Raises:
        ValueError: The model does not define `ptype` as a role definition
            with three fields (subject, role, resource).
    """
    if ptype not in get_resource_role_ptypes(model):
        raise ValueError(
            f"Access control model does not define resource-scoped roles: "
            f"expected role definition '{ptype} = _, _, _'"
        )


def _get_resource_role_rule(
    subject: str,
    role: str,
    resource: str,
    ptype: str,
    subject_type: SubjectType,
    enforcer: Enforcer,
) -> list[str]:
    """Get and validate a resource-scoped role rule.

    Args:
        subject: Subject without prefix.
        role: Role.
        resource: Resource, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of the subject (cf. :py:func:`add_resource_role`).
        enforcer: Casbin enforcer.

    Returns:
        Values of the rule, with the subject prefixed according to its type.

    Raises:
        ValueError: The subject type is not supported, or the rule is not
            valid (cf.
            :py:func:`foca.security.access_control.foca_casbin_adapter.casbin_rule.validate_rule`).
    """
    rule = [_prefix_subject(subject, subject_type), role, resource]
    validate_rule(ptype, rule, enforcer.get_model())
    return rule


def _validate_grantable_role(role: str) -> None:
    """Ensure that a role to grant is not a subject.

    As Casbin resolves roles transitively, granting a subject a role that is
    a subject (e.g., `group:auditors`) would give it all roles of that
    subject.

    Args:
        role: Role to grant.

    Raises:
        ValueError: The role starts with `access_control.subject_prefix`,
            `group:` or `client:`, or it is an opt-in role
            (`access_control.opt_in_roles`), which subjects would then
            always have on the resource.
    """
    for prefix in [_get_subject_prefix("user"), *SUBJECT_TYPE_PREFIXES.values()]:
        if role.startswith(prefix):
            raise ValueError(
                f"Roles must not start with '{prefix}', the prefix of subjects"
            )
    if role in _get_access_control_config().opt_in_roles:
        raise ValueError(
            f"'{role}' is an opt-in role, which subjects would always have: "
            "map groups to it instead"
        )


def add_resource_role(
    subject: str,
    role: str,
    resource: str,
    ptype: str = RESOURCE_ROLE_PTYPE,
    subject_type: SubjectType = "user",
) -> bool:
    """Grant a subject a role on a resource.

    Requires a model with resource-scoped roles, i.e., a role definition
    `<ptype> = _, _, _` (for example, `g2` in `resource_role_model.conf`).

    Roles granted to a group apply to all subjects whose group claim
    (`access_control.claim_groups`) contains the group, if group claim
    values are used as subjects, i.e., if `access_control.group_mapping` is
    not set, or if `access_control.keep_group_subjects` is set; otherwise,
    a warning is logged, as the role would not apply. Which
    subjects may grant roles to which groups is up to the app (for example, only
    to groups they are members of, cf.
    :py:func:`get_current_group_values`).

    Args:
        subject: Subject to grant role to, without prefix: a user identifier
            (for example, as returned by :py:func:`get_current_subject`), a group
            claim value if `subject_type` is `group`, or a client ID of a
            service client if `subject_type` is `client` (for example, as returned
            by :py:func:`get_current_client`). It is prefixed with
            `access_control.subject_prefix`, `group:` or `client:`,
            respectively, in the rule.
        role: Role to grant (for example, `owner`).
        resource: Resource to grant role on, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of the subject: `user`, `group` or `client`.

    Returns:
        `True` if the role was granted, `False` if it already existed.

    Raises:
        ValueError: The model does not define resource-scoped roles, the
            subject is empty, the subject type is not supported, the role
            starts with `access_control.subject_prefix`, `group:` or
            `client:` (so that subjects cannot get the roles of other
            subjects through it), the role is an opt-in role, or
            the prefixed subject, role or resource is not a valid value for
            policy rules (cf.
            :py:func:`foca.security.access_control.foca_casbin_adapter.casbin_rule.validate_rule_value`).
    """
    with _resource_role_enforcer(ptype) as enforcer:
        rule = _validate_grantable_rule(
            subject, role, resource, ptype, subject_type, enforcer
        )
        added: bool = enforcer.add_named_grouping_policy(ptype, *rule)
    if added:
        audit_log(
            "resource_role.grant",
            resource,
            subject=subject,
            subject_type=subject_type,
            role=role,
            ptype=ptype,
        )
    return added


def _replace_resource_role(
    subject: str,
    role: str,
    resource: str,
    roles: list[str],
    ptype: str = RESOURCE_ROLE_PTYPE,
    subject_type: SubjectType = "user",
) -> bool:
    """Grant a subject a role on a resource, replacing some of its roles.

    Unlike revoking the other roles and then granting the role, the subject
    keeps a role throughout, and concurrent calls for the same subject and
    resource leave it with one of `roles` (cf.
    :py:meth:`foca.security.access_control.foca_casbin_adapter.adapter.Adapter.replace_role_rule`).
    Roles set via the app's configuration (`access_control.policies`) are
    kept, with a warning.

    Args:
        subject: Subject without prefix (cf. :py:func:`add_resource_role`).
        role: Role to grant.
        resource: Resource, i.e., its full request path.
        roles: Roles of the subject on the resource to replace.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of the subject: `user`, `group` or `client`.

    Returns:
        `True` if the role was granted, `False` if it already existed.

    Raises:
        ValueError: As for :py:func:`add_resource_role`.
    """
    with _resource_role_enforcer(ptype) as enforcer:
        rule = _validate_grantable_rule(
            subject, role, resource, ptype, subject_type, enforcer
        )
    adapter = _get_adapter()
    others = set(roles) - {role}
    for configured in adapter.get_filtered_rules(ptype, 2, resource, configured=True):
        if configured[0] == rule[0] and configured[1] in others:
            _warn_configured_rule(ptype, configured)
            others.discard(configured[1])
    # What the subject has now, read separately, as the change returns no more
    held = {
        stored[1]
        for stored in adapter.get_filtered_rules(ptype, 2, resource, configured=False)
        if stored[0] == rule[0]
    }
    added = adapter.replace_role_rule(ptype, rule, roles)
    # Also if the role was there: other roles may be gone, and it's granted anew
    audit_log(
        "resource_role.grant",
        resource,
        subject=subject,
        subject_type=subject_type,
        role=role,
        ptype=ptype,
        replacing=sorted(others & held),
        already_granted=not added,
    )
    return added


def _validate_grantable_rule(
    subject: str,
    role: str,
    resource: str,
    ptype: str,
    subject_type: SubjectType,
    enforcer: Enforcer,
) -> list[str]:
    """Get and validate a resource-scoped role rule to grant.

    Logs a warning if the role would not apply (cf.
    :py:func:`add_resource_role`).

    Args:
        subject: Subject without prefix (cf. :py:func:`add_resource_role`).
        role: Role to grant.
        resource: Resource, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of the subject.
        enforcer: Casbin enforcer (cf. :py:func:`_get_resource_role_enforcer`).

    Returns:
        Values of the rule, with the subject prefixed according to its type.

    Raises:
        ValueError: As for :py:func:`add_resource_role`.
    """
    # Only checked when granting roles, so that rules with empty subjects
    # (e.g., stored by previous versions) can still be revoked
    if not subject:
        raise ValueError("Subjects must not be empty")
    rule = _get_resource_role_rule(
        subject, role, resource, ptype, subject_type, enforcer
    )
    _validate_grantable_role(role)
    conf = _get_access_control_config()
    if (
        subject_type == "group"
        and conf.group_mapping is not None
        and not conf.keep_group_subjects
    ):
        # The values may come from clients (e.g., via the ownership API), so
        # they are logged at DEBUG only
        logger.warning(
            "Role granted to a group does not apply: group claim values are "
            "not used as subjects with 'access_control.group_mapping', unless "
            "'access_control.keep_group_subjects' is set"
        )
        logger.debug(
            "Role '%s' granted to group '%s' on '%s' does not apply",
            escape_log_value(role),
            escape_log_value(subject),
            escape_log_value(resource),
        )
    return rule


def remove_resource_role(
    subject: str,
    role: str,
    resource: str,
    ptype: str = RESOURCE_ROLE_PTYPE,
    subject_type: SubjectType = "user",
) -> bool:
    """Revoke a role of a subject on a resource.

    Args:
        subject: Subject to revoke role from, without prefix: a user
            identifier, a group claim value if `subject_type` is `group`, or a
            client ID if `subject_type` is `client`.
        role: Role to revoke (for example, `owner`).
        resource: Resource to revoke role on, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of the subject: `user`, `group` or `client`.

    Returns:
        `True` if the role was revoked, `False` if it did not exist or is
        set via the app's configuration (`access_control.policies`), in
        which case a warning is logged and the configured rule is kept, as
        it would be added again on the next start. All other stored copies
        of the rule are removed (for example, if it was stored twice by concurrent
        requests, or also added via the permissions API).

    Raises:
        ValueError: The model does not define resource-scoped roles, the
            subject type is not supported, or the prefixed subject, role or
            resource is not a valid value for policy rules. Unlike
            :py:func:`add_resource_role`, empty subjects and roles starting
            with `access_control.subject_prefix`, `group:` or `client:` are
            accepted, so that such rules (for example, stored before they were
            rejected) can be revoked.
    """
    # Subject and role checks of `add_resource_role()` do not apply here
    with _resource_role_enforcer(ptype) as enforcer:
        rule = _get_resource_role_rule(
            subject, role, resource, ptype, subject_type, enforcer
        )
    # Via the adapter, which records the change for the enforcers of all app
    # instances, also if the rule is not loaded yet (e.g., if stored
    # concurrently). Removes unmarked copies only; the adapter keeps
    # configured rules, also if they were marked after the policies were
    # loaded; the section (first argument) is not used by the adapter.
    adapter = _get_adapter()
    removed = adapter.remove_policy(ptype[0], ptype, rule)
    if adapter.is_configured_rule(ptype, rule):
        _warn_configured_rule(ptype, rule)
        return False
    if removed:
        audit_log(
            "resource_role.revoke",
            resource,
            subject=subject,
            subject_type=subject_type,
            role=role,
            ptype=ptype,
        )
    return removed


def list_resource_roles(
    resource: str,
    ptype: str = RESOURCE_ROLE_PTYPE,
    subject_type: SubjectType | None = None,
) -> list[tuple[str, str]]:
    """List roles granted on a resource.

    Args:
        resource: Resource to list roles of, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.
        subject_type: Type of subjects to list roles of: `user`, `group` or
            `client`. If `None`, roles of all subjects are listed, with user
            identifiers without `access_control.subject_prefix` and all other
            subjects as is (for example, `group:vo-members`), so that a user whose
            identifier starts with `group:` or `client:` cannot be told apart
            from a group or client; pass the type to tell them apart.

    Returns:
        Subject and role of each role granted on the resource, without
        duplicates. Subjects are returned without the prefix of
        `subject_type`, if given.

    Raises:
        ValueError: The model does not define resource-scoped roles, or the
            subject type is not supported.
    """
    with _resource_role_enforcer(ptype) as enforcer:
        rules = _get_role_rules(enforcer, ptype, 2, resource)
    if subject_type is None:
        prefix = _get_subject_prefix("user")
    else:
        prefix = _get_subject_prefix(subject_type)
        rules = [rule for rule in rules if rule[0].startswith(prefix)]
    # Rules may be stored more than once (e.g., by concurrent requests)
    return list(
        dict.fromkeys((rule[0].removeprefix(prefix), rule[1]) for rule in rules)
    )


def remove_resource(
    resource: str,
    ptype: str = RESOURCE_ROLE_PTYPE,
) -> bool:
    """Revoke all roles granted on a resource, for example, after deleting it.

    Only roles granted on exactly `resource` are revoked, not roles granted
    on its sub-paths (for example, `/services/1/files` for `/services/1`) or on
    the path with a trailing slash; revoke these separately. Rules set via
    the app's configuration (`access_control.policies`) are kept, with a
    warning, as they would be added again on the next start. Invalid
    stored rules on the resource (cf.
    :py:func:`foca.security.access_control.foca_casbin_adapter.casbin_rule.validate_rule`)
    are removed, too.

    Args:
        resource: Resource to revoke roles on, i.e., its full request path.
        ptype: Policy type of resource-scoped role rules.

    Returns:
        `True` if any roles were revoked, i.e., if this call removed valid
        rules that are not also set via the configuration. Removing a
        stored copy of a configured rule (for example, one added before it was
        configured) or an invalid rule does not revoke a role, nor does
        removing rules that a concurrent call removed first.

    Raises:
        ValueError: The model does not define resource-scoped roles.
    """
    # Rules are removed via the adapter, without loading them; the adapter
    # records the changes for the enforcers of all app instances
    model = Model()
    model.load_model(current_app.config["CASBIN_MODEL"])
    _check_resource_role_model(ptype, model)
    adapter = _get_adapter()
    configured = adapter.get_filtered_rules(ptype, 2, resource, configured=True)
    for rule in configured:
        _warn_configured_rule(ptype, rule)
    revoked: list[list[str]] = []
    swept = False
    # What a failing write may have removed: the rule, or any left
    uncertain: list[str] | None = None
    sweeping = False
    # What was removed is logged, also if removing the rest fails
    try:
        for rule in adapter.get_filtered_rules(ptype, 2, resource, configured=False):
            # Counted only if this call removed it (not a concurrent one), and
            # if it granted a role: unmarked copies of configured rules still
            # apply, and invalid rules are not loaded. Configured copies are
            # kept by the adapter; the section (first argument) is not used.
            uncertain = rule
            removed = adapter.remove_policy(ptype[0], ptype, rule)
            uncertain = None
            if removed:
                if rule not in configured and _is_valid_rule(ptype, rule, model):
                    revoked.append(rule)
                else:
                    swept = True
        # Remove rules that could not be removed one by one (e.g., with values
        # that are not strings) or that were stored concurrently; the section
        # (first argument) is not used by the adapter
        sweeping = True
        swept = (
            adapter.remove_filtered_policy(
                ptype[0], ptype, 2, resource, keep_configured=True
            )
            or swept
        )
        sweeping = False
    finally:
        if revoked or swept or uncertain or sweeping:
            # In batches, as log sinks limit the size of records
            starts = range(0, len(revoked), _MAX_RULES_PER_AUDIT_EVENT) or [0]
            for part, start in enumerate(starts, start=1):
                audit_log(
                    "resource_role.revoke_all",
                    resource,
                    ptype=ptype,
                    rules=revoked[start : start + _MAX_RULES_PER_AUDIT_EVENT],
                    part=part,
                    parts=len(starts),
                    swept=swept,
                    incomplete=bool(uncertain) or sweeping,
                    uncertain=uncertain,
                )
    return bool(revoked)


def _is_valid_rule(ptype: str, rule: list[str], model: Model) -> bool:
    """Check whether a rule is valid, i.e., loaded when enforcing.

    Args:
        ptype: Policy type of the rule.
        rule: Values of the rule.
        model: Casbin model.

    Returns:
        Whether the rule is valid for `model` (cf. :py:func:`validate_rule`).
    """
    try:
        validate_rule(ptype, rule, model)
    except ValueError:
        return False
    return True


def _get_adapter() -> Adapter:
    """Get Casbin adapter of the current app."""
    return current_app.config["casbin_adapter"]


def _warn_configured_rule(ptype: str, rule: list[str]) -> None:
    """Warn that a rule set via the app's configuration is not removed.

    Args:
        ptype: Policy type of the rule.
        rule: Values of the rule.
    """
    # Escaped, so that values cannot forge log lines
    values = ", ".join(f"'{escape_log_value(value)}'" for value in rule)
    logger.warning(
        "Policy rule (%s, %s) is set via the configuration "
        "('access_control.policies') and is not removed, as it would be "
        "added again on the next start. Remove it from the configuration "
        "instead.",
        ptype,
        values,
    )
