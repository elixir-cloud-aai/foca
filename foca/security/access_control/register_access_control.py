"""Methods to manage permission management configuration."""

import logging
import re
from importlib.resources import files
from pathlib import Path
from typing import Any

import pymongo
import yaml
from casbin.model import Model
from casbin.util import key_match2
from connexion import App
from connexion.resolver import Resolver
from flask import Flask
from pymongo.errors import PyMongoError

from foca.api.register_openapi import (
    _connexion_add_api_kwargs,
    _get_error_media_type,
    _iter_operations,
    _iter_resolved_operations,
    _rejects_invalid_tokens,
    _set_error_media_type,
)
from foca.api.routes import _install_route_table, get_routes, match
from foca.api.validation import (
    BodyValidator,
    ParameterValidator,
    StrictParametersResolver,
)
from foca.config.access import _find_app_config, _get_app_config
from foca.database.register_mongodb import (
    _register_database,
    get_mongo_client,
    get_mongo_db_name,
)
from foca.models.config import (
    DEFAULT_ERROR_MEDIA_TYPE,
    AccessControlConfig,
    AuthConfig,
    CollectionConfig,
    Config,
    ConnexionOptions,
    CORSConfig,
    DBConfig,
    MongoConfig,
)
from foca.security.access_control.constants import (
    ACCESS_CONTROL_BASE_PATH,
    ADMIN_ROLE,
    BASE_PATH_PLACEHOLDER,
    CHANGES_COLLECTION_SUFFIX,
    CONFIGURED_POLICIES_CHECK_TIMEOUT,
    DEFAULT_API_SPEC_PATH,
    GROUP_PREFIX,
    ME_API_SPEC_PATH,
    NAMESPACE_SEPARATOR,
    STORED_USERS_DOCS_URL,
)
from foca.security.access_control.enforcement import AccessControlResolver
from foca.security.access_control.foca_casbin_adapter.adapter import (
    Adapter,
)
from foca.security.access_control.foca_casbin_adapter.casbin_rule import (
    validate_rule,
)
from foca.security.access_control.me import import_me_hook
from foca.security.access_control.ownership_server import _check_routes_enforced
from foca.security.access_control.refused_rules import path_fields
from foca.security.access_control.users import (
    _is_packaged_model,
    _unknown_user_regex,
)
from foca.security.auth import InvalidTokenResolver
from foca.utils.logging import escape_log_value
from foca.utils.urls import _get_api_base_paths, _get_apis, _register_api

logger = logging.getLogger(__name__)


def register_access_control(
    cnx_app: App,
    mongo_config: MongoConfig | None,
    access_control_config: AccessControlConfig,
) -> App:
    """Register access control configuration with flask app.

    Args:
        cnx_app: Connexion application instance.
        mongo_config: :py:class:`foca.models.config.AccessControlConfig`
            instance describing databases and collections to be registered
            with `app`.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance
            describing access control to be registered with `app`.

    Returns:
        Connexion application instance with registered access control config.

    Raises:
        ValueError: Operations of the permissions API routed to the
            controllers of
            :py:mod:`foca.security.access_control.ownership_server` do not
            enforce access control policies, group settings keep all group
            mappings from applying (cf. :py:func:`_check_group_config`), or
            no group or configured policy rule grants the role `admin` and
            `access_control.require_admin` is set (cf.
            :py:func:`_check_admin_role`), or a role of
            `access_control.required_roles` doesn't exist (cf.
            :py:func:`_check_required_roles`), or a configured policy rule
            names a user that no trusted issuer has (cf.
            :py:func:`_check_policy_users`).
    """
    auth_config = _get_app_config(cnx_app.app).security.auth
    check_access_control_config(access_control_config, auth_config)

    # Group claim values of several issuers could collide
    if sum(map(bool, _get_group_claims(access_control_config, auth_config))) > 1:
        logger.warning(
            "Several trusted token issuers with group claims are configured "
            "('security.auth.issuers'): subjects are namespaced by issuer, "
            "but group claim values are not, so policy rules for a group "
            "(e.g., 'group:<value>') and group mappings apply to tokens of "
            "all these issuers. Only take groups from several issuers if "
            "they cannot issue the same group claim values to different "
            "users; otherwise set 'claim_groups: \"\"' for the others."
        )

    config = _get_app_config(cnx_app.app)
    mongo_config = _register_policy_collection(
        config=config,
        mongo_config=mongo_config,
        access_control_config=access_control_config,
    )
    config.db = mongo_config

    # Register access control api specs and corresponding controller, and
    # check them before configured policies are stored, so that a failed
    # startup does not change them
    cnx_app = register_permission_specs(
        app=cnx_app, access_control_config=access_control_config
    )
    _check_routes_enforced(cnx_app.app)
    cnx_app = register_me_endpoint(
        app=cnx_app, access_control_config=access_control_config
    )

    cnx_app = register_casbin_enforcer(
        app=cnx_app,
        mongo_config=mongo_config,
        access_control_config=access_control_config,
    )

    return cnx_app


def _get_group_claims(
    access_control_config: AccessControlConfig, auth_config: AuthConfig | None
) -> list[str | None]:
    """Get the group claims of the tokens of all trusted issuers.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration; if `None`, without
            settings of issuers.

    Returns:
        Group claim of each trusted issuer (its `claim_groups`, by default
        `access_control.claim_groups`), or only `access_control.claim_groups`
        if no issuers are trusted.
    """
    default = access_control_config.claim_groups
    issuers = {} if auth_config is None else auth_config.get_issuer_configs()
    if not issuers:
        return [default]
    return [
        default if conf.claim_groups is None else conf.claim_groups
        for conf in issuers.values()
    ]


def check_access_control_config(
    access_control_config: AccessControlConfig, auth_config: AuthConfig
) -> None:
    """Run the checks of access control that only need the configuration.

    Apps run them when access control is registered, and Celery workers, which
    don't register it, on startup.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration.

    Raises:
        ValueError: Group settings keep all group mappings from applying (cf.
            :py:func:`_check_group_config`), or no group or configured policy
            rule grants the role `admin` and `access_control.require_admin` is
            set (cf. :py:func:`_check_admin_role`), or a role of
            `access_control.required_roles` doesn't exist (cf.
            :py:func:`_check_required_roles`), or a configured policy rule
            names a user that no trusted issuer has (cf.
            :py:func:`_check_policy_users`).
    """
    _check_group_config(access_control_config, auth_config)
    _check_policy_users(access_control_config, auth_config)
    _check_admin_role(access_control_config, auth_config)
    _check_required_roles(access_control_config)


