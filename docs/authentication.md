# Authentication

FOCA validates bearer tokens ([JSON Web Tokens](https://jwt.io/), JWTs) issued
by trusted [OpenID Connect](https://openid.net/connect/) (OIDC) identity
providers.

## Requiring tokens

Which operations require a token is defined by the security requirements of
your API specification, as usual with
[Connexion](https://connexion.readthedocs.io/en/2.14.2/security.html). Add a
bearer security scheme and require it for all operations (or individual
ones):

```yaml title="api/openapi.yaml"
components:
  securitySchemes:
    bearerAuth:
      type: http
      scheme: bearer
      bearerFormat: JWT
security:
  - bearerAuth: []
```

Then let FOCA validate the tokens, by adding its validation function to the
security schemes, and configure the trusted issuers:

```yaml title="config.yaml"
api:
  specs:
    my-api:
      path: api/openapi.yaml
      add_security_fields:
        x-bearerInfoFunc: foca.security.auth.validate_token
security:
  auth:
    issuers:
      - https://login.example.org/oidc/
    audience:
      - my-app
```

Requests to operations requiring a token are rejected with `401
Unauthorized` if they carry no valid token, with a `WWW-Authenticate: Bearer`
challenge (with `error="invalid_token"` if the token is invalid, cf.
[Headers](configuration/exceptions.md#headers)). With `disable_auth: true` in a
specification's config, its security requirements are removed, for example, for
local development.

### Tokens are checked before bodies are read

Connexion reads and parses the body of every request (for example, as JSON or form
data) before it checks the request's token. So that anonymous clients can't
make the app read, parse or validate bodies, FOCA checks bearer tokens
before the body is read, on every operation whose effective security
requirements (the operation's `security`, else the specification's) are met
only by tokens that FOCA validates: each alternative names schemes of type
`http` with scheme `bearer` and `x-bearerInfoFunc:
foca.security.auth.validate_token` only. Requests without such a token, with
a malformed `Authorization` header or with an invalid token get the same `401`
as from Connexion, with their body unread, also before the [body size
check](configuration/server.md#request-body-size). For requests with a valid
token, Connexion gets the token info of this check: each token is validated
once per request.

Other operations are left to Connexion, which reads their bodies first, as
before:

- operations with optional tokens (an empty alternative, see below) or
  without security requirements;
- operations with other schemes in any alternative, for example, API keys, Basic
  authentication, OAuth 2.0 schemes, or bearer schemes validated by another
  function (also wrappers of `validate_token`).

Their bodies are limited by the [body
size](configuration/server.md#request-body-size) only. `OPTIONS` requests
that Flask answers by itself (for example, CORS preflight requests) aren't checked,
as they don't reach the operation, and neither are routes that aren't
operations (for example, the served specification, the Swagger UI, or routes the
app adds), also if an operation's path template matches them. Tokens are
validated with the function that Connexion resolved for the scheme when the
API was added, so replacing `validate_token` while adding it (for example, in tests)
applies to this check, too.

## Optional tokens

Operations can accept requests with and without a token, by adding an empty
security requirement:

```yaml title="api/openapi.yaml"
paths:
  /pets:
    get:
      security:
        - bearerAuth: []
        - {}
```

List the bearer scheme first: Connexion stops at the first requirement that is
met, and the empty one always is, so a token listed after it isn't even
validated. By default, a request with an invalid token (for example, an expired one)
is handled as anonymous on such operations. The client isn't told that its
token failed, and sees a public view that looks like missing data. With
`reject_invalid_tokens`, these requests are answered with `401 Unauthorized`
and the same challenge (`error="invalid_token"`) as on operations requiring a
token:

```yaml title="config.yaml"
security:
  auth:
    reject_invalid_tokens: true
```

With this option:

- Requests without a token, or with an `Authorization` header of another
  scheme, stay anonymous.
- It applies to operations with an empty security requirement and a scheme that
  names `foca.security.auth.validate_token` in `x-bearerInfoFunc`, whichever
  order they have. Operations with other schemes (for example, API keys, or your own
  validation function) don't change, as FOCA can't judge their tokens, nor do
  operations that require a token or are public (`security: []`). This includes
  functions that wrap `validate_token`. For operations with optional
  authentication that the option doesn't apply to, startup logs a warning, once
  per API specification, naming any function in `x-bearerInfoFunc` and any in
  `x-tokenInfoFunc`, even `validate_token`, as it's not used as a bearer scheme
  there. Reject invalid tokens in your own function, or use a scheme of type
  `http` and scheme `bearer` that names `validate_token` in `x-bearerInfoFunc`.
  Functions set otherwise (for example, via Connexion's `BEARERINFO_FUNC`) get no
  warning.
- It only rejects: it never identifies a caller. If the empty requirement comes
  first, a valid token still leaves the request anonymous, so list the bearer
  scheme first.
- If a token can't be validated for reasons other than the token itself (for example,
  the identity provider is not available), the request stays anonymous, so that
  public operations keep working, and an `INFO` message is logged. Clients with
  such a token get the public view, as their token may well be valid.
- The check runs after Connexion validated the request, so an invalid token in
  an invalid request gets `400`, without a challenge.

## How tokens are validated

1. The token's issuer (`iss` claim) must be one of the configured
   [`issuers`](configuration/auth.md). Tokens of other issuers are rejected
   without contacting the issuer, so that clients cannot make the app send
   requests to arbitrary hosts.
2. The token must be an OAuth 2.0 access token as per
   [RFC 9068](https://www.rfc-editor.org/rfc/rfc9068): its `typ` header must be
   one of the configured `token_types` (default: `at+jwt` and
   `application/at+jwt`, compared case-insensitively), unless
   `verify_token_type: false`. Other JWTs of the issuer, such as ID tokens,
   are rejected without contacting the issuer.
3. The issuer's [discovery document](https://openid.net/specs/openid-connect-discovery-1_0.html)
   and public keys (JWK set) are fetched and cached (`cache_ttl`). If a token
   was signed with an unknown key (for example, after key rotation), the keys are
   fetched again, at most every 30 seconds. Failed requests to an identity
   provider (and invalid JWK sets) are not repeated for every request either.
4. The token's signature is verified locally with the issuer's public key,
   using one of the configured `algorithms`. Its expiry (unless
   `allow_expired`) and its audience (unless `verify_audience: false`) are
   validated: the `aud` claim must contain one of the configured `audience`
   values.
5. The token must contain the claims `exp`, `iat` and `iss`, and the claim
   configured as `claim_identity` (default: `sub`).
6. If `clients` are configured, the token must have been obtained by one of
   them: its `client_id` claim ([RFC 9068](https://www.rfc-editor.org/rfc/rfc9068))
   or, if it has none, its `azp` claim (used by some identity providers
   instead) must be one of the configured client IDs.
7. If `validate_userinfo` is set, the token is additionally sent to the
   issuer's user info endpoint, which needs to report the token's subject.
   This detects revoked tokens, at the cost of a request per validation.
8. Claims listed in `userinfo_claims` that the token lacks are added from
   the issuer's user info endpoint, which needs to report the token's
   subject. Claims of the token are never replaced. Unless
   `validate_userinfo` is set, the user info is cached per token for
   `userinfo_cache_ttl` seconds (by default, `cache_ttl`), but not beyond the
   token's expiry (see [caching of user info](#caching-of-user-info)).

Steps 7 and 8 are skipped for [service tokens](#service-tokens), which have
no user info.

FOCA logs a warning on the first validation if no issuers are configured,
audience validation is disabled without restricting `clients`, token type
validation is disabled, or expired tokens are accepted.

### Caching of user info

User info is cached for `cache_ttl` seconds (default: 300), like discovery
documents and public keys, unless you set `userinfo_cache_ttl`. A shorter time
lets a change of a user's groups apply sooner, if FOCA reads them from user
info, without fetching keys more often:

```yaml
security:
  auth:
    cache_ttl: 300
    userinfo_cache_ttl: 60
```

Each process caches separately: each worker of each replica has its own cache.
So removing a user from an admin group can take up to the time set here to
apply, and it applies at different times in different processes. Meanwhile, a
user can be an admin in one response and not in the next. With
`validate_userinfo: true`, user info is fetched for each request instead.

This only applies to claims that FOCA reads from user info, i.e., those listed
in `userinfo_claims` that the token lacks. Claims in the token always win, so
if the token has the groups, a change applies with the next token, whatever
you set here, and also with `validate_userinfo: true`.

A shorter time means more requests to the identity provider: one per token and
interval, and one per request with `0`. Concurrent requests with the same token
that find no cached user info don't wait for each other: each fetches it, so a
burst can cause up to one fetch per thread serving requests. These block the request for up to
`timeout` seconds, and if the identity provider is down, requests that need the
claims fail with `401` as soon as the cached user info has expired.

### Several trusted issuers

Different issuers may issue the same subject to different users. The
subjects used for [access
control](access-control.md#identity-and-group-claims) are therefore
namespaced by issuer, as `<namespace>|<subject>`: by default, the namespace
is the issuer (for example, `https://login.example.org/oidc/|alice`, in rules
`user:https://login.example.org/oidc/|alice`). This applies with a single
trusted issuer, too, so that trusting another issuer later changes no stored
subject (up to FOCA 0.22, they were bare; see [Migrating to
0.23.0](migration-0.23.md#subjects-are-always-namespaced-by-issuer)). Set the
`namespace` of an issuer to choose a shorter one (for example, `ls`, for
`ls|alice`), or set it to `""` to keep the subjects of that issuer bare, so
that an app that stored them bare before can upgrade without moving data
(cf. [`security.auth`](configuration/auth.md)). Keeping subjects bare is an
explicit opt-out for one issuer, for existing deployments; it will be
reconsidered for FOCA 1.0, so new deployments shouldn't use it. Issuers must
have different namespaces, and at most one issuer may keep its subjects bare;
FOCA refuses to start otherwise. An issuer that is the namespace of its
subjects (no `namespace` set) must not contain `|`, commas or line breaks,
and must have at most 256 characters; set a `namespace` otherwise. Bare
subjects that contain `|` next to namespaced ones cannot be told apart from namespaced subjects:
such users are not identified (`401` on enforced operations, and
`get_current_subject()` returns `None`). Namespaces have at most 256
characters; namespaced subjects that don't fit into policy rules (1024
characters, with `user:`) are denied, as long subjects are without
namespaces. Tokens of untrusted issuers are
rejected anyway. Proxies that merge slashes in paths (for example, nginx's
`merge_slashes`) change subjects namespaced by issuer URLs in paths (for example,
of the [endpoints for managing
roles](access-control.md#endpoints-for-managing-roles)): set namespaces
without slashes then.

`get_current_subject()` returns the namespaced subject, and
`get_on_behalf_of_user()` namespaces users named by a service client with
the issuer of the service client. Name users of an issuer in rules, and when
granting them roles (for example, via `add_resource_role()`), in the same form,
for example, with `namespace_subject()` (in `foca.security.auth`). Other claims,
for example, group claim values (cf. [access
control](access-control.md#identity-and-group-claims)) and client IDs
(`clients`), are not namespaced: make sure that the issuers cannot issue the
same values to different users or clients, or check the `iss` claim in your
controllers. The subject returned by `validate_token()` (`user_id`) and the
claims of the token are not namespaced either.

!!! tip "Trusting another issuer"
    As subjects are namespaced with a single trusted issuer, too, trusting
    another one changes no stored subject. An issuer that keeps its subjects
    bare (`namespace: ""`, for example, as the app stored them up to FOCA 0.22)
    may keep doing so next to issuers whose subjects are namespaced. Users of
    that issuer whose subjects contain `|` are then no longer identified;
    check for such subjects first:

    ```yaml
    security:
      auth:
        issuers:
          - issuer: https://login.example.org/oidc/  # stored rules stay valid
            namespace: ""
          - https://login.example.com/oidc/  # subjects namespaced by issuer
    ```

    To namespace the bare subjects instead, rewrite them as described in
    [Migrating to
    0.23.0](migration-0.23.md#subjects-are-always-namespaced-by-issuer)
    (for example, with `foca namespace-subjects`, cf. [command-line
    tool](cli.md#namespace-subjects)). Don't change the namespace of an
    issuer once subjects are stored with it: they then no longer apply (see
    [stored users of no trusted issuer](#stored-users-of-no-trusted-issuer)).

Identity providers also differ in the audiences of their tokens, their
group claims and the claims they release only via user info: issuers may
have an `audience`, a `claim_groups` and `userinfo_claims` of their own,
which replace `audience`, `access_control.claim_groups` and
`userinfo_claims` for their tokens (cf.
[`security.auth`](configuration/auth.md)).

!!! warning "Audience required"
    With trusted `issuers`, an `audience` is required (globally, or for each
    issuer); otherwise, FOCA refuses to start. Register the app with the
    identity provider and set its client ID (or the audience the provider
    adds to tokens for the app) as `audience`. Only if the provider does not include the app in the
    `aud` claim of its tokens, set `verify_audience: false`: then any token
    issued by a trusted issuer is accepted, including tokens issued for
    other apps, unless you restrict the `clients` (below).

!!! tip "Accepting tokens of specific clients"
    Some apps must accept tokens by the client that obtained them rather
    than by audience. For example, task execution services behind the
    [proTES](https://github.com/elixir-cloud-aai/proTES) gateway of ELIXIR
    On-Cloud should accept only tokens obtained by proTES, whose audience is
    proTES's client ID. List the accepted client IDs in `clients`, and
    disable audience validation if the audience is not the app itself:

    ```yaml
    security:
      auth:
        verify_audience: false
        clients:
          - protes-client-id
    ```

    Tokens whose `client_id` claim (RFC 9068) or, if they have
    none, `azp` claim (OpenID Connect; used by some identity providers
    instead) is not listed, and tokens with neither claim, are rejected with
    `401`. With `clients`, FOCA does not warn about disabled audience
    validation. Client IDs are matched for all trusted `issuers`: if you
    trust several, make sure that the listed IDs cannot be claimed by clients
    of another issuer (cf. [several trusted
    issuers](#several-trusted-issuers)).

!!! warning "Access tokens only"
    Identity providers issue other JWTs than access tokens, for example, ID tokens,
    which contain user information for the client and are not meant to be
    sent to resource servers. FOCA tells access tokens apart by their `typ`
    header, `at+jwt` or `application/at+jwt` as per RFC 9068 (both are
    accepted by default). Only if your identity provider does not set the
    `typ` header of its access tokens, set `verify_token_type: false`: then any JWT issued by a trusted issuer is
    accepted, including ID tokens. If it sets another value, list it in
    `token_types` instead; note that a generic type such as `JWT` does not
    tell access tokens apart from ID tokens either, so that the `audience`
    is then the only safeguard.

### Stored users of no trusted issuer

On startup, FOCA warns if stored policy rules that aren't configured name users
without the namespace of a trusted issuer. With the models that FOCA ships, these
rules apply to nobody, so the users have lost their roles. What to do depends on
whose users they are, so look at the stored rules first, for example, with the
[permissions API](access-control.md#listing-permissions), or in the policy collection
of the database if no admin is left. Back up the database before you change anything.

| Users in stored rules | Whose they are | What to do |
| --- | --- | --- |
| Without any namespace, for example, `user:alice` | Users of the issuer that was trusted when they were stored, for example, the single trusted issuer up to FOCA 0.22 | If the issuer is still trusted, [namespace them](#namespacing-stored-users) or [keep them bare](#keeping-stored-users-bare); otherwise, see [users of another issuer](#users-of-another-issuer) |
| With another namespace, for example, `user:https://login.example.com/oidc/|alice` | Users of an issuer that isn't trusted (anymore), or whose `namespace` changed | See [users of another issuer](#users-of-another-issuer) or [changed namespaces](#changed-namespaces) |
| With `|` in the subject, for example, `user:auth0|123` | Either of the two: FOCA can't tell them apart, but you can, if you know the subjects of your issuers | If they have no namespace, as in the first row, but they can be kept bare only while no other issuer is trusted; otherwise, as in the second row |

There is no such warning if the only trusted issuer keeps its subjects bare
(`namespace: ""`): any stored user may then be one of its users, also with `|` in the
subject. So check the stored rules yourself if the app stored users with a namespace
before you set `namespace: ""`: those rules no longer apply.

If the rules name users of several issuers, or users with a former namespace, resolve
those first: a migration takes all users that lack the namespace of a trusted issuer for
bare users of the issuer that you name. After changing rules directly in the database,
restart the app, as running instances [don't notice such
changes](access-control.md#scaling).

#### Namespacing stored users

A migration puts the namespace of an issuer in front of the stored users. Run it only if
all of them are bare users of that issuer: otherwise, a different person with the same
subject gets their roles, or users with another namespace get a second one.

Which command to use depends on where the app stores users:

- **Only in policy rules:** run
  [`foca namespace-subjects`](cli.md#namespace-subjects).
- **Also elsewhere,** for example, as owners in documents, in counters or in
  invitations: `foca namespace-subjects` rewrites only the rules, so the rest of the
  users' data would stay behind. If the app has a migration of its own, run that one
  instead; the warning names it if the app sets it (see below). Otherwise, also rewrite
  the other data yourself, as described in [Migrating to
  0.23.0](migration-0.23.md#subjects-are-always-namespaced-by-issuer).

`foca namespace-subjects` refuses to run while an issuer keeps its subjects bare: give
that issuer a namespace first, and then namespace all its stored users.

If you develop an app that stores users outside of the policy rules, give it a migration
that rewrites all of them, including the rules, and name its command in the
configuration that you ship with the app. FOCA only shows the command and never runs it:

```yaml
security:
  access_control:
    users_migration: python -m my_app.namespace_users
```

#### Keeping stored users bare

With `namespace: ""` for the issuer whose users they are, stored bare users apply again
without a migration. **Choose the namespace before users use the new version:** from then
on, the app stores their data with namespaced subjects, which no longer match once you
set `namespace: ""`, and no command turns them back. The same applies after a migration.
If it is too late, keep the namespace and namespace the stored users instead.

If another trusted issuer namespaces its subjects, users whose bare subjects contain `|`
are refused altogether. If the issuer has such users, namespace its stored users instead.

#### Users of another issuer

Neither a migration to the namespace of a trusted issuer nor `namespace: ""` for it is
right for users of an issuer that isn't trusted. Both give the roles of bare users to
whoever has the same subject at the trusted issuer. Users with a namespace would get a
second one in front of it, so that trusting their issuer again no longer helps. Instead,
either:

- trust the issuer again, with the `namespace` that its users are stored with, or, if they
  are bare, with a namespace to which you then migrate them (if bare users of several
  issuers are mixed, no migration can tell them apart: rewrite or delete their rules one
  by one); or
- delete the rules, for example, with the permissions API. This can't be undone, and
  doesn't check for the last owner, so first give resources that only such users own
  another owner.

#### Changed namespaces

If you changed the `namespace` of a trusted issuer, set it back to the former one, but
only if nobody has used the app since: what was stored with the new namespace no longer
applies then. Otherwise, keep the new namespace, and replace the former one in the stored
rules and in the other data of the app yourself. `foca namespace-subjects` can't do that,
as it would put the new namespace in front of the former one.

## Service tokens

Services call each other with tokens of their own, obtained via the OAuth 2.0
client credentials grant: for example, a workflow engine calls a task execution
service. Such tokens represent the calling client, not a user, and the
identity provider has no user info for them. List the clients that call the
app with such tokens as `service_clients`:

```yaml
security:
  auth:
    service_clients:
      - client_id: conquest-client-id
      - client_id: protes-client-id
        subject: protes-service-subject
        on_behalf_of: true
    on_behalf_of_header: X-On-Behalf-Of
```

A token is a service token of a service client if:

- it was issued by the client's `issuer` (its `iss` claim; see below),
- it was issued to the client (its `client_id` claim or, if it has none, its
  `azp` claim is the client's `client_id`), and
- its subject (the `claim_identity` claim, default: `sub`) is the client's
  `subject` (default: its client ID).

Other tokens issued to a service client, for example, tokens it obtained for users,
are treated as user tokens. For service tokens, FOCA requests no user info (neither for
`userinfo_claims` nor for `validate_userinfo`), and `token_info` has the
client ID of the service client as `service_client` (`None` for other
tokens). With [access control](access-control.md#service-clients), policies
are enforced on them with the subject `client:<client ID>`.

!!! warning "Check the claims of client-credentials tokens"
    Identity providers differ in which subject they put into
    client-credentials tokens: often the client ID, sometimes another
    identifier of the client. Inspect a client-credentials token of each
    service client and set its `subject` accordingly; otherwise, its
    tokens are treated as user tokens: access control then uses the
    client's subject as a user, and with `userinfo_claims` or
    `validate_userinfo`, user info is requested for its tokens, which
    usually fails. Conversely, make sure that no user can have the
    `subject` of a service client in tokens obtained by that client (for example,
    by using an identifier that the identity provider assigns to clients
    only); such tokens would be treated as service tokens.

The claims identifying the client (`client_id` and `azp`) are always taken
from the token itself: they cannot be added from user info via
`userinfo_claims`.

If `clients` are restricted, service clients must be among them; FOCA refuses
to start otherwise.

As client IDs are only unique per issuer, each service client is tied to an
issuer, one of the trusted `issuers`. With a single trusted issuer, it is
implied and `issuer` may be omitted. With several trusted issuers, `issuer`
is required for every service client, so that a client of another issuer
with the same client ID cannot act as the service client (for example, name users
it acts for); FOCA refuses to start otherwise, and also if `issuer` is not
a trusted issuer. Without trusted issuers, all tokens are rejected, so that
service clients do not apply either.

```yaml
security:
  auth:
    issuers:
      - https://login.example.org/oidc/
      - https://login.example.com/oidc/
    service_clients:
      - client_id: conquest-client-id
        issuer: https://login.example.org/oidc/
```

For example, with this configuration, a token issued by
`https://login.example.com/oidc/` with the client ID and subject
`conquest-client-id` is a user token.

Service clients with `on_behalf_of: true` (for example, a gateway forwarding user
requests) may name the user they act for, in the `on_behalf_of_header` or in
a request field that the app reads. Call
`foca.security.access_control.get_on_behalf_of_user()` (optionally with the
value of the field) to get that user, for example, to make them the owner of a
resource the client creates. Requests of other callers naming a user are
rejected with `403 Forbidden`, and names that are empty, blank, have
surrounding whitespace or are not valid values of policy rules (for example, with a
comma or a line break, or longer than 1024 characters with
`access_control.subject_prefix`) with `400 Bad Request`, also where the app
doesn't store them in rules (for example, for listings or plugins). For names in the header, the
response lists the header as the invalid field (cf. [Request-specific
details](configuration/exceptions.md#request-specific-details)). FOCA logs
a warning on the first validation if `on_behalf_of_header` is set, but no
service client may act for users. FOCA does not check whether the named user exists: service clients
allowed to act for users are trusted to name the user whose request they
handle. They can also list the resources of any user they name (cf.
[resource ownership](access-control.md#resource-ownership)), so only allow
fully trusted clients to act for users.

Apps whose endpoints don't support service clients (for example, as they take the
token's subject as the user) can refuse them on startup: call
`foca.security.auth.require_no_service_clients()` after creating the app.
It raises a `RuntimeError` if `service_clients` or `on_behalf_of_header`
is set. FOCA doesn't call it itself. Pass the Flask app (`app.app`) to check
an app other than the most recently created one.

```python
from foca import Foca
from foca.security.auth import require_no_service_clients


def create_app():
    app = Foca(config_file="config.yaml").create_app()
    require_no_service_clients(app.app)
    return app
```

## Using token claims

Connexion passes the result of the validation to controllers that accept
arguments `user` (the subject) or `token_info`:

```python
def get_pets(user: str, token_info: dict) -> list[dict]:
    claims = token_info["claims"]
    ...
```

`token_info` contains the token (`jwt`), the verified `claims` (including
any claims added from user info), the subject (`user_id`), the token's
`scope` and, for [service tokens](#service-tokens), the client ID of the
service client (`service_client`).

Elsewhere, for example, in helpers that controllers call, `current_token_info()` and
`current_claims()` of `foca.security.auth` return copies of the token info and
its claims for the current request; they are empty if no token was validated,
also outside requests:

```python
from foca.security.auth import current_claims


def get_owner() -> str | None:
    return current_claims().get("sub")
```

!!! tip "Claims from user info"
    Some identity providers include claims in their user info only, not in
    access tokens, for example, group memberships (`eduperson_entitlement`). To
    use such claims, for example, for [access control](access-control.md#identity-and-group-claims),
    list them in `userinfo_claims`:

    ```yaml
    security:
      auth:
        userinfo_claims:
          - eduperson_entitlement
    ```

To additionally restrict what authenticated subjects may do, use
[access control](access-control.md).
