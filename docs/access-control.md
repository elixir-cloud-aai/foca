# Access control

FOCA provides configurable, [Casbin][casbin-docs]-based access control:
policies can be enforced on all operations of an app (using the claims of
validated bearer tokens), managed via a permissions API and per resource
(e.g., for resource owners). This guide explains how it works and how to
configure it; the [configuration reference](configuration/access-control.md)
lists all options.

## Why do we need it?

This feature is designed to allow you to create more secure applications. You
may need to restrict the API usage on the basis of specific users or perhaps
create user groups with access to specific functionalities. For example, user A
should be allowed to read a resources, while user B should _also_ be able to
modify/write to that resource. User C, on the other hand, should not be able to
access that resource at all!

To address this and similar use cases, [FOCA][res-foca] provides configurable
access control based on the popular [Casbin][casbin-docs] project.

## How does it work?

The access control model is abstracted into a configuration file based on the
**PERM (Policy, Effect, Request, Matchers) metamodel**. You can provide the
required model definition as per your particular use case. Policies can then be
defined on the basis of that model, stored in a MongoDB database and enforced
on incoming requests based on the matchers and effects defined in the policies.

The flow described above is highlighted in the schema below (taken from
[Casbin][casbin-docs]):

![Casbin Flow][img-casbin-flow]

### PERM Model

The PERM model is composed of four foundations - Policy, Effect, Request,
Matchers - describing the relationship between resources and users.

#### Policy

A _policy_ defines _who can do what_ or _who has what permissions_.

The basic syntax for a policy is

```console
p = sub, obj, act, eft
```

which can be read as: Who(`sub`) can/cannot(`eft`) do what(`act`) on some
resource(`obj`)?

#### Effect

An _effect_ can be understood as a model in which a logical combination
judgment is performed on the result of a matcher. For example:

```console
e = some(where(p.eft == allow))
```

This statement expressed that if the matching strategy result `p.eft` has the
result of (some) `allow`, then the final result is `True` and access is
granted.

Here `eft` can be either `allow` or `deny`. If it is not included (which is
frequently the case), the default value is `allow`.