def _check_policy_users(
    access_control_config: AccessControlConfig, auth_config: AuthConfig
) -> None:
    """Check that configured policy rules name only users that issuers have.

    Users are named in rules as `<subject_prefix><namespace>|<subject>`,
    by default with the issuer as namespace, or without namespace for an
    issuer that keeps its subjects bare (cf.
    :py:func:`foca.security.auth.namespace_subject`). Rules naming other
    users (for example, bare users of an app that stored them up to FOCA 0.22)
    apply to nobody under the models that FOCA ships, so a missed migration
    of, for example, admin rules would go unnoticed. Custom models may match users
    in other ways (for example, `user:*` with `keyMatch`), so only a warning is
    logged for them. The rules are named by their names if `policies` was
    given as named rules, otherwise by their positions, but the users are
    not named.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for the namespaces of the
            trusted issuers.

    Raises:
        ValueError: A configured policy rule names a user (a value starting
            with `subject_prefix`) that no trusted issuer has, and the model
            is one that FOCA ships, or a copy of one.
    """
    pattern = _unknown_user_regex(access_control_config, auth_config)
    # Without namespaces (e.g., no trusted issuers), any subject is bare
    if pattern is None:
        return
    positions = [
        index
        for index, rule in enumerate(access_control_config.policies or [])
        if any(isinstance(value, str) and pattern.match(value) for value in rule[1:])
    ]
    if not positions:
        return
    named = access_control_config.named_policies
    if named is None:
        rules = f"at positions {positions}"
        counting = " (counting from 0)"
    else:
        names = list(named)
        rules = ", ".join(f"'{names[index]}'" for index in positions)
        counting = ""
    prefix = access_control_config.subject_prefix
    fix = (
        f"name the users in these rules as '{prefix}<namespace>|<subject>', "
        "where the namespace is the issuer unless set in "
        "'security.auth.issuers[].namespace'. Alternatively, to keep the "
        "subjects of one trusted issuer bare, set its "
        "'security.auth.issuers[].namespace' to \"\"."
    )
    message = (
        f"Configured policy rules {rules} of "
        f"'security.access_control.policies'{counting} name users without "
        "the namespace of a trusted issuer"
    )
    if not _is_packaged_model(access_control_config.model):
        logger.warning(
            "%s, so they apply to nobody unless the custom model matches users "
            "in other ways. If they should apply, %s",
            message,
            fix,
        )
        return
    raise ValueError(f"{message}, so they would apply to nobody. To fix this, {fix}")


def _check_group_config(
    access_control_config: AccessControlConfig,
    auth_config: AuthConfig | None = None,
) -> None:
    """Check that groups and their roles can apply.

    Settings that keep all group mappings from applying make the app refuse
    to start; settings that keep groups or their roles from applying in
    other ways are warned about.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for group claims of
            issuers (`auth.issuers[].claim_groups`).

    Raises:
        ValueError: `claim_groups` has surrounding whitespace, or
            `group_mapping` maps groups, but no group claim is set, neither
            `claim_groups` nor that of any trusted issuer.
    """
    conf = access_control_config
    if conf.keep_group_subjects and conf.group_mapping is None:
        logger.warning(
            "'security.access_control.keep_group_subjects' has no effect "
            "without 'security.access_control.group_mapping', as group claim "
            "values are then always used as group subjects."
        )
    claim_groups = conf.claim_groups
    # FOCA looks the claim up as written
    if claim_groups is not None and claim_groups != claim_groups.strip():
        raise ValueError(
            "'security.access_control.claim_groups' has surrounding "
            f"whitespace ({claim_groups!r}), but is looked up as written, so "
            "users would have no groups: remove the whitespace."
        )
    has_group_claim = any(_get_group_claims(conf, auth_config))
    if conf.group_mapping and not has_group_claim:
        raise ValueError(
            "Groups are mapped to roles "
            "('security.access_control.group_mapping'), but no group claim "
            "is set, so no mapping would apply: set "
            "'security.access_control.claim_groups' (or "
            "'security.auth.issuers[].claim_groups') to the claim with the "
            "groups of users (and add it to 'security.auth.userinfo_claims', "
            "or those of the issuer, if the identity provider releases it via "
            "user info only), or unset "
            "'security.access_control.group_mapping'."
        )
    # An empty mapping without a group claim is allowed
    elif conf.group_mapping is not None and not has_group_claim:
        logger.warning(
            "'security.access_control.group_mapping' is set (empty), but no "
            "group claim is set ('security.access_control.claim_groups' or "
            "'security.auth.issuers[].claim_groups'), so users have no "
            "groups."
        )
    # Unmapped group claim values are dropped once a mapping is set, also an
    # empty one; that is a problem only if rules rely on group subjects
    if conf.group_mapping is not None and not conf.keep_group_subjects:
        logger.log(
            logging.WARNING if _has_group_subject(conf) else logging.INFO,
            "'security.access_control.group_mapping' is set, but "
            "'security.access_control.keep_group_subjects' is not, so group "
            "claim values are not used as group subjects: policy rules and "
            "roles on resources granted to groups ('group:<value>') don't "
            "apply, and the resource ownership helpers refuse to grant them.",
        )


def _has_group_subject(access_control_config: AccessControlConfig) -> bool:
    """Check whether a configured policy rule has a group as its subject.

    Args:
        access_control_config: Access control configuration.

    Returns:
        Whether the subject of a rule of `policies`, which follows the policy
        type (empty rules fail validation later), has the group prefix.
    """
    return any(
        subject.startswith(GROUP_PREFIX)
        for rule in access_control_config.policies or []
        for subject in rule[1:2]
    )


def _check_stored_group_subjects(
    adapter: Adapter, access_control_config: AccessControlConfig
) -> None:
    """Warn of stored rules for groups that group settings keep from applying.

    Covers rules that are not configured, for example, written via the permissions
    API or stored before `group_mapping` was set; configured ones are checked
    by :py:func:`_check_group_config`, which warns once of both. Only gives a
    hint, so startup continues if the check fails.

    Args:
        adapter: Casbin adapter of the app.
        access_control_config: Access control configuration.
    """
    conf = access_control_config
    if (
        conf.group_mapping is None
        or conf.keep_group_subjects
        or _has_group_subject(conf)
    ):
        return
    try:
        with pymongo.timeout(CONFIGURED_POLICIES_CHECK_TIMEOUT):
            stored = adapter.has_stored_group_subjects()
    except PyMongoError as exc:
        logger.warning(
            "Could not check for stored policy rules with group subjects: %s", exc
        )
        return
    if stored:
        logger.warning(
            "Stored policy rules have groups as their subjects "
            "('group:<value>'), but 'security.access_control.group_mapping' "
            "is set and 'security.access_control.keep_group_subjects' is not, "
            "so they don't apply to users via their group claims: set "
            "'keep_group_subjects: true' if they should."
        )


