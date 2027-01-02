# `security.access_control`

Policy-based access control with [Casbin](https://casbin.org/), including a
permissions API for managing policy rules.

```yaml
security:
  auth:
    issuers:
      - https://login.example.org/oidc/
    audience:
      - my-app
    service_clients:
      - client_id: conquest-client-id
  access_control:
    enabled: true
    enforce: true
    db_name: access_control_db
    collection_name: policy_rules
    model: policies.conf
    claim_groups: eduperson_entitlement
    group_mapping:
      "urn:example:group:my-app-admins#login.example.org": admin
    keep_group_subjects: true
    require_admin: true
    require_enforced: true
    required_roles: [admin, submitter]
    resource_roles_cover_custom_methods: false
    client_mapping:
      conquest-client-id: submitter
    resource_roles: [owner, maintainer]
    self_service: true
    policies:
      - [p, "*", /pets, "(GET)|(POST)"]
    policies_revision: 3
    policies_force: false
    users_migration: python -m my_app.namespace_users
    api_swagger_ui: true
    api_serve_spec: true
    api_enabled: true
    api_base_path: /admin/access-control
    api_refused_rules:
      policy_types: [g2]
      roles: [owner, maintainer]
      paths: ["{base_path}/tasks/*"]
    me_enabled: false
    me_path: /me
    me_hook: my_app.access.me_fields
    log_traffic: true
```

`policies_revision` and `policies_force` keep old pods from bringing back old
rules during rolling upgrades (cf. [Configured policies in rolling
upgrades](../deployment.md#configured-policies-in-rolling-upgrades)).

`users_migration` names the app's own migration of stored users, if it has one, in the
warning of [stored users of no trusted
issuer](../authentication.md#stored-users-of-no-trusted-issuer).

`api_enabled: false` removes the permissions API, and with it its Swagger UI and
specification, while policies are still enforced. `api_base_path` moves it, unless
`api_specs` sets its own (cf. [Configuring the
API](../access-control.md#configuring-the-api)). `me_enabled`, `me_path` and `me_hook`
configure an endpoint telling callers who they are (cf. [The current
caller](../access-control.md#the-current-caller)).

From FOCA 0.24.0 on, `api_refused_rules` lists policy types, roles and paths
of rules that the permissions API refuses to create or update (`400`), for example, so
that admins can't grant themselves access to the resources of others; by
default, none (cf. [Refusing rules in the
API](../access-control.md#refusing-rules-in-the-api)). Earlier versions refuse
to start with the setting (unknown field). Paths are `keyMatch2` patterns of
full request paths (`*` only after `/`) and may start with `{base_path}`; the
app refuses to start (`ValueError`) if one does but the app has no API.
Warnings are logged for refused policy types that the model doesn't define, for
refused paths if the model has no fields that are paths or groups paths via a
role definition whose policy type isn't refused (for example, `g2` of
`default_model.conf`), and, without the API (`api_enabled: false`), for the
setting, which then has no effect.

`resource_roles_cover_custom_methods` is off by default. Set to `true`, roles on a
resource also cover its custom methods (for example, a role on `/tasks/1` covers
`POST /tasks/1:cancel`; cf. [resource-scoped
roles](../access-control.md#resource-scoped-roles)).

Access control requires `enabled: true` and trusted token
[`issuers`](auth.md); the other options are rejected otherwise. With
`enforce: true`, policies are enforced on all operations that require
authentication. `client_mapping` maps [service
clients](../authentication.md#service-tokens) (`security.auth.service_clients`)
to roles; other clients cannot be mapped. `opt_in_roles` lists roles
(of `group_mapping`) that apply only to requests asking for them in the header
`opt_in_header` (default: `X-Request-Roles`), for example, for an admin mode (see
[opt-in roles](../access-control.md#opt-in-roles)); by default, there are
none. Roles that no group is mapped to yet are allowed (for example, in an app's
base config), with a warning on startup. `resource_roles` are the roles
that the [resource ownership](../access-control.md#resource-ownership) helpers
grant and revoke. `policies` can also be given as named rules, so that
config overlays can change single rules (see [configuring
policies](../access-control.md#configuring-policies)). See [Access
control](../access-control.md) for how policies, roles and the permissions API
work.

## Syncing rules outside of startup

Stored configured rules are replaced on startup, unless
`sync_policies_on_startup: false`, for which run
[`foca sync-policies`](../cli.md#sync-policies) as a step of your deployment.

## Startup checks

Some settings keep the app from working as intended. When access control
is enabled, `Foca.create_app()` checks them, and refuses to start
(`ValueError`) or logs a warning, naming what to change:

- **Admins:** the groups (via `group_mapping`) and service clients (via
  `client_mapping`) mapped to the role `admin` are logged (`INFO`). If none
  is mapped to it and no rule of `policies` grants it (for example, `[g,
  "user:https://login.example.org/oidc/|alice", admin]`), a warning is logged, as nobody is then an admin
  via mappings or configured rules. Rules for groups (`group:<value>`)
  count only if `claim_groups` is set and group claim values are used as
  group subjects (see below). Only direct
  grants are checked: a rule granting `admin` to a role (for example, `[g, ops,
  admin]`) or to a service client (`client:<client ID>`) counts, whether
  or not any subject can get that role or is that client. Roles
  granted via stored policy rules (for example, via the permissions API) are not
  checked, and still apply. With `require_admin: true`, the app refuses to
  start (`ValueError`) instead, before anything is stored; set it if the
  app needs admins, for example, to manage resources of others. It defaults to
  `false` and requires `enabled: true`.
- **Model:** `model` is a path, or `foca:<file>` for a model that FOCA ships:
  `default_model.conf`, `resource_role_model.conf` or, for admins with only granted
  rights, `granted_rights_model.conf` (see [configuring the
  model](../access-control.md#configuring-the-access-control-model)).
- **Enforcement:** with `require_enforced: true`, the app refuses to start unless
  `enforce: true` is set, for apps that must not run without it. It requires
  `enabled: true`.
- **Required roles:** the app refuses to start (`ValueError`) if a role of
  `required_roles` isn't mapped from a group or service client, one of
  `resource_roles`, or granted by a `g` or `g2` rule of `policies`. Roles granted via
  stored policy rules aren't checked, as the database may not be available yet.
- **Group claim:** the app refuses to start (`ValueError`) if
  `group_mapping` maps groups, but no group claim is set, neither
  `claim_groups` nor that of any trusted issuer
  (`security.auth.issuers[].claim_groups`), as no mapping would then
  apply, and if `claim_groups` has surrounding whitespace, as the claim is
  looked up as written. An empty `group_mapping` without a group claim is
  allowed, with a warning, as users then have no groups.
- **Group subjects:** if `group_mapping` is set, but `keep_group_subjects`
  is not, group claim values are not used as group subjects
  (`group:<value>`): rules and [roles granted to
  groups](../access-control.md#granting-roles-to-groups) don't apply, and
  the resource ownership helpers refuse to grant them. This is logged as a
  warning if a rule has a group as its subject, in `policies` or stored
  (for example, written via the permissions API), otherwise at `INFO`, as apps that
  only map groups to roles lose nothing. Set `keep_group_subjects: true` if
  the app grants roles to groups.
- **Users:** users are named in rules with the namespace of their issuer
  (`user:<namespace>|<subject>`, cf. [several trusted
  issuers](../authentication.md#several-trusted-issuers)). Users without
  namespace are fine only if an issuer keeps its subjects bare (`namespace:
  ""`). Rules naming a user that no trusted issuer has, for example, without
  namespace (`user:alice`), apply to nobody, so that a missed migration
  (for example, of admins) would go unnoticed.
    - **Configured rules:** the app refuses to start if a rule of `policies`
      names such a user. The error names the rules (by name for [named
      rules](../access-control.md#configuring-policies), otherwise by
      position), but not the users. Name the users with namespace (for example,
      `user:https://login.example.org/oidc/|alice`), or keep the subjects
      of the issuer bare.
    - **Custom models:** with a `model` that is neither one that FOCA ships
      (`foca:<file>`) nor a copy of one (compared without whitespace and
      comments), configured rules naming such users are only warned about,
      as the model may match users in other ways (for example, `user:*` with
      `keyMatch`).
    - **Stored rules:** a warning is logged if a stored rule names such a
      user (for example, written via the permissions API, or stored before FOCA
      0.23.0, cf. [Migrating to
      0.23.0](../migration-0.23.md#subjects-are-always-namespaced-by-issuer)).
      It says whether users without any namespace, with another one, or both
      were found; what to do depends on whose users they are (see [stored
      users of no trusted
      issuer](../authentication.md#stored-users-of-no-trusted-issuer)). This
      check runs where stored configured rules are replaced (on startup, or with
      [`foca sync-policies`](../cli.md#sync-policies)). It covers the subjects
      of rules, that is, their first values.
- **Opt-in roles:** the opt-in roles and their header are logged
  (`INFO`), and a warning is logged for opt-in roles that no group is
  mapped to (no user can opt in to them), and if CORS is enabled but
  doesn't allow the header. This also runs without access control, as
  gateway plugins use the roles, too. Opt-in settings under which roles
  could apply without opt-in (for example, rules granting them) already fail
  validation of the configuration (see [opt-in
  roles](../access-control.md#opt-in-roles)).
- `keep_group_subjects` without `group_mapping` (no effect) and several
  trusted `issuers` with group claims (their values are not namespaced by
  issuer) are
  warned about, too, and so is the removal of stored configured rules if
  `policies` is not set (see [configuring
  policies](../access-control.md#configuring-policies)).

Messages name the settings to change, and contain no claim values other
than configured group names. Without access control, none of these checks
run. See [startup checks](../deployment.md#startup-checks) for all of
FOCA's checks.

::: foca.models.config.AccessControlConfig
    options:
      members: false

::: foca.models.config.RefusedRulesConfig
    options:
      members: false