In the [above diagram](#how-does-it-work), as per the defined policy:

1. John has permission to read `RECORD1`
2. John has no permission to modify/write to `RECORD1`
3. Harry has permission to read `RECORD1`
4. Harry has permission to modify/write to `RECORD1`

#### Request

A _request_ defines the names and order of parameters to be passed to the
matchers. A basic request is a tuple object, requiring at least a subject
(accessed entity), object (accessed resource) and action (access method).

For instance, a request definition may look like this:

```console
r = sub , obj, act
```

In the [above diagram](#how-does-it-work), as per the incoming request:

1. John wants to read `RECORD1`
2. John wants to modify/write to `RECORD1`

#### Matchers

A _matcher_ integrates the request (`r`) and policy (`p`). For example:

```console
m = r.sub == p.sub && r.act == p.act && r.obj == p.obj
```

This simple and common matching rule means that if the requested parameters
(entities, resources, and methods) are equal, that is, if they can be found in
the policy, then the policy result (`p.eft`) is returned.

## Configuration

Access control is disabled by default. Enable it via
`security.access_control.enabled`; FOCA then registers the policy
collection, the Casbin adapter and the permissions API. As the permissions
API requires bearer tokens, trusted token issuers must be configured via
`security.auth.issuers`. All other access control options require `enabled:
True`; FOCA refuses to start otherwise.

Note that which operations of your API require authentication is defined by
the security requirements of the operations in your API specifications, not
by FOCA's configuration.

You can tweak the default access control behavior by setting a number of
configuration parameters:

```yaml
security:
  auth:
    issuers:
      - https://login.example.org/oidc/
    audience:
      - my-app
  access_control:
    enabled: True
    model: access_control_model_definition
    api_specs: 'path/to/your/access/control/specs'
    api_swagger_ui: False
    api_serve_spec: False
    db_name: access_control_db_name
    collection_name: access_control_collection_name
    enforce: False
    claim_identity: sub
    subject_prefix: "user:"
    claim_groups: group_claim
    group_mapping:
      group_claim_value: role
    resource_roles_cover_subpaths: True
    id_charset: ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789
    id_length: 6
    self_service: False
    policies:
      - [p, "*", /pets, GET]
    log_traffic: True
```

> The application created with this config would provide an access control
> model `model`. Corresponding permissions could be accessed and altered
> by a user with admin permissions via the endpoints defined in `api_specs`
> (FOCA's default specification if not set), at
> `/admin/access-control/permissions` by default (cf. `api_base_path`).
> Permissions will be stored
> in collection `collection_name` of MongoDB database `db_name`.
>  
> Cf. the [API model][docs-models-access-control] for further options and details.

### Configuring the database

FOCA sets up a MongoDB database and collection to manage permission resources.
Default names are set to `access_control_db` and `policy_rules`,
respectively. To manually set the names, provide values for the `db_name` and
`collection_name` parameters, respectively.

If `db_name` is the name of one of the app's databases (as configured in
`db.dbs`), the permission collection is added to that database, and the app's
collections are kept. In that case, `collection_name` must differ from the
names of the app's collections in that database; otherwise, FOCA refuses to
start.

Next to the policy collection, FOCA keeps a collection
`<collection_name>_changes` (e.g., `policy_rules_changes`) recording which
rules changed, so that app instances notice changes without loading all
rules again (cf. [scaling](#scaling)); it must not be an app collection
either. Rules and their changes are always read from the primary of a
replica set, also if the app's connection prefers secondaries
(`readPreference` in `MONGO_URI`), so that app instances do not keep rules
older than the changes they read.

### Configuring the API

FOCA comes with a default API for configuring permission resources, served
at `/admin/access-control`. To move it, set `api_base_path`, an absolute path
without trailing slash or dot segments. Paths in these docs assume the default:

```yaml
security:
  access_control:
    api_base_path: /internal/permissions
```

Rules are matched against request paths, so what you write for the API has to
follow it:

- Rules for the old path don't apply anymore, which is logged for `policies`, but
  not for rules stored via the API.
- Moved under paths that a literal rule grants (e.g., `/api/v1/*`), the API is
  open to those it applies to, and with write access, they can make themselves
  admins. FOCA logs a warning for all `policies` other than those of admins that
  match the API, also at the default path, as they can be deliberate (e.g.,
  delegating the management of rules). Rules with `{base_path}` are refused instead
  (cf. [Configuring policies](#configuring-policies)). Rules stored via
  the API aren't checked.
- A base path that overlaps with one of the app's APIs is pointed out with a
  warning, as the operations of each can shadow those of the other.
- A base path of one of the app's APIs is refused.

If you manage policies through the configuration (`policies`) only, set
`api_enabled: false` to take the API off the internet. It isn't registered, its
paths respond with `404`, so policies can't be managed at runtime anymore, and
they are enforced as before. The other `api_*` settings and `self_service` then
have no effect, and a warning is logged if `api_specs` or `self_service` is set.
Rules stored earlier via the API stay in effect, and `policies` doesn't remove
them, so delete those you don't want anymore before switching the API off;
afterwards, only the database can. The roles of owners keep working, too.

You can also provide a custom [Swagger 2.x or
OpenAPI 3.x][res-openapi] definition for `/permissions` endpoints via
`api_specs`. It wins over `api_base_path`, with a warning if that is explicitly
set: its `servers` (or `basePath`) define where the endpoints are
served, and the `operationId` of each operation which controller handles it
(e.g., FOCA's default controllers in
`foca.security.access_control.access_control_server`, or your own). FOCA's
controllers that add or change rules take the request body as `body`, so you
needn't set `x-body-name`; `x-body-name: permission`, as in FOCA's
specification before 0.22.0, still works, but is deprecated, and other names
fail.

The Swagger UI and the specification of the permissions API are not served
by default. Set `api_swagger_ui: True` to serve the Swagger UI, together with
the specification, which the UI needs (`api_serve_spec: False` is then
rejected), or `api_serve_spec: True` to serve the specification only.

Requests to FOCA's default controllers and their responses are logged (cf.
[`log_traffic`](utilities.md#logging-requests-and-responses)), as in FOCA
0.14; set `log_traffic: False` to not log them. Your own controllers log
their traffic as they are decorated.

Rules created via `POST /permissions` get a random identifier of `id_length`
characters (4 to 64, default: 6) drawn from `id_charset` (letters, digits,
`-`, `.`, `_` and `~`; default: letters and digits), which together must allow
for at least one million different identifiers. Identifiers are unique:
FOCA creates a unique index on them and retries with a new identifier if a
generated one exists already. If stored rules share identifiers (e.g., rules
stored by previous FOCA versions), the index cannot be created: FOCA logs an
error and stores rules without guaranteeing unique identifiers. To resolve
this, delete or re-create (e.g., via `POST /permissions`) the rules with
duplicate identifiers and restart the app. Identifiers supplied via `PUT
/permissions/{id}` must have the same length and characters; otherwise, the
request is rejected with `400`.

The specs and controllers used by default can be accessed via the links below:

* [Default Specifications][default-specs]
* [Default Controller Definitions][default-controllers]

### Configuring policies

Policy rules the app relies on (e.g., which roles may do what) can be set via
`policies`, each given as its policy type followed by its values:

```yaml
security:
  access_control:
    policies:
      - [p, "*", /services, POST]
      - [p, owner, "/services/:id", "(PUT)|(DELETE)"]
      - [g, "user:https://login.example.org/oidc/|alice", admin]
```

Users are named with the namespace of their issuer, by default the issuer
(cf. [several trusted issuers](authentication.md#several-trusted-issuers)).
FOCA refuses to start if a configured rule names a user that no trusted
issuer has, e.g., without namespace (with a custom model, it only warns),
and logs a warning on startup if a stored rule does (see [startup
checks](configuration/access-control.md#startup-checks)).

On startup, FOCA validates the rules against the model (cf. [rule
values](#rule-values)), refusing to start if any rule is invalid. It then
replaces the stored configured rules with those of the configuration:
configured rules that were removed from the configuration are removed,
missing ones are added, and unchanged ones are kept, with their identifiers.
The configuration is the only place to change configured rules: the
permissions API responds with `409` to requests to change or delete them
(configured rules not in effect yet, e.g., of an instance that is still
starting, are not found, `404`, by requests to get or delete them),
and the [resource role helpers](#resource-scoped-roles) keep them, with a
warning. Other stored rules (e.g., added via the permissions API) are kept,
also if they have the values of a configured rule. With `policies: []`, all
configured rules are removed. Without `policies`, stored configured rules
are removed, too, with a warning (e.g., if they were set via a config
overlay that was removed since). Apps with access control thus need the
database on startup also without `policies`, as with them: if checking for
stored configured rules (within 5 seconds) or removing them fails, e.g., as
the database is not available yet, the app refuses to start, with an error,
so that it never starts with rules removed from its configuration in
effect. Orchestrators such as Kubernetes restart it until the database is
available.

Configured rules are replaced atomically, so that requests are always
checked against either the previous or the new configured rules, never a
mix, also while app instances with different rules start concurrently (e.g.,
during a rolling update) or if a startup fails midway; no MongoDB
transactions are needed. FOCA stores the new rules as a new generation and
then makes it the active one, in a single write to a document with
identifier (`_id`) `configured_policies` in the policy collection; only
then, rules of the previous generation are removed. Only the configured
rules of the active generation are loaded and listed by the permissions API,
which changes no configured rules of any generation. If instances with different rules start
concurrently, the rules of the instance that activates its generation last
are kept, unless the stored rules have a newer revision (`policies_revision`, cf.
[Configured
policies in rolling
upgrades](deployment.md#configured-policies-in-rolling-upgrades)), which also keeps
older instances from replacing them later on, or removing them. Rules of generations
that never became active (e.g., because an
instance failed while storing them) are removed on a later startup, once
older than an hour (by the clocks of the instances, which must be
synchronized), as are rules of generations not created by FOCA. Configured
rules stored by FOCA 0.16 and earlier are used until the first startup with
a later version replaces them.

!!! warning "Upgrading from FOCA 0.16 and downgrading"
    Instances of FOCA 0.16 and earlier ignore generations: while they still
    serve requests (e.g., during a rolling update to a later version), they
    check requests against the configured rules of all generations, and if
    they start, they replace the configured rules of the later version.
    Upgrade all instances before changing configured rules, and do not start
    older instances once a later version has started. To downgrade, delete
    the document with identifier `configured_policies` and all configured
    rules (`configured: true`) first; the older version stores its
    configured rules again on startup.

!!! warning "Apps sharing a policy collection"
    All apps using the same policy collection must configure the same rules:
    each startup replaces the configured rules of the others, also if
    `policies` is not set. A revision (`policies_revision`) applies to the
    collection, too, so it would block the others. By default, all FOCA apps on the same MongoDB
    server use the same policy collection (`access_control_db.policy_rules`):
    apps on a shared external MongoDB must set their own `db_name`.

Rules can also be given as a mapping of names to rules (named rules), so
that config overlays can add, change or remove (`null`) single rules without
restating the others (see [named
entries](configuration/index.md#named-entries)):

```yaml
security:
  access_control:
    policies:
      create-services: [p, "*", /services, POST]
      owners-manage: [p, owner, "/services/:id", "(PUT)|(DELETE)"]
      alice-admin: [g, "user:https://login.example.org/oidc/|alice", admin]
```

Named rules are stored like listed ones (names are not stored, so switching
between both forms does not change stored rules); their names are logged on
startup, and errors name the invalid rule. As with `policies: []`, removing all
named rules removes all configured rules. Apps that expect operators to adapt
their rules should use named rules. To remove a rule that an overlay added
(e.g., to an app without policies), remove it from the overlay; if no
rules remain, the configured rules are removed on the next startup (see
above).

!!! danger "Review overlays like code"
    Rules in overlays grant rights: a broad rule (e.g., `[p, "*", "/*",
    GET]`) also applies to operations it was not meant for, including the
    permissions API, which then exposes all rules to any authenticated user.
    Limit rules to the paths they are meant for.

Rules can use the placeholder `{base_path}` instead of the base path of the
app's API, so that a change of the base path (e.g., for a new version of the
specification) doesn't mean rewriting every rule:

```yaml
security:
  access_control:
    policies:
      - [p, "*", "{base_path}/services", POST]
      - [p, owner, "{base_path}/services/:id", "(PUT)|(DELETE)"]
```

FOCA replaces the placeholder on startup, before validating and storing the
rules, so stored rules have the actual paths. If the app has several APIs
(`api.specs`), a rule with the placeholder stands for one rule per API. For an
API at the root, the base path is empty (a value of only `{base_path}` becomes
`/`). The permissions API isn't one of the app's APIs, so rules with the
placeholder aren't meant for it: if one matches it anyway (e.g., `{base_path}/*`
for an API at the root), the app refuses to start (`ValueError`), so that moving
an API doesn't open up who may manage policies. The check matches paths as the
default model does (`keyMatch2`), so review such rules yourself if your model
matches paths differently. If the app has no API, rules with the placeholder make
it refuse to start, too.

Rules that depend on the app's data, such as roles on resources, are better
managed by the app (cf. [resource-scoped roles](#resource-scoped-roles)).

### Configuring the access control model

Access control works on the basis of model definitions. If a custom model
definition is not provided via parameter `model`, a [role-based access control
(RBAC) model definition][default-model] will be used by default. To learn more
on writing your own custom models, refer to the [Casbin
documentation][res-casbin-models].

## Enforcing policies with OIDC tokens

Policies can be enforced on all operations of an app's API specifications
through configuration alone:

```yaml
security:
  auth:
    issuers:
      - https://login.example.org/oidc/
    audience:
      - my-app
    # Only needed if group claims are not in access tokens
    userinfo_claims:
      - eduperson_entitlement
  access_control:
    enabled: True
    model: path/to/resource_role_model.conf
    enforce: True
    claim_groups: eduperson_entitlement
    group_mapping:
      "urn:example:group:admins#login.example.org": admin
```

With `enforce: True`, every operation that requires authentication (i.e.,
that has non-empty `security` requirements, either on the operation or the
specification level) is checked against the policies, using the full request
path as the object and the HTTP method as the action. Policies are enforced
_after_ the bearer token was validated (e.g., by FOCA's
`foca.security.auth.validate_token`). Requests are denied with `403` if no
policy allows them. Denials are logged at `INFO` with the method, the route
(the path template of the operation, e.g., `DELETE /items/{id}`) and the
subject; the request path, which holds values of the request (e.g., path
parameters), is logged at `DEBUG` only.

* Operations with `security: []` are not enforced, i.e., they are public.
  The same applies to operations with optional authentication, i.e., with an
  empty security requirement alternative (e.g., `security: [{bearerAuth: []},
  {}]`; see [optional tokens](authentication.md#optional-tokens)).
* Single operations can opt out via `x-foca-access-control: false`.
* Operations are selected as resolved by Connexion, so operations of path
  items defined via `$ref` are enforced, too.
* `enforce: True` requires `enabled: True`; FOCA refuses to start
  otherwise.
* Specifications with `disable_auth: true` have no security requirements, so
  none of their operations are enforced, i.e., they are all public. FOCA logs
  a warning on startup if `enforce: True` is set as well.
* With `enforce: False` (default), policies are only enforced on the
  permissions API and on controllers decorated with
  `foca.security.access_control.enforce_access_control`, which applies the
  same checks to a single controller.

### Checking other paths

`foca.security.access_control.is_permitted_for()` asks "may the current caller
do this on that path?", e.g., to show only the actions a client can take or
the resources it can open. `foca.utils.urls.get_resource_path()` builds the
path of a resource below the base path of the API, as used in policies, and
`foca.utils.urls.get_api_base_path()` returns the base path itself:

```python
from foca.security.access_control import is_permitted_for
from foca.utils.urls import get_resource_path


def getPet(id: str) -> dict:
    pet = ...
    pet["can_delete"] = is_permitted_for(get_resource_path("pets", id), "DELETE")
    return pet
```

`is_permitted_for(path, method="GET")` makes the decision for the token and
the [opt-in roles](#opt-in-roles) of the current request:

* It is `False` if no route to an operation serves the path and method directly
  (e.g., if the request would be redirected, and for the Swagger UI, the served
  specification and routes added to Flask directly), and `True` if the route doesn't enforce
  policies (e.g., public or self-service operations, and those with
  `x-foca-access-control: false`).
* On routes that enforce policies, it is the decision of the policies. Callers
  who can't be identified (e.g., without a token) are not permitted; there is
  no `401`, unlike with `is_permitted()`.
* It decides on policies only: an operation that doesn't enforce policies may
  still require a token, and its controller may check more. `OPTIONS` requests,
  which Flask answers itself, aren't decided this way.
* The caller is who the current operation validated. Public operations
  (`security: []`) don't validate tokens, so callers count as anonymous there;
  use [optional authentication](authentication.md) (`security: [{bearerAuth:
  []}, {}]`) instead.
* Denials are logged as `DEBUG`, as no request was denied. Each call on a route
  enforcing policies checks the database for changes of rules, so avoid calling
  it for many resources in one request; for listings, see
  `resource_filter()` under [resource ownership](#resource-ownership).

Paths aren't percent-encoded, as in policies: `is_permitted_for()` takes the
request path of the resource as Flask sees it.

`get_api_base_path()` and `get_resource_path()` work during requests and on
startup (in an app context), when there is no request:

```python
from foca.utils.urls import get_api_base_path, get_resource_path

get_api_base_path()  # "/ga4gh/registry/v1"
get_resource_path("services", "abc")  # "/ga4gh/registry/v1/services/abc"
```

The API is the one handling the current request (the API of the request's
operation, if FOCA registered it), or else the app's only API (`api.specs`).
Apps with several APIs that call them without a request name an operation of
the API (`get_api_base_path("getServices")`, `get_resource_path("services",
operation_id="getServices")`, with the `operationId` as in the specification);
otherwise, they raise a `RuntimeError`, and a `LookupError` if no API has the
operation. An API at the root has an empty base path, so that paths can be
appended. `get_resource_path()` raises a `ValueError` for segments that are
empty, dot segments (`.`, `..`) or wildcards of policy rules (`*`, or starting
with `:`), or have slashes.

Use the path for [roles on resources](#resource-scoped-roles) and with
`is_permitted_for()`, which match it literally. Don't add a path with identifiers
from clients to the policies yourself (`add_policy()`): values of policy rules
are patterns, including regular expressions, so a rule for a resource called `.*`
would apply to all others.

`is_permitted_for()` works without a request, too, but there is no caller
then: only routes that don't enforce policies are permitted.

### The current caller

Clients often need to know who the caller is and what they may do, e.g., to show or
hide admin functions. With `me_enabled`, FOCA serves `GET /me` for that. It's off by
default, so that apps with their own endpoint aren't affected:

```yaml
security:
  access_control:
    enabled: true
    me_enabled: true
    # Optional
    me_path: /me
    me_hook: my_app.access.me_fields
```

Any caller with a valid token may call it, policies aren't enforced on it, and requests
without a token get `401`. The response is:

```json
{
  "subject": "alice",
  "client": null,
  "groups": ["curator"],
  "admin": false,
  "admin_available": true
}
```

- `subject` is the caller's identifier (`get_current_subject()`), `null` if the token
  has none.
- `client` is the client ID of [service clients](#service-clients)
  (`get_current_client()`), otherwise `null`.
- `groups` are the roles from the caller's group claims (`get_current_groups()`).
- `admin` tells whether the caller is an admin on this request (`is_admin()`). With
  [opt-in roles](#opt-in-roles), it takes asking for it.
- `admin_available` tells whether the caller is one, or may opt in to the role `admin`.
  Roles that other opt-in roles grant via rules don't count.

`me_hook` names a function without arguments that returns further fields for the
response. It runs during the request, so it can use the same helpers, and they can't
replace the fields above, on which clients rely. If it can't be imported, the app
doesn't start; if it fails, the request fails with `500`.

```python
from typing import Any

from foca.security.access_control.ownership import list_subject_roles
from foca.utils.urls import get_resource_path


def me_fields() -> dict[str, Any]:
    path = get_resource_path("services")
    return {"services": [role.id for role in list_subject_roles(path)]}
```

The app doesn't start if another route has the path, or if one of its APIs has the
base path `/`: then, declare the endpoint in that API, with the operation ID
`foca.security.access_control.me.getMe`, without `me_enabled`, and with
`x-foca-access-control: false`, if policies are enforced on it otherwise. `me_hook`
applies to it as well. The endpoint isn't part of the permissions API, so it doesn't
depend on `api_enabled`. Rules for its path don't apply, so it needs none.

cloud-registry's own `GET /me` maps to this one as follows:

| cloud-registry | FOCA |
| --- | --- |
| `user_id` | `subject` |
| `admin` | `admin` |
| `admin_available` | `admin_available` |
| `may_add_service_types`, `service_types_pending`, `services` | Fields of `me_hook` |

### Requiring login for reads

Many apps make reads public (operations with `security: []`). Operators who
want all reads to require login, except, e.g., `GET /service-info`, can do so
in a config overlay, without changing the app, by combining a [spec
patch](configuration/api.md#patching-specifications) with a [named policy
rule](#configuring-policies). This requires that the app uses a named
specification and named policy rules, and enforces policies (`enforce:
True`).

!!! danger "With great power comes great responsibility"
    Patches and rules in overlays can weaken or remove authentication and
    access control as easily as they add it. Review them like code and check
    the startup logs, which list the applied patches and named rules and warn
    of operations that patches make public.

Given an app whose specification (named `my-api` in its configuration, with
base path `/api`) makes `GET /items` and `GET /items/{id}` public, and protects
other operations, e.g., `GET /items/{id}/permissions` for owners only:

```yaml title="overlay.yaml"
api:
  specs:
    my-api:
      patches:
        # require a token for the public reads, except `/service-info`
        - paths:
            /items:
              get:
                security:
                  - bearerAuth: []
            /items/{id}:
              get:
                security:
                  - bearerAuth: []
security:
  access_control:
    policies:
      # any authenticated user may read what was public
      read-items: [p, "*", /api/items, GET]
      read-item: [p, "*", "/api/items/:id", GET]
```

The patch sets the security requirements of each public read operation (here
with the app's security scheme `bearerAuth`); operations not listed, such as
`GET /service-info`, stay public. As the operations now require
authentication, policies are enforced on them, so the rules allow `GET` of
these operations for any authenticated user (`*`); `:id` matches a single
path segment, so `/api/items/:id` does not match `/api/items/1/permissions`.
Without the rules, reads would be denied with `403` unless other rules allow
them. The rules are added to the app's rules, which are kept. Use the app's
actual specification name, base path and security scheme; for an app that
lists its specifications or rules, the overlay has to restate them.

!!! warning "Wildcard objects allow protected reads, too"
    Rules only allow, so a rule with a wildcard object, e.g., `[p, "*",
    "/api/*", GET]`, lets any authenticated user read _every_ path under
    `/api`, including resources and permissions that the app's rules allow
    for owners only. Give one rule per operation that the patch protects,
    with the path as in the specification (`:id` for `{id}`).

### Identity and group claims

The subject is taken from the claims of the **already validated** token,
from the claim set via `claim_identity`. If not set, the claim set via
`security.auth.claim_identity` (default: `sub`) is used, i.e., the same claim
that token validation requires. Use a stable identifier assigned by the
identity provider (like `sub`), not a claim users may choose or change (like
`preferred_username` or `email`). Requests with validated tokens lacking that
claim are denied with `401`.

If `claim_groups` is set, the values of that claim (a list or a single
string) are additionally checked as subjects, i.e., they act as roles. If
the identity provider only provides the claim via user info, not in access
tokens (e.g., `eduperson_entitlement` with some identity providers), add
it to [`security.auth.userinfo_claims`](configuration/auth.md). With
several trusted issuers whose tokens list groups in different claims, set
`claim_groups` per issuer in [`security.auth.issuers`](configuration/auth.md),
which replaces the global one for that issuer's tokens; an empty one takes
no groups from them. If `group_mapping` is set, claim values are mapped to
roles, and values without mapping are ignored, unless `keep_group_subjects`
is set: then all claim values are _additionally_ used as group subjects
(e.g., `group:vo-members`),
as without `group_mapping` (see [granting roles to
groups](#granting-roles-to-groups)). Access is granted if any of the subjects
is allowed.
This way, no rules are needed per user for group-based access, e.g., for
administrators. Only map claim values to global roles such as `admin`:
roles of `resource_roles` (by default, `owner` and `maintainer`) are
rejected on startup, as a mapped role is a subject of its own, which matches
the rules of that role on _every_ resource (e.g., all members of the group
would own all tasks). FOCA logs the groups mapped to `admin` on startup,
and warns if no group, service client or configured rule is granted it, or
if group settings keep groups from applying (see [startup
checks](configuration/access-control.md#startup-checks)).

!!! warning "Several trusted issuers"
    Subjects are namespaced by issuer (e.g.,
    `user:https://login.example.org/oidc/|alice`; cf. [several trusted
    issuers](authentication.md#several-trusted-issuers)), but group claim
    values are not: with several trusted issuers
    (`security.auth.issuers`), a rule for `group:<value>`, and a `group_mapping` of
    `<value>`, apply to tokens of _all_ trusted issuers. If several issuers
    can issue the same group claim value to different users (e.g., if users
    can create groups at one of them), these users get each other's rights,
    up to administrator rights. Only trust several issuers together with
    group claims if their group claim values cannot collide, e.g., because
    they are assigned by the same identity provider, or take no groups from
    the tokens of the other issuers (`claim_groups: ""` in
    `security.auth.issuers`). FOCA logs a warning on startup if access
    control is enabled with several trusted issuers that have group claims.

To keep users, groups and roles apart, subjects are namespaced in rules:

| Subject | In rules | Example |
| --- | --- | --- |
| User identifier, namespaced by issuer | prefixed with `subject_prefix` (default: `user:`) | `user:https://login.example.org/oidc/|alice` |
| Group claim value without `group_mapping` or with `keep_group_subjects` | prefixed with `group:` | `group:vo-members` |
| Client ID of a [service client](#service-clients) | prefixed with `client:` | `client:conquest` |
| Role (from `group_mapping`, `client_mapping` or `g` rules) | as is | `admin` |

This way, a user whose identifier equals a role name (e.g., `admin`), or an
identity provider group of that name, is not granted that role. For the same
reason, `subject_prefix` must not be empty and must not overlap with
`group:` or `client:`. All rules, including those for the permissions API,
must use these forms (e.g., `p, user:https://login.example.org/oidc/|alice,
/admin/access-control/permissions, GET`); rules naming unprefixed user
identifiers, or users without the namespace of their issuer, do not match.

In your controllers, use `get_current_subject()` and `get_current_groups()`
to get the subject (without prefix; namespaced by issuer) and roles of the current request, and
`get_current_group_values()` to get the values of its group claim
(`get_claim_groups(issuer)` returns the group claim applying to tokens of an
issuer) as is
(neither mapped nor prefixed); `get_current_claims()` returns a copy of all
claims of its token. While `get_current_groups()` returns the roles from
group claims only, `get_current_roles()` returns all roles that access
control applies to the request: also the role of a service client
(`client_mapping`) and roles granted via global role rules (`g`), also
transitively (e.g., to restrict features of the app to roles):

```python
from foca.security.access_control import (
    get_current_group_values,
    get_current_groups,
    get_current_roles,
    get_current_subject,
)
```

### Opt-in roles

By default, roles mapped from group claims apply to every request of their
members: users in an admin group act as admins all the time, also for
everyday tasks. To follow the principle of least privilege, make such roles
_opt-in_: they then apply only to requests that ask for them in the header
`opt_in_header` (default: `X-Request-Roles`), e.g., when a UI switches to an
admin mode:

```yaml
security:
  access_control:
    claim_groups: eduperson_entitlement
    group_mapping:
      "urn:example:group:my-app-admins#login.example.org": admin
    opt_in_roles: [admin]
```

```console
curl -H "Authorization: Bearer $TOKEN" -H "X-Request-Roles: admin" ...
```

Without the header, an admin's request gets the permissions of a regular user,
plus those of their other roles; with it, it gets admin permissions. The
header lists roles separated by commas, compared exactly. Asking for a role
grants nothing that the token's groups don't entitle to: roles that the
subject doesn't have, and roles that aren't opt-in, are ignored. Opt-in roles
apply to everything that uses the roles of a request: enforcement,
`get_current_groups()`, `get_current_roles()`, `is_admin()`, self-service
listings and the [roles of gateway plugins](plugins.md).

Groups get opt-in roles via `group_mapping`. An app's base config can make
a role opt-in before its deployments map groups to it: until they do, no
user can opt in to the role, and the app warns of it on startup. Check
that warning after deploying: a misspelled opt-in role (e.g., `Admin` for
`admin`) is only warned of, and the mapped role then applies without
asking for it. Like mapped roles, opt-in roles must not be `resource_roles`
or start with a prefix of subjects.

Rules must not grant opt-in roles (e.g., `[g, "user:alice", admin]`, also
resource-scoped `g2` rules), not even to other opt-in roles (e.g., `[g,
superadmin, admin]`), as the role would then apply without asking for it: the app refuses to start if
configured rules of `policies` do, the permissions API refuses such rules
(`400`), and stored ones (e.g., from before the roles were made opt-in) are
warned about when policies are first loaded; revoke them and map groups to
the roles instead. Opt-in roles may grant other roles (e.g., `[g, admin,
editor]`). Roles of [service clients](#service-clients)
(`client_mapping`) always apply.

Apps tell clients which opt-in roles a user may use and which apply to the
current request, e.g., in a `/me` endpoint:

```python
from foca.security.access_control import (
    get_active_opt_in_roles,
    get_available_opt_in_roles,
)


def get_me() -> dict:
    return {
        "admin_available": "admin" in get_available_opt_in_roles(),
        "admin": "admin" in get_active_opt_in_roles(),
    }
```

With opt-in roles, responses have the header in `Vary`, so that caches keep
the responses of both modes apart. Browser apps on other origins need the
header in [`security.cors.allow_headers`](configuration/cors.md) (allowed by
default, `*`); FOCA warns on startup if it isn't allowed, matching
header names ignoring case and patterns (e.g., `X-.*`) as flask-cors does.
Object groupings of custom models (e.g., `g2 = _, _` for paths) must not
use names of opt-in roles, as all `g*` rules are checked as role rules.

### Service clients

Requests with [service tokens](authentication.md#service-tokens) of service
clients (`security.auth.service_clients`) are enforced with the subject
`client:<client ID>` instead of the token's subject, so that a client never
gets the rights of a user of the same name and vice versa. Group claims
apply as for users, if service tokens have them. To give service clients
roles without rules per client, map them to roles via `client_mapping`; only
service clients can be mapped. As for `group_mapping`, mapped roles must not
be roles of `resource_roles` (e.g., `owner`), which the mapped clients would
otherwise have on every resource, and must not start with `subject_prefix`,
`group:` or `client:`, as the mapped clients would otherwise get the rights
of that subject:

```yaml
security:
  auth:
    service_clients:
      - client_id: conquest
  access_control:
    enabled: True
    client_mapping:
      conquest: submitter
    policies:
      - [p, submitter, /tasks, "(GET)|(POST)"]
```

Requests with this client's service tokens are checked as `client:conquest`
and `submitter`, also if they lack the identity claim (`claim_identity`).
Rules may also name `client:conquest` directly. Tokens that the client
obtained for users are user tokens and are checked as their users.

In your controllers, `get_current_client()` returns the client ID of the
service client of the current request (`None` for user tokens), and
`get_on_behalf_of_user()` the user that a service client allowed to act for
users names (cf. [service tokens](authentication.md#service-tokens)). Use
them, e.g., to make the user a gateway acts for, or else the calling client,
the owner of a new resource: pass `subject_type="client"` and the client ID
(without `client:`) to the [resource role helpers](#resource-scoped-roles):

```python
from foca.security.access_control import (
    add_resource_role,
    get_current_client,
    get_current_subject,
    get_on_behalf_of_user,
)


def postTask(**kwargs):
    resource = ...  # create resource
    user = get_on_behalf_of_user()
    client = get_current_client()
    if user is not None:
        add_resource_role(subject=user, role="owner", resource=resource)
    elif client is not None:
        add_resource_role(
            subject=client, role="owner", resource=resource, subject_type="client"
        )
    else:
        add_resource_role(
            subject=get_current_subject(), role="owner", resource=resource
        )
```

`get_on_behalf_of_user()` rejects requests of other callers that name a user
with `403 Forbidden`; call it in every controller that should honor the
header, so that clients notice when they are not allowed to act for users.
Invalid users (e.g., empty, or with a comma, which policy rules can't hold)
are rejected with `400 Bad Request` (cf. [service
tokens](authentication.md#service-tokens)).

`add_owner(resource)` does the same in one call (see [resource
ownership](#resource-ownership)).

### Resource-scoped roles

FOCA ships a [reference model][resource-role-model] for resource-scoped
roles. It supports rules like the following:

```console
p, *, /services, POST                            # any authenticated user
p, owner, /services/:id, (GET)|(PUT)|(DELETE)    # owners: full access
p, maintainer, /services/:id, (GET)|(PUT)        # maintainers: read/update
p, owner, /services/:id/permissions, (GET)|(PUT) # owners: manage access
p, group:vo-members, /services/:id, GET          # raw group claim value
g2, user:ls|alice, owner, /services/123          # alice owns /services/123
g2, group:team-x, maintainer, /services/123      # team-x maintains it
g, user:ls|bob, admin                            # bob is an admin
```

(Users of an issuer with the namespace `ls`; cf. [several trusted
issuers](authentication.md#several-trusted-issuers).)

Actions (HTTP methods) in `p` rules are regular expressions that must match
the _whole_ method: `GET` matches `GET` only (not, e.g., a method containing
`GET`), and `(GET)|(PUT)` matches `GET` and `PUT`.

Subjects with role `admin`, assigned via `g` rules or mapped from group
claims, may do everything. Read operations can be made public via
`security: []`. Note that the paths are the full request paths, including
any base path of your API.

Roles granted on a resource also apply to its sub-paths, split on `/`: owning
`/services/123` covers `/services/123/permissions`, but not `/services/1234`.
This way, endpoints below a resource, such as an endpoint for owners to manage
access to their resource, are enforced like the resource itself. Sub-path
matching only makes a role _apply_ there; what the role may do is still
decided by `p` rules. In the example above, owners may manage access, while
maintainers may not, as no rule allows them to. Trailing slashes in resource
paths are ignored, and roles granted on `/` only apply to `/` itself. Set
`resource_roles_cover_subpaths: False` to only match the exact resource path.

Set `resource_roles_cover_custom_methods: True` for [custom
methods](https://google.aip.dev/136) such as `POST /tasks/1:cancel`: roles on
`/tasks/1` then also apply to them. It's off by default, and not for apps whose
resource identifiers may contain `:`, as `/tasks/1:2` would then count as a custom
method of `/tasks/1`.

As with sub-paths, what a role may do is decided by `p` rules, which can't name a
custom method: in `keyMatch2`, a `:` starts a variable up to the next `/`. So
`/tasks/:id` also matches `/tasks/1:cancel`, and `/tasks/1:cancel` also matches
`/tasks/12`. Only the HTTP method tells them apart, so an owner's
`[p, owner, /tasks/:id, POST]` allows all `POST` operations on these paths. If roles
need to differ between custom methods, check that in the controller.

Which subjects get which roles on which resources depends on your app's
domain and is up to your app. FOCA provides helpers to manage resource-scoped
roles (`g2` rules) in your controllers, e.g., to make the creator of a
resource its owner, let owners manage access to their resources, and clean up
when a resource is deleted:

```python
from flask import request

from foca.security.access_control import (
    add_resource_role,
    get_current_subject,
    list_resource_roles,
    remove_resource,
    remove_resource_role,
)


def postService(**kwargs):
    service_id = ...  # create resource
    add_resource_role(
        subject=get_current_subject(),
        role="owner",
        resource=f"{request.path.rstrip('/')}/{service_id}",
    )
    return service_id


def deleteService(id, **kwargs):
    ...  # delete resource
    remove_resource(request.path)
    return id
```

`list_resource_roles(resource)` returns the subjects and roles granted on a
resource, and `remove_resource_role(subject, role, resource)` revokes a
single role. The helpers take and return user identifiers without prefix and
add `subject_prefix` to the rules themselves. `add_resource_role()` raises a
`ValueError` for empty subjects and for roles starting with
`subject_prefix`, `group:` or `client:`: as Casbin resolves roles
transitively, granting, e.g., the "role" `group:auditors` to a user would
otherwise give the user all rights of that group. `remove_resource_role()`
accepts both, so
that existing rules with them can be revoked; it removes all stored copies of
a rule, and `list_resource_roles()` returns each subject and role pair
once, also if a rule was stored more than once (e.g., by concurrent
requests).

`remove_resource(resource)` revokes the roles granted on exactly `resource`,
not those granted on its sub-paths (e.g., `/services/123/files` for
`/services/123`) or on the path with a trailing slash; revoke these
separately, e.g., via `list_resource_roles()` and `remove_resource_role()`.
Neither helper removes rules set via [`policies`](#configuring-policies), as
they would be added again on the next start, nor does FOCA's Casbin adapter
when a single rule is removed via the enforcer (e.g.,
`remove_grouping_policy()`).
Other stored copies of such rules (e.g., also added via the permissions API)
are removed, but the role still applies: `remove_resource_role()` then
returns `False`, and both helpers log a warning. Remove such rules from the
configuration instead. `remove_resource()` returns `True` if it revoked any
role, i.e., if it removed a valid rule that is not also configured. It also
removes invalid rules stored on the resource, which do not count as revoked
roles, and returns `False` for rules that a concurrent call removed first.

#### Granting roles to groups

Resource-scoped roles can also be granted to groups, e.g., to let a team
maintained as a group in the identity provider own a resource. Pass
`subject_type="group"` and the group claim value (as is, without `group:`)
to `add_resource_role()` and `remove_resource_role()`; the helpers prefix it
with `group:` in the rule (e.g., `g2, group:<value>, owner, /services/123`).
As users and groups are prefixed differently, a user and a group of the same
name never get each other's roles. Roles granted to a group apply to every
user whose group claim (`claim_groups`) contains the value. If you also map
group claim values to roles via `group_mapping`, set `keep_group_subjects:
True`, as group claim values are otherwise not used as subjects:

```yaml
security:
  access_control:
    claim_groups: eduperson_entitlement
    group_mapping:
      "urn:example:group:admins#login.example.org": admin
    keep_group_subjects: True
```

When running several instances of your app (e.g., during rolling updates),
only enable `keep_group_subjects` once all instances run a FOCA version that
supports it: older versions reject the option, and instances without it deny
access via roles granted to groups.

`list_resource_roles(resource, subject_type="group")` lists the groups
(without `group:`) and their roles on a resource, `subject_type="user"` the
users (without `subject_prefix`). Without `subject_type`, all subjects are
listed, users without prefix and all other subjects as is (e.g.,
`group:<value>`), as in previous versions; as a user identifier may start
with `group:`, this is ambiguous, so new code should always pass
`subject_type`.

`add_resource_role()` logs a warning when granting a role to a group while
`group_mapping` is set and `keep_group_subjects` is not, as the role would
not apply. The warning names neither the role, the group nor the resource,
which may come from clients; they are logged at `DEBUG`.

Which users may grant roles to which groups is up to your app. FOCA does not
check whether a group exists or who may grant roles to it; anyone allowed to
call your endpoint could otherwise grant, e.g., ownership of their resource
to any group, or roles that give members access they should not have. A
sensible default is to only let users grant roles to groups they are members
of, and only roles meant to be granted:

```python
from foca.errors import FieldError, Forbidden, InvalidFieldsProblem, json_pointer
from flask import request

from foca.security.access_control import (
    add_resource_role,
    get_current_group_values,
)

GRANTABLE_ROLES = {"owner", "maintainer"}


def _invalid(field, detail):
    # Clients get the field by default (cf. `exceptions.validation_reasons`)
    return InvalidFieldsProblem(
        [FieldError(detail=detail, code="invalid-value", pointer=json_pointer(field))]
    )


def putServicePermissions(id, body, **kwargs):
    if body["subject_type"] not in {"user", "group"}:
        raise _invalid("subject_type", "Must be 'user' or 'group'.")
    if body["role"] not in GRANTABLE_ROLES:
        raise _invalid("role", "Is not a role that can be granted.")
    if body["subject_type"] == "group" and (
        body["subject"] not in get_current_group_values()
    ):
        raise Forbidden
    add_resource_role(
        subject=body["subject"],
        role=body["role"],
        resource=request.path.rsplit("/", 1)[0],
        subject_type=body["subject_type"],
    )
```

Also keep in mind that:

* Only accept roles from an allowlist of roles users may grant (e.g., not
  `admin`). The helpers already reject roles starting with `subject_prefix`
  or `group:`, so that users cannot make themselves members of other groups,
  but any other role is granted as given. If your app stored resource roles
  before this check was added, look for resource-scoped role rules (by
  default `g2`) whose role (`v1`) starts with `subject_prefix` or `group:`
  and remove them (e.g., via `remove_resource_role()` or the permissions
  API). To revoke a rule whose subject starts with `group:`, pass
  `subject_type="group"`. FOCA logs a warning for each such rule on the
  first policy load of each app instance (per worker process), but does not
  remove them. The permissions API stores rules as given, i.e., it does not
  apply this check, so only let trusted administrators (by default, subjects
  with role `admin`) write rules via it.
* Only map group claim values (`group_mapping`) and service clients
  (`client_mapping`) to global roles such as `admin`, not to names of
  resource-scoped roles such as `owner` or `maintainer`: a mapped role is a
  subject of its own, which matches the `p` rules of that role on _every_
  resource (e.g., all members of the group would own all services). Roles of
  `resource_roles` are rejected on startup; if you use other names for
  resource-scoped roles, add them to `resource_roles` or keep them out of
  the mappings yourself.
* Declare `subject_type` (and, ideally, `role`) as an `enum` in your API
  specification, so that invalid values are rejected with `400` before your
  controller is called; the helpers raise a `ValueError` for unsupported
  subject types, which would otherwise result in `500`.
* Group membership is taken from the claims of each request's token (or user
  info), so a role granted to a group applies as long as the identity
  provider lists the user as a member; removing a user from the group only
  takes effect once their tokens (or cached user info) no longer list it.
* Only use group claims whose values are controlled by the identity provider
  or group managers you trust (e.g., `eduperson_entitlement`), not values
  users may choose themselves.
* Group claim values containing commas or line breaks, or longer than
  allowed for rule values (see [rule values](#rule-values)), cannot be used
  in rules; the helpers raise a `ValueError` for them.

#### Policy types

The helpers manage `g2` rules by default. For models defining resource-scoped
roles under another name, pass it via `ptype` (e.g., `ptype="g3"`). The
helpers raise a `ValueError` if the model does not define that role type with
three fields (subject, role, resource), e.g., with the default model, whose
`g2` groups objects, or if a value is not valid in rules (see [rule
values](#rule-values)).

### Resource ownership

Many apps let users create resources that belong to them, e.g., services in a
registry or tasks in a task execution service: the creator becomes the owner,
owners let others access the resource, and users only see their own
resources, while admins see everything. FOCA's ownership helpers implement
this on top of the [resource role helpers](#resource-scoped-roles), following
the behaviour of [cloud-registry][res-cloud-registry], ELIXIR On-Cloud's
service registry:

* `add_owner(resource)` makes the creator of a resource its owner: the user
  that an allowed service client [acts for](#service-clients), otherwise the
  calling service client, otherwise the calling user. Pass users that service
  clients name in request fields as `on_behalf_of`, so that they are checked
  like the header, and `subject` (and `subject_type`) only to choose the
  owner yourself, as it is not checked against the caller.
* `grant_role(resource, subject, role)` grants a user (or, with
  `subject_type`, a group or service client) a role, replacing the roles it
  had on the resource, and returns the previous ones. The new role is stored
  before the others are removed, so the subject keeps a role throughout
  (e.g., a maintainer promoted to owner); concurrent grants for the same
  subject and resource leave it with one role, that of the grant stored
  last (ordered by a timestamp of the database server in the field
  `granted` of stored rules; rules without it count as the oldest).
  `revoke_roles(resource, subject)` revokes them. Both raise `LastOwner`
  (`409 Conflict`) instead of removing or downgrading the last owner of a
  resource, so that every resource keeps an owner, which may be a group.
  `grant_role()` (and `add_owner()`) raise `ValueError` for subjects to
  which the role wouldn't apply: groups while group claim values aren't
  used as subjects, clients that aren't service clients, and, with the
  models that FOCA ships, users that no trusted issuer has (e.g., `alice`
  without the namespace of an issuer that namespaces its subjects; see
  [several trusted issuers](authentication.md#several-trusted-issuers)),
  for which they raise `UnknownUser`, a `ValueError` (importable from
  `foca.security.access_control`). From FOCA 0.24.0 on, they raise it.
  Stored owner roles of such groups and clients don't count as owners;
  those of such users still do (e.g., granted before the issuer namespaced
  its subjects), so that a resource that only they own keeps an owner, and
  owners whose role applies can be added to it. All of them can be revoked,
  except the last owner; nor are other owners revoked or downgraded while
  only such users would be left as owners.
* `list_roles(resource)` lists the roles granted on a resource: users first,
  then groups and service clients, as `ResourceRole(subject_type, subject,
  role)`.
* `resource_filter(prefix)` returns a MongoDB filter for listings: all
  resources for admins (`{}`), otherwise those that the calling user or
  service client, or one of its groups, has any role on (e.g., `{"id":
  {"$in": ["1", "2"]}}`), or the user that an allowed service client acts
  for (only the user's direct roles; see the notes below).
  `list_subject_roles(prefix)` lists these roles (e.g., for an endpoint
  telling users which resources they have roles on). Like
  `add_owner()`, both take users named in request fields as `on_behalf_of`.
  Only resources directly below the prefix count, e.g., `/tasks/1` for
  `/tasks`, but not `/tasks/1/logs`. The filter only selects by identifier,
  so if a collection holds resources under several prefixes (e.g., files of
  several projects), combine it with a filter for the scope (e.g.,
  `{"project": "x", **resource_filter("/projects/x/files")}`), also for
  admins.
* `is_admin()` tells whether the caller has the role `admin`, which may do
  everything in the [reference model][resource-role-model]: mapped from its
  groups (`group_mapping`) or its service client (`client_mapping`), or
  granted via `g` rules.

The helpers grant and revoke the roles configured via `resource_roles`
(default: `owner` and `maintainer`; it must contain `owner` and must not
contain `admin`, which is fixed). `grant_role()` rejects other roles with a
`ValueError`, so that users cannot grant, e.g., `admin`, as well as roles
that would not apply: to groups while group claim values are not used as
subjects (`group_mapping` without `keep_group_subjects`), and to clients
that are not service clients. Otherwise, a resource could be left with only
owners that never apply. Roles not in `resource_roles` (e.g., granted via
`add_resource_role()`) are listed, but neither replaced nor revoked by
`revoke_roles()`, which returns `False` if the subject has no roles to
revoke (also for subjects that cannot have roles). Owners whose role does
not apply (e.g., groups granted the role before `keep_group_subjects` was
unset) do not count as owners for the last-owner rule. Every role change is
logged on level `INFO`, naming the resource, the subject, the caller and the
previous roles, and each change of a rule goes to the
[audit log](configuration/log.md#audit-log).

In `resource_role_model.conf`, admins may do everything. For apps where
operators must not see all user data, use the model `foca:granted_rights_model.conf`
instead (the prefix names a model that FOCA ships). It's the same but for that:
admins only have the rights that rules grant them, so give them those they need:

```yaml
security:
  access_control:
    model: foca:granted_rights_model.conf
    policies:
      - [p, admin, "/admin/access-control/*", GET]
```

Write access to the permissions API amounts to all rights, as whoever has it can
grant themselves any role, and read access shows who has which role on which
resource. So keep write access to a separate, trusted role, limit what it can
write with [`api_refused_rules`](#refusing-rules-in-the-api), or set
[`api_enabled: false`](#configuring-the-api) and manage rules in the configuration.

For resources with personal data (e.g., tasks or datasets that only their owners
may see, admins included), use `granted_rights_model.conf`, and either turn the
permissions API off or refuse in it the rules that would grant access to such
resources: resource-scoped roles (`g2`), the roles that have rights on them (e.g.,
`owner` and `maintainer`, which `g` rules could otherwise grant on all resources)
and their paths (see [Refusing rules in the API](#refusing-rules-in-the-api)).

`is_admin()` is then always `False`, so that the helpers treat admins as anyone else:
`resource_filter()` limits them to resources they have roles on, and they can't
manage resources without owners. This goes for all models with global and
resource-scoped roles whose matcher doesn't start with `g(r.sub, "admin") ||`, also
if it has other rules for admins (e.g., only read access).

For example, an app whose users only see their own tasks:

```yaml
security:
  access_control:
    enabled: True
    model: path/to/resource_role_model.conf
    enforce: True
    claim_groups: eduperson_entitlement
    group_mapping:
      "urn:example:group:admins#login.example.org": admin
    keep_group_subjects: True
    policies:
      - [p, "*", /api/tasks, "(GET)|(POST)"]
      - [p, owner, "/api/tasks/:id", "(GET)|(DELETE)"]
      - [p, maintainer, "/api/tasks/:id", GET]
```

```python
from flask import request

from foca import get_collection
from foca.security.access_control import add_owner, remove_resource, resource_filter


def CreateTask(**kwargs):
    task_id = ...  # create task
    add_owner(f"{request.path}/{task_id}")
    return {"id": task_id}


def ListTasks(**kwargs):
    tasks = get_collection(db="myDb", collection="tasks")
    return {
        "tasks": [{"id": t["id"]} for t in tasks.find(resource_filter(request.path))]
    }


def DeleteTask(id, **kwargs):
    ...  # check that the task exists and may be deleted
    # before deleting, so that nobody can act on the task meanwhile, and
    # after, to revoke roles granted meanwhile
    remove_resource(request.path)
    ...  # delete task
    remove_resource(request.path)
    return {"id": id}
```

The resource paths are full request paths, including the base path of the
API, as policies are enforced on them; the collection path passed to
`resource_filter()` must match the prefix of the paths passed to
`add_owner()`. Revoke all roles on a deleted resource via `remove_resource()`.
Apps that let owners manage access expose endpoints (e.g.,
`PUT /tasks/{id}/permissions/users`, naming the user in the request body)
calling `grant_role()` and `revoke_roles()`, or route them to FOCA's
[ready-made controllers](#endpoints-for-managing-roles). Name users in the
request body or query rather than in the path: they are namespaced by issuer
(e.g., `https://login.example.org/oidc/|alice`), and proxies that merge
slashes or decode paths would change them in paths.

```python
import logging

from foca.errors import FieldError, InvalidFieldsProblem, json_pointer
from flask import request

from foca import get_collection
from foca.security.access_control import grant_role

logger = logging.getLogger(__name__)


def PutTaskUserRole(id, body, **kwargs):
    resource = request.path.removesuffix("/permissions/users")
    tasks = get_collection(db="myDb", collection="tasks")
    try:
        grant_role(
            resource,
            body["user"],
            body["role"],
            exists=lambda: tasks.count_documents({"id": id}) > 0,
        )
    except ValueError as exc:
        # messages may name configuration options and quote the role and
        # the user, so they are logged at DEBUG only
        logger.info("Role not granted")
        logger.debug("Role not granted: %s", exc)
        raise InvalidFieldsProblem(
            [
                FieldError(
                    detail="Can't be granted to this user.",
                    code="invalid-value",
                    pointer=json_pointer("role"),
                )
            ]
        ) from None  # the cause quotes the values, also in logged tracebacks
    return {"user": body["user"], "role": body["role"]}
```

Such endpoints are enforced by policies such as `p, owner,
/api/tasks/:id/permissions/*, (GET)|(PUT)|(DELETE)`. `LastOwner` and
`NotFound` result in `409` and `404` responses. As for
`add_resource_role()`, which groups a caller may grant roles to is up to the
app; cloud-registry only lets owners grant roles to groups they are members
of (cf. `get_current_group_values()`), and admins to any group.

Keep in mind that:

* Checking for other owners and changing roles is not atomic, as policy
  rules are stored one by one. If concurrent requests remove each other's
  owner roles, each restores the owner role it removed when no owner is left,
  and raises `LastOwner`. Concurrent requests granting a subject different
  roles may leave it with both, and a request failing halfway (e.g., if the
  database becomes unavailable) may leave a subject with fewer roles, or a
  resource without owners; roles are revoked before others are granted, so
  that failures leave fewer rights, not more. Admins can fix such cases.
  Non-owner roles are not granted on resources without owners.
* A resource may be deleted while a role on it is granted, which would leave
  the role behind. Pass a function checking that the resource still exists
  as `exists` to `grant_role()` and `revoke_roles()`: if it returns `False`
  after the role was granted, the role is revoked again, and `NotFound`
  (`404`) is raised. Deleting a resource should revoke its roles both before
  and after deleting it (cf. `DeleteTask()` above), so that roles granted
  meanwhile are revoked, too. If deleting then fails, the resource is left
  without roles, i.e., only admins can access it; so only revoke them once
  the resource is going to be deleted.
* Listings consider roles of the caller itself and of its groups (with
  `keep_group_subjects`, if `group_mapping` is set). A service client acting
  for a user lists the resources of the _user_ instead, but only those the
  user has roles on directly, as service tokens carry no groups of the user.
  Admin rights stay the client's own (`client_mapping`): a client acting for
  an admin does not see everything, and an admin client does, also when
  acting for a user. Access to the listed resources is still enforced as the
  client.
* `resource_filter()` lists the identifiers of all resources the caller has
  roles on in the filter, so it suits apps where users have roles on up to a
  few thousand resources. Like enforcement, the helpers use the shared,
  cached enforcer and indexed lookups (cf. [scaling](#scaling)).

#### Ownership by document field

Apps whose resources only ever belong to their creator can store the owner
in the resource's document instead, without policy rules per resource:

* `set_owner_field(document)` sets the field `owner` (or `field`) of a
  document to be stored to the creator, as `{"iss": ..., "type": ...,
  "sub": ...}`: the issuer of the request's token, and the type (`user` or
  `client`) and identifier of the subject the request is attributed to, as
  for `add_owner()`: the user that an allowed service client [acts
  for](#service-clients), otherwise the calling service client (by client
  ID), otherwise the calling user (by `claim_identity`, namespaced as
  returned by `get_current_subject()`). Store the document afterwards, so
  that the owner is written together with the resource.
  Users that service clients act for are assumed to be of the issuer of the
  client's token, as their issuer is not known.
* `owner_filter()` returns a MongoDB filter for the documents the caller
  owns (e.g., `{"owner.iss": "https://login.example.org/", "owner.type":
  "user", "owner.sub": "alice"}`), or `{}` for admins, as
  `resource_filter()` does (see the notes above on admins and clients
  acting for users). Callers that cannot own documents (e.g., without
  token) get a filter matching none (`{"owner": {"$in": []}}`).

Policies then let callers use the operations, and the controllers restrict
them to the caller's documents, e.g.:

```yaml
security:
  access_control:
    policies:
      - [p, "*", /api/tasks, "(GET)|(POST)"]
      - [p, "*", "/api/tasks/:id", "(GET)|(DELETE)"]
```

```python
from foca.errors import NotFound

from foca import get_collection
from foca.security.access_control import owner_filter, set_owner_field


def CreateTask(body, **kwargs):
    task = {"id": ..., **body}  # create task
    set_owner_field(task)
    get_collection(db="myDb", collection="tasks").insert_one(task)
    return {"id": task["id"]}


def GetTask(id, **kwargs):
    tasks = get_collection(db="myDb", collection="tasks")
    task = tasks.find_one({"id": id, **owner_filter()}, projection={"_id": False})
    if task is None:
        # also for tasks of others, so that their existence is not revealed
        raise NotFound()
    return task
```

Index the owner fields for listings (e.g., `{"owner.sub": 1, "owner.type":
1, "owner.iss": 1}`, cf. [`db.dbs`](configuration/db.md)).

Choose ownership by document field over [resource
ownership](#resource-ownership) if resources are never shared and users may
create many of them: it needs no policy rules (and thus no memory in each
app instance, cf. [scaling](#scaling)) and no separate write, and listings
filter by owner rather than by the identifiers of all resources of the
caller. It does not support sharing (other roles, groups or service clients
acting on resources they do not own), unless the app adds it, and FOCA's
[endpoints for managing roles](#endpoints-for-managing-roles), the
`list_roles()` and `list_subject_roles()` helpers and the
[self-service](#self-service) endpoints do not cover such resources. The two
approaches can be combined for different kinds of resources of an app.

#### Endpoints for managing roles

Instead of writing controllers like `PutTaskUserRole()` above, apps can route
operations of their API specifications to FOCA's ready-made controllers in
`foca.security.access_control.ownership_server`, under paths of their
choice:

| Controller | Example operation | Response |
| --- | --- | --- |
| `getResourceRoles` | `GET /tasks/{id}/permissions` | roles on the resource, as `subject_type`, `subject` and `role` (cf. `list_roles()`); paged and filtered on request (see below) |
| `putUserRole` | `PUT /tasks/{id}/permissions/users` with `{"user": "...", "role": "..."}` | the granted role, replacing others (cf. `grant_role()`) |
| `deleteUserRole` | `DELETE /tasks/{id}/permissions/users?user=...` | the user identifier (a JSON string), after revoking their roles (cf. `revoke_roles()`) |
| `putGroupRole` | `PUT /tasks/{id}/permissions/groups/{group}` with `{"role": "..."}` | as `putUserRole`, for a group |
| `deleteGroupRole` | `DELETE /tasks/{id}/permissions/groups/{group}` | as `deleteUserRole`, for a group |

The controllers take the resource from the route: the request path up to its
last path parameter (e.g., `/api/tasks/1` for `/api/tasks/1/permissions` and
`/api/tasks/1/permissions/users`), or, for groups, up to the path parameter
before the group, which is the last one (e.g., `/api/tasks/1` for
`/api/tasks/1/permissions/groups/devs`). Path parameters may have any names,
and resources may be identified by several (e.g.,
`/projects/{p}/files/{f}/permissions`).

Users are named outside the path, as they are [namespaced by
issuer](authentication.md#several-trusted-issuers) (e.g.,
`https://login.example.org/oidc/|alice`): in paths, proxies that merge
slashes (e.g., nginx's `merge_slashes`) or decode paths would change them,
and routes and rules would need `format: path` and `*`. `putUserRole` takes
the user from the request body (`user`), and `deleteUserRole` from the query
parameter `user`, which clients percent-encode (e.g.,
`?user=https%3A%2F%2Flogin.example.org%2Foidc%2F%7Calice`; a literal `+`
must be sent as `%2B`, as `+` is decoded as a space); a request
without a user, with an empty one, or (in the query) with several is
rejected with `400`. Declare both in the specification, as in the example
below. `deleteUserRole` reads the parameter from the query string itself, as
Connexion passes the caller as argument `user` to controllers of secured
operations, replacing the query parameter; in wrappers, `kwargs["user"]` may
be either, so get the caller from `get_current_subject()`. The user
controllers refuse routes ending in a path parameter (e.g., the user's, as
before FOCA 0.23.0) with `500`, as they would take the wrong resource. The `PUT`
operations take the role as `"role"` in the body; an `enum` of the role in
the specification, as in the example below, rejects other roles before the
controller is called, and should list the roles of `resource_roles`.

* Resources without owners are not found (`404`), so that roles cannot be
  granted on resources that do not exist. Admins are the exception if an
  existence check finds the resource (see [adopting ownership in an existing
  app](#adopting-ownership-in-an-existing-app)).
* The controllers cannot know whether a resource still exists, so a role
  granted while the resource is deleted would be left behind. To revoke it
  again (`404`), route to a wrapper passing an existence check as `exists`
  (cf. `grant_role()`), which also serves as an alias; `exists` (like
  `body`, which holds request bodies) must therefore not be the name of a
  parameter of these operations:

    ```python
    from foca import get_collection
    from foca.security.access_control import ownership_server


    # `id` is the path parameter of the task in the route
    def putTaskUserRole(**kwargs):
        tasks = get_collection(db="myDb", collection="tasks")
        return ownership_server.putUserRole(
            exists=lambda: tasks.count_documents({"id": kwargs["id"]}) > 0,
            **kwargs,
        )
    ```

* Roles not in `resource_roles`, and roles that cannot be granted to the
  subject (cf. `grant_role()`), are rejected with `400`. Users that no trusted
  issuer has (e.g., without the namespace of an issuer that namespaces its
  subjects; `UnknownUser` of `grant_role()`) get the code `unknown-user` at the
  subject's path parameter, as rules naming them in `POST /permissions` (cf.
  [invalid requests](problems/invalid-request.md#codes-of-the-permissions-api));
  downgrading or removing the last owner with `409`; revoking the roles of a
  subject without any with `404`.
* Callers may only grant roles to groups they are members of (`403`
  otherwise), as they could otherwise hand resources to any group; admins
  may grant roles to any group. Any caller allowed by the policies may revoke
  roles of any group.
* Who may call the operations is decided by your policies, as for any other
  operation; the controllers do not check the caller themselves. So the
  policies must be enforced on these operations: enable `enforce: True`,
  require authentication (security requirements without an empty
  alternative such as `{}`, no `disable_auth`) and do not set
  `x-foca-access-control: false`. Otherwise, any caller could grant
  themselves roles, so apps routing such operations to the controllers (or
  to aliases of them) refuse to start, naming the operations, and wrappers
  of the controllers (and routes added after the app was created) refuse such
  requests with `500`.
* Requests and responses are logged unless `log_traffic` is disabled, as for
  the [permissions API](#securing-the-permissions-api).
* Operation identifiers must be unique, so for several types of resources,
  route each to an alias or wrapper of the controller (e.g.,
  `putFileUserRole = ownership_server.putUserRole` in a module of your
  app).

Resources with many users are easier to manage if `getResourceRoles` is paged and
searchable. Declare the query parameters to offer them; the response stays a list:

* `q` only lists the roles of subjects (users, groups and service clients) with
  this text in their identifier, in any case.
* `limit` (default: 100, at most 1000) and `offset`, either or both, ask for a page,
  sorted by subject type, subject and role. The header `Link` has the links to the
  other pages, but only if the app has a
  [public URL](utilities.md#building-public-urls). There's no total. Invalid values
  are rejected with `400`. With neither of them, all roles are returned.

Apps that already declare query parameters with these names on the operation get this
behaviour, so check them when upgrading; it also goes for defaults in the
specification. Wrappers around `getResourceRoles` need to pass the parameters on, and
get `(roles, 200, headers)` for a page. Declare `limit` and `offset` as `integer` or
`string`, and `q` as `string`. Path parameters with these names are ignored.

For example, with the base path `/api`:

```yaml
servers:
  - url: /api
paths:
  /tasks/{id}/permissions:
    parameters:
      - {name: id, in: path, required: true, schema: {type: string}}
    get:
      operationId: foca.security.access_control.ownership_server.getResourceRoles
      parameters:
        - {name: q, in: query, schema: {type: string}}
        - {name: limit, in: query, schema: {type: integer, minimum: 1}}
        - {name: offset, in: query, schema: {type: integer, minimum: 0}}
      responses:
        "200": {description: Roles on the task}
  # users, namespaced by issuer, are named in the body and the query
  /tasks/{id}/permissions/users:
    parameters:
      - {name: id, in: path, required: true, schema: {type: string}}
    put:
      operationId: foca.security.access_control.ownership_server.putUserRole
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [user, role]
              properties:
                user: {type: string, minLength: 1}
                role: {type: string, enum: [owner, maintainer]}
      responses:
        "200": {description: Granted role}
    delete:
      operationId: foca.security.access_control.ownership_server.deleteUserRole
      parameters:
        - {name: user, in: query, required: true, schema: {type: string, minLength: 1}}
      responses:
        "200": {description: Roles revoked}
  /tasks/{id}/permissions/groups/{group}:
    parameters:
      - {name: id, in: path, required: true, schema: {type: string}}
      # groups may contain slashes
      - {name: group, in: path, required: true, schema: {type: string, format: path}}
    put:
      operationId: foca.security.access_control.ownership_server.putGroupRole
      requestBody:
        required: true
        content:
          application/json:
            schema:
              type: object
              required: [role]
              properties:
                role: {type: string, enum: [owner, maintainer]}
      responses:
        "200": {description: Granted role}
    delete:
      operationId: foca.security.access_control.ownership_server.deleteGroupRole
      responses:
        "200": {description: Roles revoked}
```

```yaml
security:
  access_control:
    policies:
      - [p, owner, "/api/tasks/:id/permissions", GET]
      - [p, owner, "/api/tasks/:id/permissions/users", "(PUT)|(DELETE)"]
      # groups may contain slashes
      - [p, owner, "/api/tasks/:id/permissions/groups/*", "(PUT)|(DELETE)"]
```

Apps with further needs (e.g., cloud-registry, which also shows display names
of users) write their own controllers on top of the helpers.

#### Adopting ownership in an existing app

Resources stored before an app adopted ownership have no owners, so the
controllers don't find them. So that an admin can give them an owner via the
API, route `getResourceRoles`, `putUserRole` and `putGroupRole` to wrappers
passing an existence check as `exists`, as shown above; `getResourceRoles`
takes it as well, and `putGroupRole` is wrapped like `putUserRole`:

```python
from foca import get_collection
from foca.security.access_control import ownership_server


def _task_exists(task_id):
    tasks = get_collection(db="myDb", collection="tasks")
    return lambda: tasks.count_documents({"id": task_id}) > 0


def getTaskRoles(**kwargs):
    return ownership_server.getResourceRoles(
        exists=_task_exists(kwargs["id"]), **kwargs
    )


def putTaskUserRole(**kwargs):
    return ownership_server.putUserRole(exists=_task_exists(kwargs["id"]), **kwargs)
```

With these, if the caller is an admin (cf. `is_admin()`) and the resource
exists:

* `GET .../permissions` lists its roles: none yet, or leftovers that don't make
  anyone an owner (e.g., of a maintainer).
* `PUT .../permissions/users` with `{"user": "...", "role": "owner"}` and
  `PUT .../permissions/groups/{group}` with `{"role": "owner"}` assign the
  first owner. As on all resources, other
  roles need an owner first (`400`).

Everyone else still gets `403` from the policies, or `404` if policies let them
through, and so does an admin if the resource doesn't exist, or if the
operation passes no existence check. Resources with owners work as before, and
the check isn't called to find them. The `DELETE` operations don't change: on a
resource without owners, they respond with `404`, so assign an owner first to
revoke leftover roles. A grant may call the check more than once.

### Securing the permissions API

The [permissions API](#exploring-the-api) requires a bearer token
(`bearerAuth`, validated by `foca.security.auth.validate_token`), and
policies are always enforced on it, irrespective of `enforce`. With the
[reference model][resource-role-model], only subjects with role `admin` can
manage rules. With other models, rules allowing access to the permissions API
routes (e.g., `/admin/access-control/permissions`) are required, naming
prefixed subjects (e.g., `user:alice`) or roles. Initial
rules can be added via [`policies`](#configuring-policies), via
`group_mapping` (e.g., mapping an entitlement to `admin`) or directly to the
access control database.

> If you provide custom `api_specs` for the permissions API, make sure that
> they require authentication; otherwise, all requests will be denied.

### Refusing rules in the API

Whoever may write rules via the permissions API can grant themselves any role on
any resource. From FOCA 0.24.0 on, if nobody should be able to, e.g., because
resources hold personal data that only their owners may see, admins included,
refuse such rules in the API with `api_refused_rules`:

```yaml
security:
  access_control:
    model: foca:granted_rights_model.conf
    api_refused_rules:
      # no resource-scoped roles via the API
      policy_types: [g2]
      # no `g` rules making anyone owner or maintainer of all resources
      roles: [owner, maintainer]
      # no rules for the tasks or their sub-paths and custom methods
      paths: ["{base_path}/tasks/*"]
    policies:
      - [p, "*", "{base_path}/tasks", "(GET)|(POST)"]
      - [p, owner, "{base_path}/tasks/:id", "(GET)|(DELETE)"]
      - [p, owner, "{base_path}/tasks/:id/*", GET]
      - [p, admin, "/admin/access-control/*", "(GET)|(POST)|(PUT)|(DELETE)"]
```

The API then responds to `POST /permissions` and `PUT /permissions/{id}` with
`400` for rules

- of a refused policy type (`policy_types`, code `refused-policy-type`, at
  `#/policy_type`),
- of a role rule (policy types `g*`) that grants a refused role (`roles`, code
  `refused-role`, at `#/rule/v1`), to a subject or to another role, or that
  grants a subject or role inheriting a refused role via rules in effect of the
  same policy type, configured or stored (e.g., `team-lead` with `[g, team-lead,
  owner]`), as many levels deep as the enforcer follows, or
- with a path that may apply to a refused path (`paths`, code `refused-path`, at
  the value, e.g., `#/rule/v1`).

By default, nothing is refused. Refused rules can still be set via
[`policies`](#configuring-policies), and the [resource
ownership](#resource-ownership) helpers, and with them the [endpoints for managing
roles](#endpoints-for-managing-roles), still grant and revoke roles. Rules that are
already stored stay in effect; find them via [`GET
/permissions`](#listing-permissions) and delete those you don't want anymore.
Deleting rules via the API is never refused.

Refused paths are full request paths, written as `keyMatch2` patterns: `:name`
matches one segment (e.g., `/tasks/:id` matches `/tasks/1` and `/tasks/1:cancel`,
but not `/tasks/1/logs`), `*` any characters, also `/` (e.g., `/tasks/*` matches
all paths below `/tasks/`, but not `/tasks`; only after `/`, as `keyMatch2`
reads it as a quantifier elsewhere), `.` any character (as `keyMatch2` reads
it), and other characters themselves. A
path may start with the placeholder `{base_path}`, which is replaced by the base
path of each of the app's APIs, as in [`policies`](#configuring-policies). Other
characters of regular expressions (e.g., `(`, `[`, `+`, `?`), commas and
whitespace are rejected.

The paths of a rule are the values of the fields named `obj` of policy
definitions (e.g., `v1` of `p = sub, obj, act`), and the resources of role
definitions with three fields (e.g., `v2` of `g2 = _, _, _`), as in the models
that FOCA ships. A rule is refused if one of its paths may apply to a request
path that a refused path matches. Values of rules are patterns of the model's
matchers, so they are read generously, as any of `keyMatch` to `keyMatch5` and
regular expressions would read them: `*`, `?` and `+` match any characters, `{`
(a placeholder, which may span later `}`) any characters up to the end, `.` any
character, and values with groups, character classes, alternatives, escapes or
anchors any path. As `keyMatch` ignores everything after the first `*`, a
value's first `*` matches any characters up to its end (e.g., `/admin/*x` may
match `/admin/keys`). Resources of roles also cover their sub-paths and custom
methods. So with the paths above, rules for `{base_path}/tasks/:id`,
`{base_path}/*`, `*` or `.*`, and roles on `{base_path}/tasks/1` or
`{base_path}` are refused, but rules for `{base_path}/tasks` (the list) or
`{base_path}/service-info` are not. Some rules that don't apply to a refused
path may be refused, too (e.g., `{base_path}/task*`, which may match
`{base_path}/tasks/1` with `keyMatch`), but none that do.

Models that keep paths in other fields (e.g., object groupings such as `g2 = _,
_` of `default_model.conf`, which map paths to groups that `p` rules then name)
or grant rights in other ways aren't covered by `paths`: refuse their policy
types or roles instead. So are models that match paths with `regexMatch`, which
matches values as prefixes of request paths unless they end in `$`. With
`default_model.conf`, for example, a rule `[g2, /tasks/1, my-group]` and a rule
`[p, user:me, my-group, GET]` would grant access to a refused `/tasks/1`, unless
`g2` is in `policy_types`. The app warns on startup if `paths` is set but the
model has no fields that are paths, or groups paths via a role definition whose
policy type isn't refused (a role function that its matchers call with the
request's `obj` or a value derived from it, e.g., `g2(r.obj, p.obj)` or
`g2(keyGet2(r.obj, p.obj, 'id'), p.sub)`, other than with the request's `obj` as
the resource of a role definition with three fields), and of refused policy
types that the model doesn't define. It still starts, as the check reads the
matchers' text and the model may be meant to work that way. Roles that have
rights on refused paths via `policies` (e.g., `owner` above) belong in `roles`,
as a `g` rule granting them would grant those rights on all resources.

Inherited roles are checked against the rules in effect when a rule is written.
Links added later (e.g., a new configured rule `[g, team-lead, owner]`) aren't
checked against rules stored before, as with rules stored before the setting:
review those when you change `policies`. Links of resource-scoped roles count on
all resources, so a role that inherits a refused role on one resource can't be
granted via the API on any.

### Listing permissions

`GET /permissions` returns permissions page by page, as recommended by the
[GA4GH API pagination guide][res-ga4gh-pagination] (page-based pagination):

```console
GET /admin/access-control/permissions?page_size=2&page=0
```

```json
{
  "results": [
    {"id": "aB3dE9", "policy_type": "p", "rule": {"v0": "*", "v1": "/services", "v2": "POST"}},
    {"id": "Xy7Qr2", "policy_type": "g", "rule": {"v0": "user:ls|bob", "v1": "admin"}}
  ],
  "pagination": {"page": 0, "page_size": 2, "total": 16, "total_pages": 8}
}
```

* `page_size` (default: 100, at most 1000) is the maximum number of
  permissions per page; `page` (default: 0) is the page to return.
* Permissions are returned in the order they were created.
* Requests for pages beyond the last page (except page 0 if there are no
  permissions) or with a `page_size` out of range are rejected with `400`,
  naming the parameter (`page` or `page_size`) as an [invalid
  field](problems/invalid-request.md) with the code `too-small` or
  `too-large`.
* Pages are not guaranteed to be consistent with each other: if permissions
  are created or deleted while paging, permissions may be skipped or returned
  twice.

### Self-service

With `self_service: True`, any authenticated subject may list and get the
permissions that _apply to them_ via `GET /permissions` and
`GET /permissions/{id}`, i.e., rules whose subject (`v0`) is

* the subject's identifier, prefixed with `subject_prefix` (e.g.,
  `user:https://login.example.org/oidc/|alice`), including its role assignments (e.g., `g` and `g2` rules),
* one of the subject's roles from group claims (cf. [identity and group
  claims](#identity-and-group-claims)), or
* `*` (any authenticated subject).

Rules granted to roles that are themselves assigned via rules (e.g., rules for
`owner`) are not included. Other permissions are not found (`404`), so that
their identifiers are not disclosed. Subjects allowed by the policies to
access the permissions API (e.g., admins) still get all permissions, and
creating, updating and deleting permissions still requires being allowed by
the policies.

Self-service only lets subjects _see_ their permissions. To let users manage
access to resources, e.g., resource owners granting roles on their resources
to other users, expose endpoints in your app that use the [resource role
helpers](#resource-scoped-roles), as these do not require access to the
permissions API.

Custom permissions API specifications can opt operations in to self-service
via `x-foca-self-service: true`; their controllers must then restrict access
themselves, e.g., via `foca.security.access_control.is_permitted()`.

### Rule values

Rules are validated whenever they are written, i.e., via the permissions API,
the resource role helpers or the Casbin adapter (against the configured
model):

* The policy type (`policy_type`) must be defined in the model (e.g., `p`,
  `g` or `g2`), and the rule must have exactly as many values as the policy
  type's definition has fields, given as `v0`, `v1`, ... in the permissions
  API. Other keys are rejected.
* Values must be non-empty strings of at most 1024 characters, must not
  contain commas or line breaks, and must not start with `#`.
* Values of `act` fields of policy definitions (e.g., `p = sub, obj, act`)
  must be valid regular expressions.
* With the models that FOCA ships, values must not name users that no
  trusted issuer has (`unknown-user`, e.g., `user:alice` without the
  namespace of an issuer that namespaces its subjects), which would apply to
  nobody, as FOCA checks for configured rules on startup. Stored rules
  naming such users (e.g., from before FOCA namespaced subjects) can still
  be deleted.

The permissions API responds with `400` to invalid rules and identifiers,
naming the invalid field in `errors` (see [invalid
requests](problems/invalid-request.md#codes-of-the-permissions-api)), e.g.:

```json
{
  "type": "https://foca.readthedocs.io/en/latest/problems/invalid-request/",
  "status": 400,
  "code": "invalid-request",
  "errors": [
    {
      "detail": "Rule values must not contain commas or line breaks.",
      "pointer": "#/rule/v0",
      "code": "invalid-character"
    }
  ]
}
```

Like all entries of `errors`, they never quote the rejected value. Requests to
enforced operations whose subject is not a valid value (e.g., an identity
claim containing a comma) are denied with `403`. Stored rules that are not
valid (e.g., added to the database directly) are skipped with a warning when
policies are loaded.

## Scaling

Each app instance (i.e., each worker process, e.g., of gunicorn) loads all
stored rules once, on its first enforced request, and keeps them in one
Casbin enforcer, which the threads of the instance share. Before each use of
the enforcer (e.g., for each enforced request, the permissions API,
self-service and the [resource ownership](#resource-ownership) helpers), the
instance checks whether stored rules changed, with one small read of a
document recording the changes, in collection `<collection_name>_changes`
next to the policy collection (e.g., `policy_rules_changes`). If rules
changed, only the changed ones are read again and applied. So requests cost
about the same with many rules as with few. For example, with 100,000 `g2`
rules (two per resource), an enforced request took about 1.3 ms instead of
about 2.5 s with FOCA 0.17, and the first request of an instance about 2 s
(cf. [#450](https://github.com/elixir-cloud-aai/foca/issues/450)).

Every write of FOCA's Casbin adapter records which rules it may have changed:
FOCA's [resource role helpers](#resource-scoped-roles), the [resource
ownership](#resource-ownership) helpers, the permissions API, [configured
policies](#configuring-policies) on startup, and rules changed via the
enforcer (e.g., `add_policy()`). A rule granted or revoked this way applies
from the next request of every app instance, whether it handles the
request in the same worker or in another one, and in the same replica or in
another one: the change is recorded before the write returns, and each
instance reads the record before it next uses its enforcer. Revocations take
effect as reliably as grants.

The trade-offs:

- **Rules changed in the database directly** (e.g., with `mongosh`) are not
  noticed by running app instances until a change is recorded. After such
  changes, call `mark_changed()` on the app's adapter
  (`current_app.config["casbin_adapter"]`), or restart the app. All rules are
  then loaded again on the next request of each instance.
- **If recording a change fails** (e.g., as MongoDB became unavailable after
  the rule was written), the write raises an error, and other app instances
  do not notice the change until another change is recorded for the same
  rules or all rules are loaded again. Retrying the write (e.g., revoking
  the role again) records the change. Rules removed or replaced by
  identifier (e.g., via the permissions API), which a retry would not find
  anymore, are recorded both before and after the write; only instances
  that check for changes during the write may then miss it. If in doubt,
  call `mark_changed()` (see below).
- **Some changes require all rules to be loaded again**: more than 100
  changes since the instance last checked, replacing more than 100
  configured rules, `save_policy()`, `mark_changed()`, the first change
  recorded after an instance loaded its rules, removing rules by
  filter with empty values (e.g., `remove_filtered_policy()`, as Casbin
  matches them as wildcards in memory only), and models whose
  rules Casbin sorts (with priorities or subject hierarchies) or with
  conditional roles. Loading all rules takes time linear in their number
  (about 2 s for 100,000 rules), during which requests of the instance wait.
- **Requests of an instance share one enforcer**, which is used while
  holding a lock, so that it is not updated while in use. Use
  `locked_enforcer()` (in `foca.security.access_control.enforcement`) to
  use the enforcer in your own code, e.g., to check roles. Do not change
  the enforcer's rules other than via its methods that also store them
  (e.g., `add_policy()`), which record the changes. Updating rules (e.g., via
  `update_policy()`) and removing several rules at once (e.g., via
  `remove_policies()`) are not supported by FOCA's adapter and raise an
  error; remove and add rules one by one instead.

Each stored rule still takes memory in each app instance (e.g., about
55 MB for 100,000 `g2` rules). As resource-scoped roles add rules per
created resource (e.g., one `g2` rule for its owner), apps that let users
create many resources should consider limiting this, e.g., via quotas or
rate limits on the endpoints creating them.

## Exploring the API

If `api_swagger_ui` is set, you can explore the access control API endpoints
via a [Swagger UI][res-swagger] in your browser once your app is up and
running, e.g.:

```bash
firefox http://<host>/admin/access-control/ui/  # or use your browser of choice
```

> The exact route at which endpoints are served depends on the `servers`
> (or `basePath`) of the permissions API specification (cf. `api_specs`).

[casbin-docs]: <https://casbin.apache.org/docs/how-it-works/>
[docs-models-access-control]: configuration/access-control.md
[default-specs]: <https://github.com/elixir-cloud-aai/foca/blob/dev/foca/security/access_control/api/access-control-specs.yaml>
[default-controllers]: <https://github.com/elixir-cloud-aai/foca/blob/dev/foca/security/access_control/access_control_server.py>
[default-model]: <https://github.com/elixir-cloud-aai/foca/blob/dev/foca/security/access_control/api/default_model.conf>
[resource-role-model]: <https://github.com/elixir-cloud-aai/foca/blob/dev/foca/security/access_control/api/resource_role_model.conf>
[img-casbin-flow]: images/casbin_model.jpeg
[res-cloud-registry]: <https://github.com/elixir-cloud-aai/cloud-registry>
[res-casbin-models]: <https://casbin.apache.org/docs/supported-models/>
[res-foca]: <https://pypi.org/project/foca/>
[res-ga4gh-pagination]: <https://github.com/ga4gh/TASC/blob/main/recommendations/API%20pagination%20guide.md>
[res-openapi]: <https://www.openapis.org/>
[res-swagger]: <https://swagger.io/tools/swagger-ui/>