def _check_stored_users(
    adapter: Adapter,
    access_control_config: AccessControlConfig,
    auth_config: AuthConfig,
) -> None:
    """Warn of stored rules naming users that no trusted issuer has.

    Covers rules that are not configured, for example, written via the permissions
    API, or stored with bare users up to FOCA 0.22; configured ones are
    checked by :py:func:`_check_policy_users`. What to do depends on whose
    users they are, so the warning says which kinds were found and links to
    the docs, and names the app's own migration, if it has one
    (`users_migration`). Only gives a hint, so startup continues if the check
    fails.

    Args:
        adapter: Casbin adapter of the app.
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for the namespaces of the
            trusted issuers.
    """
    namespaces = list(auth_config.get_namespaces().values())
    # Then subjects are used as they are, also with a separator, so that any
    # stored user may be one of the only trusted issuer
    if not any(namespaces):
        return
    prefix = access_control_config.subject_prefix
    bare = other = False
    try:
        with pymongo.timeout(CONFIGURED_POLICIES_CHECK_TIMEOUT):
            # A query without a match reads all rules, so there is only one if
            # there are no unknown users
            user = adapter.find_stored_unknown_user(prefix, namespaces)
            if user is None:
                return
            other = NAMESPACE_SEPARATOR in user.removeprefix(prefix)
            bare = not other
            if bare:
                # With `None`, only users with a separator count as unknown
                other = adapter.has_stored_unknown_users(prefix, [None, *namespaces])
            # Bare users are known if an issuer keeps its subjects bare
            elif None not in namespaces:
                bare = adapter.has_stored_bare_users(prefix)
    except PyMongoError as exc:
        logger.warning(
            "Could not check for stored policy rules with unknown users: %s", exc
        )
    found = []
    if bare:
        found.append(
            "users without any namespace (of a trusted or a former "
            "issuer, for example, stored up to FOCA 0.22)"
        )
    if other:
        found.append(
            "users with another namespace (of an issuer that is not "
            "trusted, or a former one of a trusted issuer), or without "
            "namespace, but with '|' in their subject"
        )
    if not found:
        return
    migration = access_control_config.users_migration
    logger.warning(
        "Stored policy rules name users without the namespace of a trusted "
        "issuer ('%s<namespace>|<subject>'), so they apply to nobody. Found: "
        "%s. What to do depends on whose users they are: see %s before you "
        "change the rules or the configuration.%s",
        prefix,
        "; ".join(found),
        STORED_USERS_DOCS_URL,
        ""
        if migration is None
        else (
            " If they are to be namespaced, use the app's own migration "
            f"('{migration}'), not 'foca namespace-subjects', which rewrites "
            "policy rules only."
        ),
    )


def check_opt_in_roles(
    access_control_config: AccessControlConfig, cors_config: CORSConfig
) -> None:
    """Log the opt-in roles, and warn if nobody or no browser can ask for them.

    Run by `Foca.create_app()` also without access control, as gateway
    plugins use the roles, too. Warns of opt-in roles that no group is mapped
    to (`group_mapping`), which nobody can opt in to, and of a header of
    opt-in roles that cross-origin requests may not send.

    Args:
        access_control_config: Access control configuration.
        cors_config: CORS configuration.
    """
    conf = access_control_config
    header = conf.opt_in_header
    logger.info("Opt-in roles: %s (header '%s').", ", ".join(conf.opt_in_roles), header)
    mapped = set((conf.group_mapping or {}).values())
    unmapped = [role for role in conf.opt_in_roles if role not in mapped]
    if unmapped:
        logger.warning(
            "No group is mapped to the opt-in roles "
            "('security.access_control.group_mapping'): %s. No user can opt "
            "in to them until groups are mapped to them (service clients "
            "mapped to them always have them).",
            ", ".join(unmapped),
        )
    if not cors_config.enabled:
        return
    if not any(_allows(value, header) for value in cors_config.allow_headers):
        logger.warning(
            "The header of opt-in roles ('security.access_control.opt_in_header') "
            "is not allowed in cross-origin requests: add it to "
            "'security.cors.allow_headers', so that browser apps can ask for "
            "opt-in roles."
        )


# Characters that make entries of `allow_headers` patterns, as for flask-cors
_REGEX_CHARS = frozenset("*\\]?$^[()")


def _allows(entry: str, header: str) -> bool:
    """Check whether an entry of `security.cors.allow_headers` allows a header.

    As flask-cors does, entries with characters of regular expressions are
    patterns, and others are header names.

    Args:
        entry: Entry: `*`, a header name or a pattern (regular expression).
        header: Header name.

    Returns:
        Whether the entry is `*`, the header (ignoring case), or a pattern
        matching it (ignoring case; an invalid pattern matches nothing).
    """
    if entry == "*" or entry.lower() == header.lower():
        return True
    if not set(entry) & _REGEX_CHARS:
        return False
    try:
        return re.match(entry, header, re.IGNORECASE) is not None
    except re.error:
        return False


def _check_required_roles(access_control_config: AccessControlConfig) -> None:
    """Check that the required roles exist.

    Only the configuration is checked, as the database may not be available yet.

    Args:
        access_control_config: Access control configuration.

    Raises:
        ValueError: A role of `required_roles` is neither the role of
            `group_mapping` or `client_mapping`, nor one of `resource_roles`,
            nor granted by a rule of `policies`.
    """
    conf = access_control_config
    existing = {
        *(conf.group_mapping or {}).values(),
        *(conf.client_mapping or {}).values(),
        *conf.resource_roles,
        *(
            rule[2]
            for rule in conf.policies or []
            if len(rule) > 2 and rule[0] in ("g", "g2")
        ),
    }
    missing = sorted(set(conf.required_roles) - existing)
    if missing:
        raise ValueError(
            f"The roles {missing} of 'security.access_control.required_roles' "
            "don't exist: add them to 'security.access_control.group_mapping', "
            "'client_mapping' or 'resource_roles', or grant them in 'policies'."
        )


