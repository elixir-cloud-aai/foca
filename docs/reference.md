# API reference

Reference of FOCA's public Python API, generated from its docstrings. For
configuration models, see [Configuration](configuration/index.md).

## App factory

::: foca.Foca

## Configuration access

::: foca.config.access
    options:
      members:
        - get_config
        - get_custom_config
        - get_collection

## Authentication

::: foca.security.auth
    options:
      members:
        - validate_token
        - current_token_info
        - current_claims
        - get_token_client
        - get_service_client
        - require_no_service_clients
        - InvalidTokenResolver

## Access control

::: foca.security.access_control.enforcement
    options:
      members:
        - enforce_access_control
        - is_permitted
        - is_permitted_for
        - get_current_subject
        - get_current_groups
        - get_current_roles
        - get_available_opt_in_roles
        - get_active_opt_in_roles
        - get_claim_groups
        - get_current_claims
        - get_current_group_values
        - get_current_client
        - get_on_behalf_of_user
        - locked_enforcer
        - add_resource_role
        - remove_resource_role
        - list_resource_roles
        - remove_resource
        - SubjectType

::: foca.security.access_control.ownership
    options:
      members:
        - add_owner
        - grant_role
        - revoke_roles
        - list_roles
        - list_subject_roles
        - resource_filter
        - is_admin
        - set_owner_field
        - owner_filter
        - LastOwner
        - UnknownUser
        - ResourceRole
        - SubjectResourceRole

::: foca.security.access_control.users
    options:
      members:
        - unknown_user_matcher

::: foca.security.access_control.me

::: foca.security.access_control.ownership_server
    options:
      members:
        - getResourceRoles
        - putUserRole
        - deleteUserRole
        - putGroupRole
        - deleteGroupRole

::: foca.security.access_control.refused_rules
    options:
      members:
        - check_refused
        - expand_refused_paths
        - may_apply_to
        - path_fields
        - validate_refused_path

::: foca.security.access_control.foca_casbin_adapter.adapter
    options:
      members:
        - Adapter

::: foca.security.access_control.foca_casbin_adapter.casbin_rule
    options:
      members:
        - CasbinRule
        - InvalidRuleError
        - validate_rule
        - validate_rule_value

## Gateway plugins

::: foca.plugins.base
    options:
      members:
        - Plugin
        - NotApplicable
        - Rejected
        - PluginError
        - API_VERSION
        - PHASES

::: foca.plugins.model

::: foca.plugins.context
    options:
      members:
        - Context

::: foca.plugins.store
    options:
      members:
        - Store
        - StoreError
        - StoreFullError
        - StoreSettings
        - StoreBackend
        - StoreEntry
        - MemoryStoreBackend
        - MongoStoreBackend
        - STORE_COLLECTION
        - STORE_INDEXES
        - STORE_SIZES_COLLECTION
        - STORE_ENTRY_OVERHEAD
        - entry_size
        - MIN_TTL
        - MAX_KEY_LENGTH
        - StoreMode

::: foca.plugins.engine
    options:
      members:
        - PluginHost
        - PipelineRun
        - StageResult
        - Attempt

::: foca.plugins.outcomes
    options:
      members:
        - NotAccepted
        - OutcomeUnknown
        - sanitize_error

::: foca.plugins.records
    options:
      members:
        - ResolvedPipeline
        - ResolvedStep
        - ResolvedAlternative
        - Execution
        - AttemptRecord

::: foca.plugins.stages
    options:
      members:
        - ForwardSnapshot
        - SnapshotPipeline
        - SnapshotStep
        - SnapshotAlternative
        - SnapshotPrincipal
        - SNAPSHOT_VERSION
        - MAX_SNAPSHOT_STATES_SIZE

::: foca.plugins.checks
    options:
      members:
        - default_outbound

::: foca.plugins.errors

