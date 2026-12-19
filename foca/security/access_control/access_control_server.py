"""Controllers for permission management endpoints.

Requests and responses are logged unless disabled via config option
`security.access_control.log_traffic`.
"""

import logging
from math import ceil
from typing import Any, NoReturn

from casbin.model import Model
from flask import current_app
from pymongo import ReadPreference
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

from foca.audit import log as audit_log
from foca.config.access import get_collection, get_config
from foca.deprecation import warn_deprecated
from foca.errors import Conflict, InvalidFieldsProblem, NotFound
from foca.errors.fields import FieldError, json_pointer
from foca.security.access_control.constants import (
    CONFIGURED_FIELD,
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
)
from foca.security.access_control.enforcement import (
    _get_current_policy_subjects,
    grants_opt_in_role,
    is_permitted,
)
from foca.security.access_control.foca_casbin_adapter.adapter import _rule_values
from foca.security.access_control.foca_casbin_adapter.casbin_rule import (
    MAX_RULE_VALUES,
    InvalidRuleError,
    validate_rule,
)
from foca.security.access_control.refused_rules import (
    check_refused,
    expand_refused_paths,
)
from foca.security.access_control.users import unknown_user_matcher
from foca.utils.logging import escape_log_value, log_traffic_if
from foca.utils.urls import _get_api_base_paths

logger = logging.getLogger(__name__)

# Default of the request body arguments, telling missing ones from `None`
_MISSING: Any = object()

# Filter for stored policy rules that can be returned as permissions
_PERMISSION_FILTER = {"ptype": {"$type": "string"}}


def _permissions_traffic_logged() -> bool:
    """Check whether the traffic of the permissions API is logged.

    Returns:
        Whether config option `access_control.log_traffic` of the current
        app is set.
    """
    return get_config().security.access_control.log_traffic


def _get_permissions_collection() -> Collection[dict[str, Any]]:
    """Get collection storing policy rules of the current app.

    Returns:
        Policy rule collection, as registered in the app's database
        configuration.
    """
    access_control = get_config().security.access_control
    return get_collection(
        db=access_control.db_name, collection=access_control.collection_name
    )


def _get_stored_rule(id: str) -> dict[str, Any] | None:
    """Get a stored rule for the audit log, before it's changed.

    Args:
        id: Identifier of the rule.

    Returns:
        Policy type (`ptype`) and values (`rule`) of the rule, as stored, or `None`
        if no rule with the identifier is stored, other than configured ones, which
        the API doesn't change.
    """
    document = _get_permissions_collection().find_one(
        {"id": id, CONFIGURED_FIELD: {"$ne": True}}
    )
    if document is None:
        return None
    return {"ptype": document.get("ptype"), "rule": _rule_values(document)}


def _get_visibility_filter() -> dict[str, Any]:
    """Get filter for the permissions visible to the current subject.

    Returns:
        Empty filter if the subject may access all permissions, i.e., if
        `access_control.self_service` is disabled (then, the permissions API
        is only accessible to subjects allowed by the policies) or if the
        policies allow the subject to access the requested resource.
        Otherwise, a filter for the rules that apply to the subject: rules
        whose subject (`v0`) is the prefixed subject (for service tokens, the
        prefixed client ID or the role of the client), one of its roles from
        group claims, or `*`.

    Raises:
        foca.errors.Unauthorized: The subject could not be
            identified.
    """
    conf = get_config().security.access_control
    if not conf.self_service or is_permitted():
        return {}
    return {"v0": {"$in": [*_get_current_policy_subjects(), "*"]}}


def _get_body(body: Any, permission: Any) -> Any:
    """Get the request body that Connexion passed to a controller.

    Args:
        body: Request body under its default name (`body`), if passed.
        permission: Request body under the name that FOCA's specification of
            the permissions API set via `x-body-name` before 0.22.0
            (`permission`), if passed; deprecated.

    Returns:
        The request body.

    Raises:
        TypeError: Neither or both were passed, e.g., because the
            specification renames the request body to another name.
    """
    if (body is _MISSING) == (permission is _MISSING):
        raise TypeError(
            "Controllers of the permissions API take the request body as "
            "exactly one of 'body' (the default) or 'permission' (via "
            "'x-body-name: permission', deprecated); got "
            f"{'neither' if body is _MISSING else 'both'}"
        )
    if body is not _MISSING:
        return body
    warn_deprecated(
        "The request body of the permissions API as 'permission' (via "
        "'x-body-name: permission') is deprecated; remove 'x-body-name' from "
        "the operations of 'access_control.api_specs'.",
        stacklevel=3,
    )
    return permission