def _check_admin_role(
    access_control_config: AccessControlConfig,
    auth_config: AuthConfig | None = None,
) -> None:
    """Check that groups, service clients or configured rules grant `admin`.

    The groups and service clients mapped to the role are logged. Expects
    group settings that keep all group mappings from applying to be rejected
    already (cf. :py:func:`_check_group_config`). Configured rules for groups
    (`group:<value>`) count only if a group claim is set (`claim_groups`) and
    its values are also used as group subjects, as they don't apply
    otherwise. Only direct grants
    are checked: rules granting the role to roles or service clients count,
    whether or not any request can have them. Roles granted via
    stored policy rules (for example, via the permissions API) are not checked, as
    the database may not be available yet, and still apply.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for group claims of
            issuers (`auth.issuers[].claim_groups`).

    Raises:
        ValueError: No group (`group_mapping`) or service client
            (`client_mapping`) is mapped to the role, no rule of `policies`
            grants it (for example, `["g", "user:alice", "admin"]`), and
            `require_admin` is set.
    """
    conf = access_control_config
    keeps_group_subjects = any(_get_group_claims(conf, auth_config)) and (
        conf.group_mapping is None or conf.keep_group_subjects
    )
    found = False
    for name, mapping in (
        ("Groups", conf.group_mapping),
        ("Service clients", conf.client_mapping),
    ):
        mapped = sorted(
            key for key, role in (mapping or {}).items() if role == ADMIN_ROLE
        )
        if mapped:
            found = True
            logger.info(
                "%s mapped to the role '%s': %s.",
                name,
                ADMIN_ROLE,
                ", ".join(escape_log_value(key) for key in mapped),
            )
    # Direct global role rules (`g, <subject>, admin`), also for roles,
    # without checking that any request can have the subject
    found = found or any(
        len(rule) == 3
        and rule[0] == "g"
        and rule[2] == ADMIN_ROLE
        and (keeps_group_subjects or not rule[1].startswith(GROUP_PREFIX))
        for rule in conf.policies or []
    )
    if found:
        return
    missing = (
        f"No group or service client is mapped to the role '{ADMIN_ROLE}' "
        "('security.access_control.group_mapping', with "
        "'security.access_control.claim_groups' or "
        "'security.auth.issuers[].claim_groups' set, or "
        "'security.access_control.client_mapping') and no configured policy "
        "rule that applies grants it ('security.access_control.policies')"
    )
    if conf.require_admin:
        raise ValueError(
            f"{missing}, but 'security.access_control.require_admin' is set: "
            f"map an admin group of the identity provider to '{ADMIN_ROLE}', "
            "add a policy rule granting it, or unset 'require_admin' (roles "
            "granted via stored policy rules then still apply)."
        )
    logger.warning(
        "%s, so nobody is an admin via mappings or configured rules; roles "
        "granted via stored policy rules (e.g., via the permissions API) "
        "still apply.",
        missing,
    )


def _register_policy_collection(
    config: Config,
    mongo_config: MongoConfig | None,
    access_control_config: AccessControlConfig,
    create_indexes: bool | None = None,
) -> MongoConfig:
    """Register the collection of the stored policy rules.

    The collection is added to the configured database of its name, or to a
    new one, and registered with the app's MongoDB client. One added by a
    previous registration with the same configuration (e.g., when creating an
    app repeatedly) is replaced. Nothing is written to the database, except
    for the indexes of a new database, if any.

    Args:
        config: App configuration, whose service info names the MongoDB
            client.
        mongo_config: Database configuration, if any.
        access_control_config: Access control configuration.
        create_indexes: Whether to create the configured indexes of a
            database registered here; if `None`, as set via
            `db.create_indexes_on_startup`.

    Returns:
        `mongo_config`, or a new database configuration if it is `None`,
        with the collection registered.

    Raises:
        ValueError: The collection is configured as one of the app's (cf.
            :py:func:`_check_collection_clash`).
    """
    # Set default db attributes if config not present.
    if mongo_config is None:
        mongo_config = MongoConfig()
        config._name_mongo_clients(mongo_config)
    if mongo_config.dbs is None:
        mongo_config.dbs = {}
    if create_indexes is None:
        create_indexes = mongo_config.create_indexes_on_startup

    access_control_db = access_control_config.db_name
    access_control_collection = access_control_config.collection_name

    # Remove policy collection (and database) added by a previous
    # registration with the same configuration (e.g., when creating an app
    # repeatedly), so that it is not mistaken for an app collection
    registered = access_control_config._registered_collection
    if registered is not None:
        registered_db, registered_collection, added_db = registered
        registered_db_conf = mongo_config.dbs.get(registered_db)
        if added_db:
            mongo_config.dbs.pop(registered_db, None)
        elif (
            registered_db_conf is not None
            and registered_db_conf.collections is not None
        ):
            registered_db_conf.collections.pop(registered_collection, None)

    access_control_config._registered_collection = None
    _check_collection_clash(
        mongo_config=mongo_config,
        db_name=access_control_db,
        collection_name=access_control_collection,
    )
    app_db_conf = mongo_config.dbs.get(access_control_db)
    added_db = app_db_conf is None

    if app_db_conf is None:
        # Register new database for access control.
        access_db_conf = DBConfig(
            collections={access_control_collection: CollectionConfig()},
            client=None,
        )
        mongo_config.dbs[access_control_db] = access_db_conf
        _register_database(
            client=get_mongo_client(mongo_config),
            db_name=access_control_db,
            db_conf=access_db_conf,
            create_indexes=create_indexes,
        )
    else:
        # Add policy collection to app database of the same name, keeping
        # the app's collections.
        if app_db_conf.collections is None:
            app_db_conf.collections = {}
        policy_collection = CollectionConfig()
        app_db_conf.collections[access_control_collection] = policy_collection
        if app_db_conf.client is None:
            _register_database(
                client=get_mongo_client(mongo_config),
                db_name=access_control_db,
                db_conf=app_db_conf,
                create_indexes=create_indexes,
            )
        else:
            policy_collection.client = app_db_conf.client[access_control_collection]
        logger.info(
            "Added access control collection '%s' to database '%s'.",
            access_control_collection,
            access_control_db,
        )

    # Remember what was added, once registration of the database succeeded
    access_control_config._registered_collection = (
        access_control_db,
        access_control_collection,
        added_db,
    )
    return mongo_config


def _check_collection_clash(
    mongo_config: MongoConfig,
    db_name: str,
    collection_name: str,
) -> None:
    """Ensure that the policy collection is not an app collection.

    Databases are compared by their effective names (cf.
    :py:func:`foca.database.register_mongodb.get_mongo_db_name`), so that
    app collections are also found if all databases are mapped to the same
    database via environment variable `MONGO_DBNAME`.

    Args:
        mongo_config: App's database configuration, without the policy
            collection.
        db_name: Name of the database of the policy collection, as
            configured.
        collection_name: Name of the policy collection.

    Raises:
        ValueError: An app database with the same effective name as the
            policy collection's database has a collection of the same name,
            or of the name of the collection recording changes of rules
            (`<collection_name>_changes`).
    """
    effective_db_name = get_mongo_db_name(db_name)
    for app_db_name, app_db_conf in (mongo_config.dbs or {}).items():
        same_db = get_mongo_db_name(app_db_name) == effective_db_name
        if not same_db:
            continue
        # The adapter records changes of rules in a collection next to them
        for name in (collection_name, f"{collection_name}{CHANGES_COLLECTION_SUFFIX}"):
            if name in (app_db_conf.collections or {}):
                raise ValueError(
                    f"Access control collection '{name}' clashes with app "
                    "collection of the same name in database "
                    f"'{effective_db_name}'. Set a different "
                    "'security.access_control.collection_name' or "
                    "'security.access_control.db_name'."
                )