!!! warning "Experimental: per-request pipelines and backends"

    The client-facing tags `gateway.pipeline` and `gateway.backends`, and
    the settings `client_pipelines` and `client_backends` that control
    them, are experimental: their shape and semantics may change in a later
    release, with the design of federated backend selection (cf.
    [#528](https://github.com/elixir-cloud-aai/foca/issues/528)). Client
    pipelines are disabled by default. The models and functions of
    `foca.plugins.selection` follow these tags.

::: foca.plugins.selection
    options:
      members:
        - parse_client_tags
        - parse_client_pipeline
        - apply_backend_selection
        - BackendSelection
        - ClientSelection

::: foca.plugins.loader
    options:
      members:
        - load_plugins
        - check_legacy_keys
        - LoadedPlugin

::: foca.plugins.provenance

::: foca.plugins.backends
    options:
      members:
        - BackendList
        - BackendListConfig
        - ServiceEntry
        - RegistryEntry
        - ApiType
        - RegistryError
        - BasicCredentialsConfig
        - ClientCredentialsConfig
        - check_client_credentials
        - uses_tokens
        - TokenProvider
        - get_credentials
        - token_audience
        - Credentials
        - CredentialsError
        - NO_CREDENTIALS
        - BackendSession
        - check_backends
        - LocationConfig
        - RegistryCache
        - select_services
        - clear_caches
        - API_TYPES

::: foca.plugins.routing
    options:
      members:
        - OrderedRouter
        - RouterConfig
        - RouterParams

::: foca.plugins.tags

::: foca.plugins.wes

::: foca.plugins.api

::: foca.plugins.runtime
    options:
      members:
        - GatewayApp
        - get_host
        - create_host
        - configure
        - get_backend_list
        - reset

::: foca.plugins.adapter

::: foca.plugins.testing

::: foca.plugins.pytest_plugin

## Errors

::: foca.errors.classes

::: foca.errors.fields

::: foca.errors.problems

::: foca.errors.exceptions
    options:
      members:
        - build_problem
        - problem_response
        - shorten_detail
        - register_exception_handler

## Service info

::: foca.api.service_info
    options:
      members:
        - getServiceInfo
        - get_service_info
        - build_service_info
        - check_service_info

::: foca.api.service_page
    options:
      members:
        - register_service_page

::: foca.utils.service_page
    options:
      members:
        - parse_markdown
        - Block
        - Span
        - format_font_family
        - get_contrast

::: foca.api.validation
    options:
      members:
        - BodyValidator
        - StrictParametersResolver

::: foca.utils.service_info
    options:
      members:
        - is_date
        - is_date_time
        - is_uri
        - InvalidServiceInfo
        - merge_service_info
        - validate_service_info
        - without_nulls
        - lookup_package_version
        - import_runtime_function
        - call_runtime_function

## Databases

::: foca.database.register_mongodb
    options:
      members:
        - create_mongo_client
        - get_mongo_client
        - get_mongo_db_name
        - IndexConflictError
        - register_mongodb
        - reopen_mongodb

::: foca.utils.db

## Command-line tool

::: foca.cli
    options:
      members:
        - main

## Utilities

::: foca.context

::: foca.deprecation

::: foca.audit
    options:
      members:
        - log

::: foca.utils.misc

::: foca.api.routes
    options:
      members:
        - Route
        - RouteMatch
        - get_routes
        - match

::: foca.utils.urls
    options:
      members:
        - check_url
        - check_url_fields
        - normalize_url
        - get_public_url
        - get_api_base_path
        - get_resource_path
        - InvalidURL
        - URLScheme
        - HTTP_SCHEMES
        - SUPPORTED_SCHEMES

::: foca.utils.http

::: foca.utils.logging
    options:
      members:
        - log_traffic
        - log_traffic_if
        - escape_log_value

## Testing

::: foca.testing.client

::: foca.testing.issuer

::: foca.testing.pytest_plugin
::: foca.utils.pagination