def _invalid_field(
    detail: str,
    code: str,
    *,
    pointer: str | None = None,
    parameter: str | None = None,
) -> InvalidFieldsProblem:
    """Describe an invalid field of a request to the permissions API.

    Args:
        detail: Description, without the client's values.
        code: Stable, kebab-case code (documented in "Invalid requests").
        pointer: JSON Pointer to the field in the request body.
        parameter: Name of the parameter, instead of `pointer`.

    Returns:
        Problem naming the invalid field.
    """
    return InvalidFieldsProblem(
        [FieldError(detail=detail, code=code, pointer=pointer, parameter=parameter)]
    )


def _rule_field_pointer(field: str | int | None) -> str:
    """Get the JSON Pointer of a field of an invalid rule.

    Args:
        field: Invalid field (cf.
            :py:class:`~foca.security.access_control.foca_casbin_adapter.casbin_rule.InvalidRuleError`).

    Returns:
        Pointer to `policy_type`, to the value (`v0` to `v5`) or to `rule`.
    """
    if field is None:
        return json_pointer("rule")
    if isinstance(field, int):
        return json_pointer("rule", f"v{field}")
    return json_pointer(field)


def _check_rule_keys(rule: dict[Any, Any]) -> list[str]:
    """Check the keys of a rule.

    Args:
        rule: Rule of a request body.

    Returns:
        Keys of the values of the rule, in order (`v0`, `v1`, ...).

    Raises:
        foca.errors.InvalidFieldsProblem: The rule has keys other than `v0`
            to `v5` (`unknown-property`, at the first such key), or they are
            not consecutive, starting from `v0` (`non-consecutive-keys`).
    """
    allowed = [f"v{index}" for index in range(MAX_RULE_VALUES)]
    keys = allowed[: len(rule)]
    if set(rule) != set(keys):
        logger.error("Invalid policy rule rejected")
    for key in rule:
        if key not in allowed:
            raise _invalid_field(
                "Is not allowed.",
                "unknown-property",
                pointer=json_pointer("rule", str(key)),
            )
    if set(rule) != set(keys):
        raise _invalid_field(
            "Rule keys must be consecutive, starting from 'v0', up to "
            f"'v{MAX_RULE_VALUES - 1}'.",
            "non-consecutive-keys",
            pointer=json_pointer("rule"),
        )
    return keys


def _get_rule(body: Any) -> tuple[str, list[str]]:
    """Get and validate the policy rule of a request body.

    Args:
        body: Request body, as Connexion passes it.

    Returns:
        Policy type and values of the rule.

    Raises:
        foca.errors.InvalidFieldsProblem: The payload is not a valid rule
            for the app's access control model (cf.
            :py:func:`validate_rule`), e.g., because the policy type is not
            defined in the model, the rule has keys other than `v0` to `v5`
            or values are missing, it is a role rule that grants an
            opt-in role (cf. :py:func:`grants_opt_in_role`), it names a
            user that no trusted issuer has (cf. :py:func:`_check_users`), or
            it is refused via `access_control.api_refused_rules` (cf.
            :py:func:`~foca.security.access_control.refused_rules.check_refused`);
            names the invalid field, with a code, but not its value.
    """
    if not isinstance(body, dict):
        logger.error("Invalid request payload.")
        raise _invalid_field(
            "The request body must be an object.", "invalid-type", pointer="#"
        )
    if "rule" not in body or not isinstance(body["rule"], dict):
        logger.error("Invalid request payload.")
        missing = "rule" not in body
        raise _invalid_field(
            "Is required." if missing else "Rules must be objects.",
            "required" if missing else "invalid-type",
            pointer=json_pointer("rule"),
        )
    ptype = body.get("policy_type")
    rule = body["rule"]
    keys = _check_rule_keys(rule)
    try:
        model = Model()
        model.load_model(current_app.config["CASBIN_MODEL"])
        values = validate_rule(ptype, [rule[key] for key in keys], model)
        if (
            str(ptype).startswith("g")
            and len(values) >= 2
            and grants_opt_in_role(values[0], values[1])
        ):
            raise InvalidRuleError(
                f"Role rules must not grant the opt-in role '{values[1]}', as "
                "it would then apply without asking for it: map groups to it "
                "instead",
                code="opt-in-role",
                reason=(
                    "Role rules must not grant opt-in roles, as they would "
                    "then apply without asking for them: map groups to them "
                    "instead."
                ),
                field=1,
            )
        _check_users(values)
        _check_refused(str(ptype), values, model)
    except InvalidRuleError as exc:
        # Messages quote the client's values, so they are logged at DEBUG
        # only, and not chained into the traceback that may be logged; the
        # reason sent to clients doesn't quote them
        logger.error("Invalid policy rule rejected")
        logger.debug("Invalid rule: %s", escape_log_value(exc))
        reason = exc.reason if exc.reason.endswith(".") else f"{exc.reason}."
        raise _invalid_field(
            reason, exc.code, pointer=_rule_field_pointer(exc.field)
        ) from None
    return str(ptype), values