def register_permission_specs(
    app: App, access_control_config: AccessControlConfig
) -> App:
    """Register open api specs for permission management.

    Access control policies are enforced on all operations of the permissions
    API, irrespective of `access_control.enforce`. The default specification
    declares the configured media type of error responses
    (`exceptions.media_type`).

    Args:
        app: Connexion application instance.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance
            describing access control to be registered with `app`.

    Returns:
        Connexion app with updated permission specifications.

    Raises:
        ValueError: A path of `access_control.api_refused_rules` has the
            placeholder `{base_path}`, but the app has no API.
    """
    if not access_control_config.api_enabled:
        if access_control_config.api_specs is not None:
            logger.warning(
                "'security.access_control.api_specs' has no effect, as "
                "'security.access_control.api_enabled' is false."
            )
        if access_control_config.self_service:
            logger.warning(
                "'security.access_control.self_service' has no effect, as "
                "'security.access_control.api_enabled' is false."
            )
        if access_control_config.api_refused_rules.has_rules:
            logger.warning(
                "'security.access_control.api_refused_rules' has no effect, as "
                "'security.access_control.api_enabled' is false."
            )
        logger.info("Permission management API not registered.")
        return app
    _check_refused_paths(app.app, access_control_config)
    specification: Path | dict[str, Any]
    base_path: dict[str, str] = {}
    if access_control_config.api_specs is None:
        _check_api_base_path(app.app, access_control_config.api_base_path)
        base_path["base_path"] = access_control_config.api_base_path
        spec_path = str(files(ACCESS_CONTROL_BASE_PATH).joinpath(DEFAULT_API_SPEC_PATH))
        specification = Path(spec_path)
        media_type = _get_error_media_type(app)
        # as a dictionary only if needed, keeping Connexion's handling of
        # specification files otherwise
        if media_type != DEFAULT_ERROR_MEDIA_TYPE:
            specification = _with_error_media_type(
                spec_path=specification, media_type=media_type
            )
    else:
        spec_path = access_control_config.api_specs
        specification = Path(spec_path)
        if "api_base_path" in access_control_config.model_fields_set:
            logger.warning(
                "'security.access_control.api_base_path' has no effect, as the "
                "specification in 'security.access_control.api_specs' sets the "
                "base path of the permissions API."
            )

    resolver: Resolver = StrictParametersResolver(
        resolver=AccessControlResolver(
            enforce_all=True,
            self_service=access_control_config.self_service,
        )
    )
    # As for the app's APIs; custom specifications may have optional tokens
    if _rejects_invalid_tokens(app):
        resolver = InvalidTokenResolver(resolver=resolver)
    options = ConnexionOptions(
        strict_validation=True,
        validate_responses=True,
        swagger_ui=access_control_config.api_swagger_ui,
        # the Swagger UI needs the specification
        serve_spec=(
            access_control_config.api_serve_spec or access_control_config.api_swagger_ui
        ),
        resolver=resolver,
    )
    _install_route_table(app)
    api = app.add_api(
        specification=specification,
        validator_map={"body": BodyValidator, "parameter": ParameterValidator},
        **_connexion_add_api_kwargs(options),
        **base_path,
    )
    _register_api(
        app.app,
        api.base_path,
        _iter_resolved_operations(api.specification.raw),
        is_app_api=False,
        paths=list(api.specification.raw.get("paths", {})),
    )
    logger.info("Permission management API registered from '%s'.", spec_path)
    return app


def _check_refused_paths(
    app: Flask, access_control_config: AccessControlConfig
) -> None:
    """Ensure that the refused paths of the permissions API apply.

    Args:
        app: Flask app, with the app's APIs registered.
        access_control_config: Access control configuration.

    Raises:
        ValueError: A refused path has the placeholder `{base_path}`, but the
            app has no API, so that it would refuse nothing.
    """
    if _get_api_base_paths(app):
        return
    for path in access_control_config.api_refused_rules.paths:
        if path.startswith(BASE_PATH_PLACEHOLDER):
            raise ValueError(
                f"Path {path!r} of 'security.access_control.api_refused_rules' "
                f"has the placeholder '{BASE_PATH_PLACEHOLDER}', but the app has "
                "no API ('api.specs')"
            )


def register_me_endpoint(app: App, access_control_config: AccessControlConfig) -> App:
    """Register the endpoint telling callers who they are, if configured.

    Any caller with a valid token may call it, as policies aren't enforced on it.

    Args:
        app: Connexion application instance.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance
            with the options of the endpoint (`me_enabled`, `me_path`, `me_hook`).

    Returns:
        Connexion app, with the endpoint if it is enabled.

    Raises:
        ValueError: The function of `me_hook` can't be used, the path is taken,
            or an API has the base path `/`, which the endpoint needs.
    """
    # Also for routes of the app to the controller
    if access_control_config.me_hook is not None:
        import_me_hook(access_control_config.me_hook)
    path = access_control_config.me_path
    if not access_control_config.me_enabled:
        if "me_path" in access_control_config.model_fields_set:
            logger.warning(
                "'security.access_control.me_path' has no effect, as "
                "'security.access_control.me_enabled' is false."
            )
        return app
    # Connexion names blueprints after the base paths of APIs
    if any(api.base_path == "" for api in _get_apis(app.app)):
        raise ValueError(
            "'security.access_control.me_enabled' can't be used with an API at the "
            "base path '/'. Declare the endpoint in that API instead (cf. "
            "`foca.security.access_control.me.getMe`)."
        )
    _check_me_path(app.app, path)
    spec_file = Path(str(files(ACCESS_CONTROL_BASE_PATH).joinpath(ME_API_SPEC_PATH)))
    specification = _with_error_media_type(
        spec_path=spec_file, media_type=_get_error_media_type(app)
    )
    specification["paths"] = {path: specification["paths"]["/me"]}
    resolver: Resolver | None = None
    if _rejects_invalid_tokens(app):
        resolver = InvalidTokenResolver()
    options = ConnexionOptions(
        strict_validation=True,
        validate_responses=True,
        swagger_ui=False,
        serve_spec=False,
        resolver=resolver,
    )
    # Not remembered as an API (cf. `_register_api()`): the helpers for paths stay
    # with those of the app, also in hooks, and rules aren't checked against it, as
    # they don't apply to it
    _install_route_table(app)
    app.add_api(specification=specification, **_connexion_add_api_kwargs(options))
    logger.info("Endpoint for the current caller registered at '%s'.", path)
    return app