def _check_users(values: list[str]) -> None:
    """Check that the values of a rule name only users that issuers have.

    Under the models that FOCA ships, rules naming other users (e.g.,
    without the namespace of an issuer that namespaces its subjects) apply to
    nobody, as for configured rules, which FOCA refuses to start with (cf.
    :py:func:`foca.security.access_control.users.unknown_user_matcher`).

    Args:
        values: Values of the rule.

    Raises:
        InvalidRuleError: A value names such a user (code `unknown-user`).
    """
    conf = get_config().security
    unknown = unknown_user_matcher(conf.access_control, conf.auth)
    if unknown is None:
        return
    prefix = conf.access_control.subject_prefix
    for index, value in enumerate(values):
        if unknown.match(value):
            raise InvalidRuleError(
                f"Rule value '{value}' names a user that no trusted issuer has",
                code="unknown-user",
                reason=(
                    "Names a user that no trusted issuer has: name users as "
                    f"'{prefix}<namespace>|<subject>', where the namespace is "
                    "the issuer unless set in 'security.auth.issuers[].namespace'."
                ),
                field=index,
            )


def _check_refused(ptype: str, values: list[str], model: Model) -> None:
    """Refuse rules that the app's configuration refuses in the API.

    Args:
        ptype: Policy type of a valid rule.
        values: Values of the rule.
        model: Access control model of the app.

    Role rules are also refused if they grant a subject or role that inherits a
    refused role via the stored rules in effect of the same policy type.

    Raises:
        InvalidRuleError: The rule is refused via
            `access_control.api_refused_rules` (cf.
            :py:func:`~foca.security.access_control.refused_rules.check_refused`).
    """
    refused = get_config().security.access_control.api_refused_rules
    check_refused(
        ptype,
        values,
        model,
        policy_types=refused.policy_types,
        roles=refused.roles,
        paths=expand_refused_paths(refused.paths, _get_api_base_paths(current_app)),
        get_roles=lambda subjects: _get_granted_roles(ptype, subjects),
    )


def _get_granted_roles(ptype: str, subjects: set[str]) -> set[str]:
    """Get the roles that subjects or roles get via stored rules in effect.

    Args:
        ptype: Policy type of role rules (e.g., `g`).
        subjects: Subjects or roles (`v0` of the rules).

    Returns:
        Roles (`v1`) of the rules of the policy type in effect (configured rules
        of the active generation, and others) for the subjects; values that
        aren't strings are left out, as the enforcer skips such rules. Read
        from the primary, so that rules just written count.
    """
    collection = _get_permissions_collection().with_options(
        read_preference=ReadPreference.PRIMARY
    )
    rules = collection.find(
        {
            "ptype": ptype,
            "v0": {"$in": sorted(subjects)},
            **current_app.config["casbin_adapter"].rules_query(),
        },
        projection={"_id": False, "v1": True},
    )
    return {rule["v1"] for rule in rules if isinstance(rule.get("v1"), str)}