def _check_me_path(app: Flask, path: str) -> None:
    """Check the path of `GET /me` against the routes of the app.

    Args:
        app: Flask app, with the app's APIs registered.
        path: Path of the endpoint.

    Raises:
        ValueError: It is the path of a `GET` route of the app.
    """
    if any(route.rule == path and route.method == "GET" for route in get_routes(app)):
        raise ValueError(
            f"'security.access_control.me_path' is taken by another route: '{path}'"
        )
    found = match(path, "GET", app)
    if found is None:
        return
    logger.warning(
        "'security.access_control.me_path' ('%s') takes precedence over the route "
        "'%s' for that path.",
        path,
        found.route.rule,
    )


def _check_api_base_path(app: Flask, api_base_path: str) -> None:
    """Check the base path of the permissions API against the app's APIs.

    Args:
        app: Flask app, with the app's APIs registered.
        api_base_path: Base path of the permissions API.

    Raises:
        ValueError: It is the base path of an API of the app.
    """
    for base_path in _get_api_base_paths(app):
        if api_base_path == base_path:
            raise ValueError(
                "'security.access_control.api_base_path' must differ from the "
                f"base paths of the app's APIs: '{base_path}'"
            )
        if (base_path and api_base_path.startswith(f"{base_path}/")) or (
            base_path.startswith(f"{api_base_path}/")
        ):
            logger.warning(
                "'security.access_control.api_base_path' overlaps with the base "
                "path of an API of the app, '%s': policy rules for the paths of "
                "one API may also grant access to the other, and the operations "
                "of each can shadow those of the other.",
                base_path,
            )


def _with_error_media_type(spec_path: Path, media_type: str) -> dict[str, Any]:
    """Load an API specification with another error response media type.

    Args:
        spec_path: Path to an OpenAPI 3.x specification declaring
            `application/problem+json` for its error responses.
        media_type: Media type of error responses.

    Returns:
        Specification, with `media_type` instead of `application/problem+json`
        for all `4xx` and `5xx` responses of its operations (defined in the
        operations, not referenced via `$ref`).
    """
    with spec_path.open(encoding="utf-8") as spec_file:
        spec = yaml.safe_load(spec_file)
    for operation in _iter_operations(spec):
        _set_error_media_type(operation, media_type)
    return spec


def register_casbin_enforcer(
    app: App,
    access_control_config: AccessControlConfig,
    mongo_config: MongoConfig,
) -> App:
    """Method to add casbin permission enforcer.

    Unless `access_control.sync_policies_on_startup` is unset, the stored configured
    policy rules are replaced (cf. :py:func:`sync_policies`); otherwise, the
    configured ones are only checked (cf. :py:func:`check_policies`).

    Args:
        app: Connexion app.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance
            describing access control to be registered with `app`.
        mongo_config: :py:class:`foca.models.config.MongoConfig` instance
            describing databases and collections to be registered with `app`.

    Returns:
        Connexion application instance with registered casbin configuration.
    """
    # Check if default, get package path variables for model.
    casbin_model = access_control_config.model

    logger.info("Setting casbin model.")
    app.app.config["CASBIN_MODEL"] = casbin_model
    _check_refused_rules_model(access_control_config)

    logger.info("Setting up casbin enforcer.")
    # Same client and collection as registered for the app's databases
    collection = get_mongo_client(mongo_config)[
        get_mongo_db_name(access_control_config.db_name)
    ][access_control_config.collection_name]
    adapter = Adapter(
        collection=collection,
        id_charset=access_control_config.id_charset,
        id_length=access_control_config.id_length,
        model=casbin_model,
    )
    app.app.config["casbin_adapter"] = adapter
    if access_control_config.sync_policies_on_startup:
        sync_policies(app.app, access_control_config)
    else:
        check_policies(app.app, access_control_config)
    logger.info("Casbin enforcer registered.")

    return app


def _check_refused_rules_model(access_control_config: AccessControlConfig) -> None:
    """Warn about refused rules that the access control model makes moot.

    Args:
        access_control_config: Access control configuration, with the path of
            the model.
    """
    refused = access_control_config.api_refused_rules
    if not access_control_config.api_enabled or not refused.has_rules:
        return
    model = Model()
    model.load_model(access_control_config.model)
    defined = [ptype for section in "pg" for ptype in model.model.get(section, {})]
    for ptype in refused.policy_types:
        if ptype not in defined:
            logger.warning(
                "Policy type '%s' of 'security.access_control.api_refused_rules' "
                "isn't defined in the access control model, so it refuses nothing.",
                ptype,
            )
    if refused.paths and not any(path_fields(ptype, model) for ptype in defined):
        logger.warning(
            "The access control model has no fields that are paths ('obj' fields "
            "of policy definitions, resources of role definitions with three "
            "fields), so the paths of 'security.access_control.api_refused_rules' "
            "refuse nothing: refuse policy types or roles instead."
        )
    if refused.paths:
        for ptype in _path_grouping_ptypes(model):
            if ptype not in refused.policy_types:
                logger.warning(
                    "The access control model groups paths via policy type '%s' "
                    "(e.g., 'g2 = _, _' with 'g2(r.obj, p.obj)'), so rules of that "
                    "type can map refused paths to groups that other rules grant "
                    "rights on: add it to the 'policy_types' of "
                    "'security.access_control.api_refused_rules'.",
                    ptype,
                )


# Starts of calls of role functions in matchers (e.g., `g2(r.obj, p.obj)`)
_ROLE_CALL = re.compile(r"\b(g\d*)\s*\(")
# The request's `obj`; Casbin may have replaced the dots with underscores
_REQUEST_OBJECT = re.compile(r"\br[._]obj\b")


def _call_arguments(text: str, start: int) -> list[str]:
    """Get the arguments of a call in a matcher.

    Args:
        text: Matcher.
        start: Index after the opening parenthesis of the call.

    Returns:
        Arguments, without surrounding whitespace, split at the commas outside
        nested parentheses; up to the end of the text if the call isn't
        closed.
    """
    arguments: list[str] = []
    depth = 0
    current = start
    for index in range(start, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == ")" or (char == "," and not depth):
            arguments.append(text[current:index].strip())
            current = index + 1
            if char == ")":
                return arguments
    arguments.append(text[current:].strip())
    return arguments


def _path_grouping_ptypes(model: Model) -> list[str]:
    """Get the role definitions with which a model groups request paths.

    Args:
        model: Casbin model.

    Returns:
        Policy types of role definitions that the matchers call with an
        argument that is or depends on the request's `obj` (e.g.,
        `keyGet2(r.obj, p.obj, 'id')`), other than the request's `obj`
        itself where the values are paths (cf.
        :py:func:`foca.security.access_control.refused_rules.path_fields`),
        e.g., `g2` of `default_model.conf` (`g2 = _, _` and
        `g2(r.obj, p.obj)`), whose rules map paths, or values derived from
        them, to groups; in order of their first call.
    """
    roles = model.model.get("g", {})
    found: list[str] = []
    for assertion in model.model.get("m", {}).values():
        text = assertion.value
        for call in _ROLE_CALL.finditer(text):
            ptype = call.group(1)
            if ptype not in roles or ptype in found:
                continue
            paths = {index for index, _ in path_fields(ptype, model)}
            if any(
                _REQUEST_OBJECT.search(argument)
                and not (index in paths and _REQUEST_OBJECT.fullmatch(argument))
                for index, argument in enumerate(_call_arguments(text, call.end()))
            ):
                found.append(ptype)
    return found


def _get_policy_options(
    app: Flask, access_control_config: AccessControlConfig
) -> dict[str, Any]:
    """Get what configured policy rules are expanded and checked with.

    Args:
        app: Flask app, with its APIs registered.
        access_control_config: Access control configuration, with policy rules.

    Returns:
        Arguments `names`, `base_paths` and `protected_paths` of
        :py:func:`_expand_policies`.
    """
    named = access_control_config.named_policies
    return {
        "names": None if named is None else list(named),
        "base_paths": _get_api_base_paths(app),
        "protected_paths": [
            f"{api.base_path}{path}"
            for api in _get_apis(app)
            if not api.is_app_api
            for path in api.paths
        ],
    }


def check_policies(app: Flask, access_control_config: AccessControlConfig) -> None:
    """Check the configured policy rules, without accessing the database.

    Args:
        app: Flask app, with access control registered.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance of the app.

    Raises:
        ValueError: A rule is invalid (cf. :py:func:`_expand_policies`).
    """
    if access_control_config.policies is None:
        return
    _warn_default_base_path(access_control_config)
    _expand_policies(
        app.config["casbin_adapter"].model,
        access_control_config.policies,
        **_get_policy_options(app, access_control_config),
    )


def sync_policies(app: Flask, access_control_config: AccessControlConfig) -> bool:
    """Replace the stored configured policy rules with the configured ones.

    The stored configured policy rules are replaced with those of
    `access_control.policies`, with `{base_path}` replaced by the base path of
    each API of the app's specifications. If it is not set, stored configured rules
    (e.g., set via a config overlay that was removed since) are removed,
    with a warning.

    Args:
        app: Flask app, with access control registered.
        access_control_config:
            :py:class:`foca.models.config.AccessControlConfig` instance of the app.

    Returns:
        `False` if the stored rules stay, as their revision is newer (cf.
        `access_control.policies_revision`), otherwise `True`.
    """
    adapter = app.config["casbin_adapter"]
    if access_control_config.policies is not None:
        _warn_default_base_path(access_control_config)
        applied = _add_policies(
            adapter=adapter,
            policies=access_control_config.policies,
            revision=access_control_config.policies_revision,
            force=access_control_config.policies_force,
            **_get_policy_options(app, access_control_config),
        )
    else:
        applied = _remove_policies(
            adapter=adapter,
            revision=access_control_config.policies_revision,
            force=access_control_config.policies_force,
        )
    _check_stored_group_subjects(adapter, access_control_config)
    # FOCA's apps have a configuration; apps set up by hand (e.g., in tests)
    # may lack it, and with it the issuers whose namespaces are checked
    config = _find_app_config(app)
    if config is None:
        logger.debug(
            "Stored policy rules not checked for unknown users: no FOCA "
            "configuration attached to the app."
        )
    else:
        _check_stored_users(adapter, access_control_config, config.security.auth)
    return applied


def _warn_default_base_path(access_control_config: AccessControlConfig) -> None:
    """Warn about configured rules for the former path of the permissions API.

    Args:
        access_control_config: Access control configuration, with policy rules.
    """
    default = AccessControlConfig.model_fields["api_base_path"].default
    base_path = access_control_config.api_base_path
    if (
        not access_control_config.api_enabled
        or access_control_config.api_specs is not None
        or base_path == default
    ):
        return
    for rule in access_control_config.policies or []:
        if rule[0] != "p" or len(rule) < 3:
            continue
        # Paths below the base paths: rules for all paths apply to both
        if (
            rule[2].startswith(f"{default}/") or key_match2(f"{default}/x", rule[2])
        ) and not key_match2(f"{base_path}/x", rule[2]):
            logger.warning(
                "Policy rule %r names the default path of the permissions API, "
                "which is at '%s' ('security.access_control.api_base_path'): "
                "the rule doesn't apply to it.",
                rule,
                base_path,
            )


def _remove_policies(
    adapter: Adapter, revision: int | None = None, force: bool = False
) -> bool:
    """Remove stored configured policy rules, if any.

    Apps refuse to start if stored configured rules cannot be checked for or
    removed, e.g., without the database, so that they never start with rules
    removed from their configuration in effect, as with `policies` set. The
    check gives up after `CONFIGURED_POLICIES_CHECK_TIMEOUT` seconds, so that
    startup fails soon (e.g., before the worker timeout of gunicorn) and is
    retried (e.g., by Kubernetes) until the database is available.

    Args:
        adapter: Casbin adapter of the app.
        revision: Revision of the configuration, if any (cf.
            :py:meth:`Adapter.set_configured_policies`).
        force: Remove the rules also if their revision is newer.

    Returns:
        `False` if the rules stay, as their revision is newer, otherwise `True`.

    Raises:
        pymongo.errors.PyMongoError: Checking for or removing stored
            configured rules failed, e.g., as the database is not available.
    """
    try:
        # Shorter than the client's server selection timeout (30 s by
        # default)
        with pymongo.timeout(CONFIGURED_POLICIES_CHECK_TIMEOUT):
            configured = adapter.has_configured_policies()
        # E.g., set via a config overlay that was removed since; if forced, also
        # without rules, for the revision
        applied = (configured or force) and adapter.set_configured_policies(
            [], revision, force
        )
        if configured and applied:
            logger.warning(
                "Removed stored configured policy rules, as "
                "'security.access_control.policies' is not set."
            )
        return applied or not (configured or force)
    except PyMongoError as exc:
        logger.error(
            "Could not check for or remove stored configured policy rules, "
            "which are removed on startup as "
            "'security.access_control.policies' is not set; refusing to start "
            "(is the database available, and may the app access it?): %s",
            exc,
        )
        raise


def _add_policies(
    adapter: Adapter,
    policies: list[list[str]],
    revision: int | None = None,
    force: bool = False,
    names: list[str] | None = None,
    base_paths: list[str] | None = None,
    protected_paths: list[str] | None = None,
) -> bool:
    """Replace the stored configured policy rules with the configured ones.

    All rules are validated before any stored rule is changed, so that
    invalid configurations leave stored rules unchanged.

    Args:
        adapter: Casbin adapter of the app.
        policies: Policy rules, each given as its policy type followed by its
            values.
        revision: Revision of the configuration, if any (cf.
            :py:meth:`Adapter.set_configured_policies`).
        force: Replace the rules also if their revision is newer.
        names: Names of the rules, if given as named rules; used in errors
            and logged.
        base_paths: Base paths of the app's APIs, for rules with the
            placeholder `{base_path}` (cf. :py:func:`_expand_base_path`).
        protected_paths: Paths that rules with the placeholder must not match
            (cf. :py:func:`_expand_base_path`).

    Returns:
        Whether the rules were replaced, i.e., unless their revision is newer.

    Raises:
        ValueError: A rule is invalid (cf. :py:func:`_expand_policies`).
    """
    expanded = _expand_policies(
        adapter.model, policies, names, base_paths, protected_paths
    )
    applied = adapter.set_configured_policies(expanded, revision, force)
    if applied and names is not None:
        logger.info("Named policy rules applied: %s", ", ".join(names) or "none")
    return applied


def _expand_policies(
    model: Any,
    policies: list[list[str]],
    names: list[str] | None = None,
    base_paths: list[str] | None = None,
    protected_paths: list[str] | None = None,
) -> list[list[str]]:
    """Expand and validate configured policy rules.

    Args:
        model: Casbin model.
        policies: Policy rules, each given as its policy type followed by its
            values.
        names: Names of the rules, if given as named rules; used in errors.
        base_paths: Base paths of the app's APIs, for rules with the
            placeholder `{base_path}` (cf. :py:func:`_expand_base_path`).
        protected_paths: Paths that rules with the placeholder must not match
            (cf. :py:func:`_expand_base_path`).

    Returns:
        The rules, with one rule per base path for those with the placeholder.

    Raises:
        ValueError: A rule is invalid for the model (cf.
            :py:func:`validate_rule`), or has the placeholder `{base_path}`
            and the app has no API, or it matches a protected path.
    """
    expanded: list[list[str]] = []
    for index, rule in enumerate(policies):
        try:
            rules = _expand_base_path(rule, base_paths or [], protected_paths or [])
            for _rule in rules:
                validate_rule(_rule[0] if _rule else None, _rule[1:], model)
        except ValueError as exc:
            if names is None:
                raise
            raise ValueError(f"Invalid policy rule '{names[index]}': {exc}") from exc
        expanded.extend(rules)
    return expanded


_PATH_PARAMETER = re.compile(r"\{([^{}]+)\}")


def _expand_base_path(
    rule: list[str], base_paths: list[str], protected_paths: list[str]
) -> list[list[str]]:
    """Replace the placeholder `{base_path}` in the values of a policy rule.

    An API at the root has an empty base path, so a value such as
    `{base_path}/*` then matches all paths of the app. Rules with the
    placeholder are meant for the app's APIs, so they must not match the
    permissions API that way: moving an API to the root must not silently
    open up who may manage policies. The check uses `keyMatch2`, as the default
    model does; custom models that match paths differently aren't covered.

    Args:
        rule: Policy rule: its policy type, followed by its values.
        base_paths: Base paths of the app's APIs.
        protected_paths: Paths that the rule must not match, i.e., those of
            the permissions API, as in its specification (e.g.,
            `/permissions/{id}`).

    Returns:
        The rule if it has no placeholder, with a warning if it matches one of
        `protected_paths` (it may be meant to, e.g., for delegating the
        management of rules); otherwise, a rule for each base path. A value
        that is only the placeholder is the path `/` for an API at the root.

    Raises:
        ValueError: The rule has the placeholder, but the app has no API, or
            it matches one of `protected_paths`.
    """
    if not any(BASE_PATH_PLACEHOLDER in value for value in rule[1:]):
        _warn_if_matches_api(rule, protected_paths)
        return [rule]
    if not base_paths:
        raise ValueError(
            f"Policy rule {rule!r} has the placeholder "
            f"'{BASE_PATH_PLACEHOLDER}', but the app has no API (`api.specs`)"
        )
    expanded = [
        [
            rule[0],
            *(value.replace(BASE_PATH_PLACEHOLDER, base) or "/" for value in rule[1:]),
        ]
        for base in base_paths
    ]
    for base in base_paths:
        for value in rule[1:]:
            if BASE_PATH_PLACEHOLDER not in value:
                continue
            expanded_value = value.replace(BASE_PATH_PLACEHOLDER, base)
            path = _get_matching_path(expanded_value, protected_paths)
            if path is not None:
                raise ValueError(
                    f"Policy rule {rule!r} has the placeholder "
                    f"'{BASE_PATH_PLACEHOLDER}', but with the base paths of "
                    f"the app's APIs, it also matches the permissions API "
                    f"('{path}'): limit it to the paths it is meant for"
                )
    return expanded


def _warn_if_matches_api(rule: list[str], protected_paths: list[str]) -> None:
    """Warn about a rule that grants access to the permissions API.

    Only rules of the type `p`, with the values subject, object and action, grant
    access. It isn't refused, as it may be meant to, e.g., for delegating the
    management of rules; those for admins, who have access anyway, are left out.

    Args:
        rule: Policy rule: its policy type, followed by its values.
        protected_paths: Paths of the permissions API (cf.
            :py:func:`_expand_base_path`).
    """
    if rule[0:1] != ["p"] or len(rule) < 3 or rule[1] == ADMIN_ROLE:
        return
    try:
        path = _get_matching_path(rule[2], protected_paths)
    except re.error:  # Not a valid pattern, which isn't a matter of this check
        return
    if path is not None:
        logger.warning(
            "Policy rule %r matches the permissions API ('%s'): whoever it applies "
            "to can use it with the rule's methods, and with write access, can make "
            "themselves admins.",
            rule,
            path,
        )


def _get_matching_path(value: str, paths: list[str]) -> str | None:
    """Get the first path of a specification that a value of a rule matches.

    Args:
        value: Value of a policy rule.
        paths: Paths, as in a specification (e.g., `/permissions/{id}`).

    Returns:
        The path, or `None` if it matches none of them.
    """
    for path in paths:
        # Any value of a path parameter: the rule may cover all of them (the
        # sample), or one of them (the pattern)
        sample = _PATH_PARAMETER.sub("id", path)
        pattern = _PATH_PARAMETER.sub(r":\1", path)
        if key_match2(sample, value) or key_match2(value, pattern):
            return path
    return None