def _check_not_configured(id: str) -> None:
    """Ensure that a rule is not set via the app's configuration.

    Args:
        id: Identifier of the rule.

    Raises:
        foca.errors.Conflict: The rule is set via the app's
            configuration (`access_control.policies`), so that changes via
            the permissions API would be reverted on startup.
    """
    if current_app.config["casbin_adapter"].is_configured(id):
        _raise_configured(id)


def _raise_configured(id: str, cause: Exception | None = None) -> NoReturn:
    """Reject changes to a rule set via the app's configuration.

    Args:
        id: Identifier of the rule.
        cause: Error indicating that the rule is configured, if any.

    Raises:
        foca.errors.Conflict: Always.
    """
    logger.error("Policy rule '%s' is set via the configuration", escape_log_value(id))
    raise Conflict(
        "Policy rule is set via the app's configuration "
        "('access_control.policies') and cannot be changed or deleted "
        "via the permissions API"
    ) from cause


def _to_permission(document: dict[str, Any]) -> dict[str, Any]:
    """Convert stored policy rule to permission.

    Args:
        document: Stored policy rule.

    Returns:
        Permission with identifier, policy type and rule, built from fields
        `id`, `ptype` and `v0` to `v5` of the stored rule only; the
        identifier is omitted if the rule has none (e.g., if it was added to
        the database directly), and values that are not strings are omitted.
    """
    permission = {
        "policy_type": document["ptype"],
        "rule": {
            f"v{index}": document[f"v{index}"]
            for index in range(MAX_RULE_VALUES)
            if isinstance(document.get(f"v{index}"), str)
        },
    }
    if isinstance(document.get("id"), str):
        permission["id"] = document["id"]
    return permission


@log_traffic_if(_permissions_traffic_logged)
def postPermission(*, body: Any = _MISSING, permission: Any = _MISSING) -> str:
    """Method to register new permissions.

    Args:
        body: Permission to add: the request body, which Connexion passes
            as `body`.
        permission: The request body, for specifications that rename it via
            `x-body-name: permission`, as FOCA's did before 0.22.0;
            deprecated. Exactly one of `body` and `permission` is passed.

    Returns:
        Identifier of the new permission added.

    Raises:
        foca.errors.InvalidFieldsProblem: The rule is invalid (cf.
            :py:func:`_get_rule`).
        TypeError: Neither or both of `body` and `permission` were passed.
    """
    ptype, values = _get_rule(_get_body(body, permission))
    permission_id = current_app.config["casbin_adapter"].save_policy_line(
        ptype=ptype,
        rule=values,
    )
    audit_log("permission.create", permission_id, ptype=ptype, rule=values)
    return permission_id


@log_traffic_if(_permissions_traffic_logged)
def putPermission(
    id: str,
    *,
    body: Any = _MISSING,
    permission: Any = _MISSING,
) -> str:
    """Update permission with a user-supplied ID.

    Args:
        id: Identifier of permission to be updated.
        body: Permission: the request body, which Connexion passes as
            `body` (cf. :py:func:`postPermission`).
        permission: The request body under its deprecated name (cf.
            :py:func:`postPermission`).

    Returns:
        Identifier of updated permission.

    Raises:
        foca.errors.InvalidFieldsProblem: The identifier does not have the
            length (`invalid-length`) and characters (`invalid-character`)
            configured via `access_control.id_length` and
            `access_control.id_charset`, or the rule is invalid (cf.
            :py:func:`_get_rule`).
        foca.errors.Conflict: The rule is set via the app's
            configuration (`access_control.policies`).
        TypeError: Neither or both of `body` and `permission` were passed.
    """
    conf = get_config().security.access_control
    if len(id) != conf.id_length or not set(id) <= set(conf.id_charset):
        # Without the identifier, a value of the client
        logger.error("Invalid policy rule identifier rejected")
        if len(id) != conf.id_length:
            raise _invalid_field(
                f"Identifiers must have {conf.id_length} characters.",
                "invalid-length",
                parameter="id",
            )
        raise _invalid_field(
            "Identifiers must only have the configured characters "
            "('access_control.id_charset').",
            "invalid-character",
            parameter="id",
        )
    ptype, values = _get_rule(_get_body(body, permission))
    _check_not_configured(id)
    previous = _get_stored_rule(id)
    try:
        current_app.config["casbin_adapter"].save_policy_line(
            ptype=ptype,
            rule=values,
            id=id,
        )
    # A configured rule with the identifier (e.g., stored meanwhile)
    except DuplicateKeyError as exc:
        _raise_configured(id, exc)
    if previous is None:
        audit_log("permission.create", id, ptype=ptype, rule=values)
    else:
        audit_log("permission.update", id, ptype=ptype, rule=values, previous=previous)
    return id


@log_traffic_if(_permissions_traffic_logged)
def getAllPermissions(
    page_size: int = DEFAULT_PAGE_SIZE,
    page: int = 0,
) -> dict[str, Any]:
    """Method to fetch permissions page by page.

    Permissions are returned in the order they were stored, as recommended
    by the GA4GH API pagination guide (page-based pagination). Only the
    rules in effect are returned, i.e., configured rules only if they belong
    to the active set of configured rules.

    Args:
        page_size: Maximum number of permissions per page (1 to
            `MAX_PAGE_SIZE`).
        page: Page to return, starting at 0.

    Returns:
        Page of permissions (`results`) and pagination metadata
        (`pagination`).

    Raises:
        foca.errors.InvalidFieldsProblem: The page size is out of range
            (`too-small`, `too-large`), or the page does not exist (except
            page 0 if there are no permissions; `too-small`, `too-large`).
    """
    if page_size < 1:
        raise _invalid_field("Must be at least 1.", "too-small", parameter="page_size")
    if page_size > MAX_PAGE_SIZE:
        raise _invalid_field(
            f"Must be at most {MAX_PAGE_SIZE}.", "too-large", parameter="page_size"
        )
    if page < 0:
        raise _invalid_field("Must be at least 0.", "too-small", parameter="page")
    collection = _get_permissions_collection()
    query = {
        **_PERMISSION_FILTER,
        **_get_visibility_filter(),
        # Reads the active generation on each request, as rules are loaded
        **current_app.config["casbin_adapter"].rules_query(),
    }
    total = collection.count_documents(query)
    total_pages = ceil(total / page_size)
    if page >= max(total_pages, 1):
        logger.error("Page %s out of range (%s pages)", page, total_pages)
        raise _invalid_field("Is beyond the last page.", "too-large", parameter="page")
    permissions = (
        collection.find(filter=query, projection={"_id": False})
        .sort([("_id", 1)])
        .skip(page * page_size)
        .limit(page_size)
    )
    return {
        "results": [_to_permission(permission) for permission in permissions],
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        },
    }


@log_traffic_if(_permissions_traffic_logged)
def getPermission(
    id: str,
) -> dict[str, Any]:
    """Method to fetch a particular permission.

    Args:
        id: Permission identifier.

    Returns:
        Permission data for the given id.
    """
    permission = _get_permissions_collection().find_one(
        filter={
            "id": id,
            **_PERMISSION_FILTER,
            **_get_visibility_filter(),
            **current_app.config["casbin_adapter"].rules_query(),
        }
    )
    if permission is None:
        raise NotFound
    return _to_permission(permission)


@log_traffic_if(_permissions_traffic_logged)
def deletePermission(
    id: str,
) -> str:
    """Method to delete a particular permission.

    Args:
        id: Permission identifier.

    Returns:
        Delete permission identifier.

    Raises:
        foca.errors.Conflict: The rule is set via the app's
            configuration (`access_control.policies`).
        foca.errors.NotFound: No rule with the identifier is stored,
            other than configured rules not in effect (e.g., of a generation
            that is not active yet), as for getting it.
    """
    _check_not_configured(id)
    stored = _get_stored_rule(id)
    # Not configured rules, also if stored meanwhile; via the adapter, which
    # records the change for the enforcers of all app instances
    if not current_app.config["casbin_adapter"].remove_policy_by_id(id):
        # E.g., if its generation became active meanwhile
        _check_not_configured(id)
        raise NotFound
    audit_log("permission.delete", id, **(stored or {}))
    return id
