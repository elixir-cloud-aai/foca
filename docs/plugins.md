# Gateway plugins

Gateway apps such as proTES (TES) and, later, proWES (WES) accept requests
from clients and forward them to backends. FOCA's plugin engine
(`foca.plugins`) lets operators process these requests with installed
plugins: change tasks (for example, add inputs or executors), reject them (for example, by
policy), choose and order the backends, and adapt each forwarded request.
The same engine and the same plugins serve all gateway apps.

Terms:

- **plugin**: an installable, versioned unit, a Python class registered
  under an entry point of the group `foca.plugins`;
- **pipeline**: the ordered steps that a request goes through;
- **step**: one position of a pipeline, with one or more ordered
  **alternatives** (a plugin with parameters); alternatives 2 to *n* are
  fallbacks.

Operators configure plugins and pipelines in the [`plugins`
section](configuration/plugins.md) only: there is no API to change them at
runtime (change the configuration and restart instead).

For gateway app authors, in short (cf. [using the engine in
apps](#using-the-engine-in-apps)): pass `Foca(..., gateway=GatewayApp(api=...,
validate=..., sanitize=...))`, so that `create_app()` checks the plugins on
startup; get the host of the process with `foca.plugins.runtime.get_host()`
in controllers and Celery tasks; and remove keys of earlier middleware
stacks (`middlewares`, `custom.middlewares`), which are refused with a
migration hint. Apps that are no gateways ignore the `plugins` section (with
a warning), but it must still be valid, as it is validated for all apps.

## Phases

A gateway request passes four phases. A plugin implements the hooks of any
of them; each phase visits the steps whose plugins implement its hook.

| Phase | Hook | Runs | The hook |
|---|---|---|---|
| `request` | `on_request(request, ctx)` | once | changes the inbound request (`InboundRequest`) in place |
| `route` | `on_route(candidates, ctx)` | once | returns a subset of the candidate backends (`Backend`), in order |
| `forward` | `on_forward(outbound, ctx)` | per attempt | changes the outbound request (`OutboundRequest`) in place |
| `response` | `on_response(response, ctx)` | per attempt | changes the response to the client (`BackendResponse`) in place, in reverse step order |

Plugins run after authentication, validation, access control and the app's
own sanitation: the `request` phase sees a validated request of an
authenticated caller, and the app checks the payload again after each
successful hook, so plugins cannot let through what clients may not send.

## Failure semantics

| Outcome | Raised by | Engine |
|---|---|---|
| success | the hook returns in time, with valid output | keeps the hook's copy; next step |
| not applicable | `NotApplicable` | next alternative |
| error | `PluginError` or any other exception | next alternative; logged |
| timeout | the deadline passed | next alternative |
| invalid output | the app's check fails, or `on_route` returns other backends | next alternative |
| rejected | `Rejected(detail, status)` | stops at once; the client gets the status (400, 403, 409, 413 or 422); in the `response` phase, the backend has accepted the request already, so a rejection counts as an error |

Each alternative works on a **copy** of its input, which the engine keeps
only if the alternative succeeds; a failing alternative leaves no trace.
When all alternatives of a step fail, the request fails with `500`, unless
the step has `on_failure: skip`. In the `forward` phase, the attempt fails
instead and the next backend is tried; in the `response` phase, the step is
skipped, as the backend accepted the request already.

Hooks run in a bounded thread pool (`plugins.defaults.workers`) and are
abandoned when their deadline passes (Python cannot stop threads); as they
work on copies, abandoned hooks cannot change the request, but side effects
they cause later are their own. When all workers are busy, further calls
fail at once, as timed out.

### Secrets in messages

Messages of plugin errors may quote URLs whose queries hold secrets, such as
the signature of a presigned URL; connection errors of `requests` do so by
themselves. FOCA removes user info and queries of URLs (as
[`redact_urls()`](utilities.md#removing-secrets-in-urls-from-messages) does)
from

- the messages of errors of hooks that it logs,
- the detail and title of rejections and other gateway errors, which go to the
  client, the logs and the [provenance](#provenance); a message such as
  `Input not allowed: https://bucket.example.org/in?<redacted>` stays readable,
- the exceptions, with tracebacks, that the app's [exception
  handler](configuration/exceptions.md) logs.

It doesn't remove other secrets, so leave tokens and passwords out of messages.
Tracebacks in three cases show messages as they are: those logged when a
plugin's `check_params()` fails with an error other than `InvalidParams`, or its
`close()` fails, and those of errors that stop the app at startup. Don't quote
presigned URLs there, or pass messages through `redact_urls()` and raise your
own error `from None`. The same goes for tracebacks of other errors that your
app logs itself. Those of a rejection (`PipelineRejected`) don't show the
plugin's own error, as its message may quote such a URL.

## Per-request pipelines and backends

!!! warning "Experimental: per-request pipelines and backends"

    The client-facing tags `gateway.pipeline` and `gateway.backends`, and
    the settings `client_pipelines` and `client_backends` that control
    them, are experimental: their shape and semantics may change in a later
    release, with the design of federated backend selection (cf.
    [#528](https://github.com/elixir-cloud-aai/foca/issues/528)). Client
    pipelines are disabled by default.

Authenticated clients choose the pipeline and the backends of a request in
two reserved tags of the request (TES and WES `tags`, a string map:
spec-compliant and supported by existing clients), under the prefix
`plugins.tags.prefix` (default `gateway.`). Pipeline choices are off by
default (cf. [per-request
choices](configuration/plugins.md#per-request-choices)):

- `gateway.pipeline`: the name of a preset (`plugins.presets`), or a
  pipeline as JSON, for example,
  `[{"plugin": "org.example.tes.data.decrypt"}, {"id": "route", "alternatives": [{"plugin": "org.example.tes.routing.distance", "params": {"max_km": 2000}}]}]`;
  steps of clients cannot set `timeout`, `on_failure` or
  `if_missing_phase`;
- `gateway.backends`: a JSON object (at most 8 KiB)
  `{"type": "order" | "allow" | "forbid", "backends": [...]}` with one or
  more backend identifiers or URLs (items with `://` match URLs only,
  others identifiers only):
  - `order`: the listed backends first, in the client's order, then the
    other candidates in the server's order;
  - `allow`: only the listed backends, in the server's order;
  - `forbid`: all candidates but the listed ones, in the server's order.

  The selection applies to the candidates after the `route` phase: clients
  can only narrow or reorder the configured and verified backends; listed
  backends that are not candidates are discarded (and recorded, cf.
  [provenance](#provenance)), never added. An `allow` of identifiers only,
  none of which names a backend of the app (for example, a mistyped identifier,
  or that of a backend at the gateway's own URL), is refused with `400`
  (`invalid-backends`, "None of the chosen backends is known") by
  `run.route()`, before the `route` phase, instead of ending without a
  backend (see [Using the engine in apps](#using-the-engine-in-apps)). An
  `allow` with a URL is never refused, as it may name a backend of a
  registry that is unavailable for now (discovered backends have their URL
  as identifier). An `allow` of known backends that routing removes, or
  that don't accept the request, still ends without a backend (for example,
  `503`). `order` and `forbid` are never refused for unknown items. The
  `400` tells clients which identifiers the gateway has, even of backends
  that routing would keep from them, as the service info usually does.

!!! warning "A client pipeline replaces the default pipeline"

    A preset or client pipeline (even an empty one, `[]`) runs **instead
    of** `plugins.pipeline`, framed by `client_pipelines.prepend` and
    `append`, but requests without the pipeline tag get `plugins.pipeline`
    **without** the frame: see [where policies
    belong](configuration/plugins.md#per-request-choices).

Before any plugin runs, the engine checks the choice and refuses it with
`400` if the tags are no map or invalid, if per-request choices are disabled
(`plugins.client_pipelines.enabled`, `plugins.client_backends.enabled`),
if the caller is not authenticated (has no subject),
if the pipeline exceeds the limits (`max_steps`, `max_alternatives`,
`max_size`), if the caller lacks a required role, or if it uses a plugin
that is not available to the caller (unknown, not installed, disabled, not
`client_selectable`, or restricted by `roles`; all with the same message,
so that clients cannot probe the setup). Presets may use plugins that are
not `client_selectable`, but need the plugins' `roles` too (unknown presets
and presets that need a role get the same message). Messages name fields
(including keys, for example, of params), settings and the positions of steps
(from 0), never the client's values, like the invalid fields of requests
(cf.
[`exceptions.validation_reasons`](configuration/exceptions.md#request-specific-details)),
for example, `Invalid pipeline: 0.alternatives.0.plugin (value_error)` (steps in
the short form are located by their keys, for example, `0.params (dict_type)`,
but invalid plugin identifiers as their one alternative; errors of a whole
step, for example, of its `id` or of both `plugin` and `alternatives`, as `0
(value_error)`), `Plugin not available in
step 1` or `Preset not available`. Errors of the JSON parser itself
(for example, on integers with too many digits) are described as `Invalid
pipeline: JSON cannot be parsed`, unless
[`exceptions.validation_reasons`](configuration/exceptions.md#request-specific-details)
is on. Messages of a plugin's own checks of
its params (`InvalidParams`) are passed on without user info and queries of
URLs (see [Secrets in messages](#secrets-in-messages)): plugins should name
params and settings in them, not values. The tags are those of the
payload: of the TES task, or of the WES run (cf. [WES
requests](#wes-requests)); apps of other APIs pass them explicitly
(`host.start(..., tags=...)`). Presets and client pipelines are
framed by the admin's steps (`client_pipelines.prepend` and `append`),
which clients can neither remove nor reorder; appended steps with
`if_missing_phase` (for example, a default `route` step) are added only if no other
step implements that phase. Requests without the pipeline tag get the
default pipeline (`plugins.pipeline`), without frame.

All other tags under the prefix are written by the gateway only: clients
setting them get `400` (`reserved-tag`), so that dashboards can trust them.
Clients that re-submit a fetched task drop them first, except the two
above.

## Forwarding

The app tries the candidates in order. For each, it reports the outcome of
the attempt:

- **not accepted** (for example, connection refused, `4xx`): the next backend is
  tried;
- **outcome unknown** (for example, read timeout, `5xx`, as proxies answer `502`
  to `504` also when the backend got the request): no other backend is
  tried, so that the request is not executed twice;
- **accepted**: the `response` phase runs.

All attempts of a request together may take `plugins.defaults.forward_timeout`
seconds (`503` when exceeded); no backend accepting gives `503` too.

A `forward` hook may ask for a refused attempt to be retried once at the
same backend without its change (`ctx.retry_on_refusal()`, see [Retry
without a change](#retry-without-a-change)). If the backend does not accept
that attempt, for a reason in `plugins.defaults.refusal_retry_reasons`
(default: `http_400`, `http_413`, `http_422`, definite refusals of the
request's content), the engine runs the `forward` phase again for that
backend before it tries the next one: with the outbound request built anew
from the inbound request, and with `ctx.refusal_retry` set in the hooks of
that phase. The retry is an attempt of its own (the next number, with
`retry_of` naming the refused one). Each backend gets at most one retry
per request, even if the candidates list it twice; a retry is never
retried, it shares `forward_timeout`, and attempts with an unknown
outcome or that succeeded are never retried. If the retry's `forward` step fails, or its outbound
request is invalid, it is recorded like any such attempt, and the next
backend is tried. Authentication and availability reasons (for example,
`http_401`, `http_403`, `http_429`, `http_503`, `connect_error`) are not in
the default, as the same request without the change would fail the same
way; `refusal_retry_reasons: []` turns retries off. The reason codes are
those the app reports (for example, `http_<status>`).

Outbound requests carry a `Via` header: the inbound request's `Via` header,
passed through verbatim, plus the gateway's name (`plugins.gateway_id`, by
default the host and port of `server.public_url`). Inbound requests whose
`Via` header already names this gateway are refused (`508 Loop Detected`),
as are `Via` headers that would exceed 1024 characters with the gateway's
entry (`400`). A gateway with neither `plugins.gateway_id` nor
`server.public_url` can't detect loops, and FOCA logs a warning on startup. Backends at or below the gateway's own public URL are
never candidates. Credentials of backends are added by the app after the
`forward` phase (see [Credentials of backends](#credentials-of-backends)), so
plugins never see them; the client's own credentials are never forwarded by
the engine.

## Backend lists

Gateway apps configure their backends as one ordered list of typed
entries, under a key of their own (for example, proTES: `custom.tes.backends`),
validated by `foca.plugins.backends.BackendListConfig`. Backends of TES
gateways have `type: ga4gh-tes`, those of WES gateways `type: ga4gh-wes`
(the `entry_type` of the API in `foca.plugins.backends.API_TYPES`); service
registries (`type: ga4gh-service-registry`) yield the backends of the app's
API in either:

```yaml
backends:
  - type: ga4gh-tes
    url: https://tes-a.example.org
    url_schemes: [https]           # default; dev/test setups may add http
    auth: client_credentials       # client_credentials | basic | none
    labels: {region: eu-north}
    location: {latitude: 60.17, longitude: 24.94}
    api_path: /ga4gh/tes/v1        # default: the API's; `/` if at `url`
  - type: ga4gh-service-registry
    id: cloud-registry
    url: https://registry.example.org/ga4gh/registry/v1
    url_schemes: [https]           # default; tests may add http
    refresh_interval: 300
    max_stale: 3600                # then no candidates until a good read
    timeout: 10
    versions: ["1.1"]              # API versions, as prefixes
    environments: [prod]           # any if empty
    auth: client_credentials       # for discovered backends: or none
    allow_private_addresses: false           # hosts of discovered backends
    registry_allow_private_addresses: false  # the registry's own host
    registry_ca_bundle: /etc/ssl/registry-ca.pem  # default: public CAs
  - type: ga4gh-tes
    url: https://tes-fallback.example.org
    auth: basic
    basic: {username_env: TES_FALLBACK_USER, password_env: TES_FALLBACK_PASSWORD}
```

Entry `id`s default to the normalized URL and must be unique; URLs must not
have user info. `api_path` is where the backend serves the API, relative to
`url`, for backends that serve it elsewhere than the API's specification
says (by default `/ga4gh/tes/v1` or `/ga4gh/wes/v1`; `/` if at `url`
itself): absolute, of unreserved characters only, without `.` or `..`
segments, and stored without trailing slash. FOCA doesn't use it itself;
apps send their requests there (`entry_for(backend).api_path` for configured
backends; discovered ones serve the API at their URL plus the API's path).
Apps may subclass `ServiceEntry` for settings of their own (for example, another
default `api_path`, or fewer `auth` modes). Apps name the key with
`GatewayApp(backends=lambda conf: conf.custom.tes.backends)`: `create_app()`
then checks the list (lists with registry entries need `server.public_url`,
so that the gateway never discovers itself), and
`foca.plugins.runtime.get_backend_list()` returns it, with the app's API and
public URL. `BackendList(entries, api="tes", public_url=...)` (or
`api="wes"`) turns the entries into the candidates of a request, in order;
it refuses backend entries of another API's type (for example, `ga4gh-wes` in a
list of a TES gateway), so that `create_app()` fails on them:

- `expand()`: configured backends and the backends discovered in each
  registry, in the registry's order. Backends with the same URL are listed
  once, at the first position, with the settings of a configured entry if
  there is one; backends at or below the gateway's public URL (same host,
  port and path, any scheme; default ports count as the same) are left
  out. `Backend.auth` names the credentials (registry entries pass theirs to
  their backends).
- `entry_for(backend)`: the entry behind a candidate, for example, for its
  credentials (`get_credentials()`), when the app adds them after the `forward`
  phase.
- `find(url)`: a backend by URL, re-reading the registries (at most every
  10 s) if no candidate has it, for example, for status polling and cancellation in
  other processes.
- `snapshots()`: the time of the last good registry reads; for the reads
  that candidates come from, for example, for provenance, pass a mapping:
  `expand(snapshots=reads)`.
- `describe()`: identifier, URL, source, group and labels of each
  candidate, without credentials, for example, for the service info.

Registries are the trust anchor: only services that the registry lists as
verified (`GET /verifications`, an extension of the Cloud Registry, whose
items name their service by `serviceId`, or `service_id` before its version
1.0.0rc2) with their current URL and API type are used, if their version and
environment are accepted, their URLs are `https` and their hosts have public
addresses only (unless `allow_private_addresses`); malformed items are
skipped and logged. A verification doesn't cover the version and environment:
the Cloud Registry keeps it when the owner or a maintainer of a service changes
them (unless a new version makes the service pending, which removes it), so
these filters select by what the registry lists now, not by what an admin
checked. Registries are read without access token and without
following redirects, at public addresses only unless
`registry_allow_private_addresses` (for example, a registry in the same cluster), so
a registry that requires login for reads can't be used: it answers `401`,
which is logged, and counts as unreachable.
The registry's TLS certificate is always verified, by default with the
public certificate authorities. For a registry with a certificate of a
private certificate authority (for example, an internal Cloud Registry), set
`registry_ca_bundle` to that authority: a file (PEM) or a directory (with
hashed names, as by `openssl rehash`) in the app's file system. The
registry is then verified with the authorities of the bundle only; to trust
the public ones too, put them into the same file. Use absolute paths: relative
ones are resolved against the working directory whenever the list is validated
(also per request); booleans and empty values are refused, so
verification can't be turned off. A bundle that doesn't exist, or holds no
certificate, fails each read (`tls_error`, logged), so that the registry
counts as unreachable. The bundle applies to the registry only, not to the
backends discovered there.
Each process caches the backends of each registry for `refresh_interval`
seconds and keeps the last good list while a registry is unreachable or
answers invalidly (retrying after 30 s at most), for `max_stale` seconds at
most, so that revoked backends are not used for long; before the first good
read, and after `max_stale`, a registry yields no candidates.
Verifications apply as soon as they are read, also if `GET /services` then
fails. A backend of the last good list stays only if its service is still
verified with the same URL and API type, of an accepted version. Backends that
are not are dropped and logged as a warning. Of services with the same URL, the
list has the first only, so that its verification decides. Such a read is not a
good read: `max_stale` and the times from `snapshots()` still count from the
last good one, and new or re-verified backends are only added by the next one.
If `GET /verifications` itself fails or doesn't answer with a list, the whole
last good list stays.

### Credentials of backends

Gateways authenticate at their backends with credentials of their own,
never with those of their callers, as `auth` of each entry names them
(discovered backends get that of their registry entry; plugins may choose
another by name, `OutboundRequest.auth`). `foca.plugins.backends` resolves
them, the same way for TES and WES gateways:

- `client_credentials`: an access token of the gateway, from its identity
  provider with the OAuth 2.0 client credentials grant (RFC 6749,
  section 4.4);
- `basic`: HTTP Basic credentials from the environment variables that
  `basic.username_env` and `basic.password_env` name (a transitional mode,
  for backends that don't accept tokens yet);
- `none`: no credentials.

The gateway's client is configured next to its backend list
(`ClientCredentialsConfig`, for example, `custom.tes.client_credentials`):

```yaml
client_credentials:
  issuer: https://login.example.org/  # token endpoint from its discovery
  # token_endpoint: https://login.example.org/token  # instead of discovery
  url_schemes: [https]             # of issuer and token endpoint; tests may add http
  scope: tes                       # optional
  audience_parameter: resource     # optional: resource (RFC 8707) or audience
  auth_method: client_secret_basic # or client_secret_post
  refresh_before: 60               # seconds before expiry (at most half)
  timeout: 10
```

Its client ID and secret come from environment variables that the gateway
names (for example, `PROTES_CLIENT_ID` and `PROTES_CLIENT_SECRET`), never from the
config. As for other secrets of FOCA, `<name>_FILE` may name a file with the
value instead (for example, a mounted Secret); so may the variables of `basic`.

With `audience_parameter`, each backend gets a token for its own audience,
which the others don't accept: the `audience` of its entry (for example, the
backend's client ID; only with `auth: client_credentials`), or else its URL
(always for discovered backends). Audiences requested as `resource` must be
absolute URIs without query and fragment. Without `audience_parameter`, all
backends get the same token.

`check_backends()` (below) checks the list against the client on startup;
gateways may also check it in their config model, so that invalid configs
fail when they are loaded:

```python
from typing import Self

from pydantic import BaseModel, model_validator

from foca.plugins.backends import (
    BackendListConfig,
    ClientCredentialsConfig,
    check_client_credentials,
)


class Wes(BaseModel):
    backends: BackendListConfig = BackendListConfig([])
    client_credentials: ClientCredentialsConfig = ClientCredentialsConfig()

    @model_validator(mode="after")
    def _check_credentials(self) -> Self:
        check_client_credentials(self.backends, self.client_credentials)
        return self
```

Each gateway creates one `TokenProvider` per process, with the names of its
variables, and resolves the credentials of each request (so that
long-running jobs, for example, Celery tasks, get fresh tokens):

```python
from foca.plugins.backends import BackendSession, TokenProvider, get_credentials
from foca.utils.http import GuardedClient

token_provider = TokenProvider("PROWES_CLIENT_ID", "PROWES_CLIENT_SECRET")

credentials = get_credentials(
    backend,
    backend_list.entry_for(backend),
    conf.client_credentials,
    token_provider,
    auth=outbound.auth,  # None: the backend's own
)
if backend.source == "configured":
    with BackendSession() as session:
        session.get(url, auth=credentials, allow_redirects=False, timeout=15)
else:  # discovered in a registry: check the address of each connection
    entry = backend_list.entry_for(backend)  # the registry entry
    client = GuardedClient(
        timeout=15, allow_private_addresses=entry.allow_private_addresses
    )
    client.get(url, auth=credentials)
# other clients: apply them to the request's headers, which also removes an
# `Authorization` header there for `auth: none`
credentials.apply(headers)
```

Tokens are cached per process, token endpoint, client, scope and audience,
and fetched anew `refresh_before` seconds before they expire (at most half
their lifetime before; tokens without `expires_in` count as valid for 60
seconds; at most 24 hours). Each token is fetched by one thread at a time,
and each discovery document read by one, without holding a lock. While a
token is fetched, or for 5 seconds after its fetch failed, a cached token
that hasn't expired yet is used; without one, callers wait for the fetch (at
most three times `timeout`), or get the error of the failed one (so that an
unreachable identity provider doesn't hold up each request in turn).
Forked processes (for example, workers) start without fetches in progress. The
client secret is read for each fetch, so cached tokens stay usable while it
is unavailable; refresh margins are those of the calling client.

Requests to the identity provider aren't redirected, so the client secret
goes to the token endpoint only; the discovery document is read without
credentials, its `issuer` must be the configured one, and a discovered token
endpoint must have a scheme of the calling client's `url_schemes`. URLs of
the identity provider must not have user info, queries or fragments. The
requests use the proxies and CA certificates of the environment (for example,
`REQUESTS_CA_BUNDLE`), but no `.netrc`.

The credentials (`Credentials`, a `requests` auth object) replace any
`Authorization` header of the request, also with `auth: none`, so that a
header copied from the caller never reaches a backend, and keep `requests`
from taking credentials from a `.netrc` file; `BackendSession` takes none
after redirects either, drops the credentials on redirects to other hosts,
and keeps no cookies, which backends of a shared parent domain could
otherwise share. Clients other than `requests` call
`credentials.apply(headers)` on the request's headers (not merge
`credentials.headers`, which is empty for `auth: none`). Their representation, and the messages of `CredentialsError` (no
token, variable not set, unknown credentials), leave out tokens and
secrets.

`BackendSession` doesn't check the addresses that it connects to, and
follows redirects by default (except for `head()`). Use it for the identity
provider and for backends of the gateway's configuration (`backend.source ==
"configured"`). Backends discovered in registries are checked for public
addresses only when the registry is read, so send requests to them with a
`GuardedClient` (see [Sending requests to untrusted
URLs](utilities.md#sending-requests-to-untrusted-urls)), with the credentials
as `auth` or applied to its `headers`: it checks the address of each
connection and follows no redirects, so that a backend whose name later
resolves to a private address (for example, the cloud's metadata service) doesn't
get the gateway's token there. Pass `allow_private_addresses` of the
registry entry (`backend_list.entry_for(backend)`), which then also turns
off these checks for its backends. Unlike `BackendSession`, `GuardedClient`
ignores the proxies and CA certificates of the environment (for example,
`HTTPS_PROXY`, `REQUESTS_CA_BUNDLE`): pass a `ca_bundle` for backends behind
a private certificate authority; it sends no requests through proxies.
Registries yield `https` backends only, so the client's default
`allow_http=False` fits; it refuses response bodies larger than
`max_response_size` (by default 16 MiB), so raise that for backends with
larger responses.

On startup, gateways call `check_backends(backends, client, token_provider,
api="tes", public_url=..., key="custom.tes.backends")`. It refuses to start
(`RuntimeError`) if environment variables are missing (the client's, if a
backend has or discovered backends get `auth: client_credentials`, and those
of each `basic` entry), if the list doesn't fit the client or the API, if
registries are listed without `server.public_url`, or if configured
backends are at or below it, or if HTTP Basic credentials are invalid
(for example, a user name with a colon). It warns about backends without token
authentication (`basic` and `none`), registries whose backends get no
tokens or may have private addresses, and `http` URLs, and logs which
backends get the gateway's tokens (URLs only).

## Default routing

FOCA's built-in route step `foca.routing.ordered` (ordered failover) is
the default pipeline, and `client_pipelines.append` adds it to clients'
pipelines without a route step (as a step that may be skipped). It keeps
the order of the backend list and shuffles the backends of each service
registry among themselves (`random.SystemRandom`), so that the registry's
own order does not decide the load; there is no round-robin state. Its
parameters:

- `labels`: labels that candidates must have (for example,
  `{"region": "eu-north"}`). Labels in `plugins.pipeline` don't bind
  client pipelines and presets, which replace it, and
  `client_pipelines.prepend` frames only those, not `plugins.pipeline`
  (which runs for requests without a pipeline tag): pinning that must
  always hold belongs in both (for example, a step that rejects or filters).
  `if_missing_phase` of appended steps looks at the client's or preset's
  own steps only, so a route step in `prepend` keeps the appended
  router;
- `seed`: a seed for reproducible orders, for tests only: refused unless
  the plugin's admin setting `allow_seed` is on.

The candidates are then tried in that order: the next one only if a backend
certainly did not accept the request, none after an unknown outcome (for example,
a `5xx` or read timeout), until the list or `forward_timeout` ends (`503`).
Provenance records the candidates before and after routing, the registry
read times (`run.route(candidates, snapshots=backend_list.snapshots())`)
and each attempt.

Built-in plugins (identifiers starting with `foca.`, which are reserved)
need no entry in `plugins.available`; an entry sets only `enabled`,
`roles`, `client_selectable`, `config` and `store` (no pins). With
`enabled: false`, a default pipeline that still lists the router stops the
app at startup. Other route plugins (for example, distance routing) replace it in
`pipeline` or presets.

## WES requests

WES clients submit runs (`POST /runs`) as `multipart/form-data`, with the
workflow's files as `workflow_attachment` parts. Plugins of WES gateways
get every run in the same shape, defined in `foca.plugins.wes`, so that
`wes` plugins (for example, ones that fetch workflows from TRS or Git) work with
every gateway: the payload of the inbound request is a `dict` of the form
fields, with

| Field | Value |
|---|---|
| `workflow_url`, `workflow_type`, `workflow_type_version`, `workflow_engine`, `workflow_engine_version` | strings (other fields too) |
| `workflow_params`, `tags`, `workflow_engine_parameters` | parsed from JSON: `dict`s |
| `workflow_attachment` | the files: a `list` of `foca.plugins.Attachment`, empty if there are none |

Fields that the client did not send are absent, except
`workflow_attachment`. An `Attachment(filename, content, media_type)` is an
immutable value with the file's relative path, its content as `bytes` and
its media type (default `application/octet-stream`); `size` and `digest`
(`sha256:...`) are derived from the content. Plugins read the files, and add,
replace or remove them in the list, for example, to run a workflow from a TRS:

```python
from foca.plugins import Attachment, Context, InboundRequest, NotApplicable


def on_request(self, request: InboundRequest, ctx: Context) -> None:
    run = request.payload
    if not run["workflow_url"].startswith("trs://"):
        raise NotApplicable("no TRS URI")
    files = self.fetch(run["workflow_url"], run["workflow_type"], ctx)
    run["workflow_attachment"].extend(
        Attachment(path, content, "text/plain") for path, content in files
    )
    run["workflow_url"] = files[0][0]  # the primary descriptor, attached
```

After each `request` and `forward` hook of a WES gateway that got a run,
the engine checks the run, as it re-validates payloads (and again after
the app's `sanitize`): output whose fields have the wrong types (text
fields must be strings, and JSON fields `dict`s of JSON values: `dict`s
with string keys, `list`s, strings, finite numbers, booleans and `None`,
nested at most 64 levels; no tuples, sets or `NaN`; strings valid UTF-8),
whose attachments are no `list` of `Attachment`s (or missing), or that has an
unsafe filename, a filename twice (or as a directory of another file, or
inside another file; compared after NFKC normalization and ignoring case,
as servers may do), an invalid media type, or more files or bytes than
[`plugins.attachments`](configuration/plugins.md#attachments) allows,
counts as invalid (`invalid_output`), and the next alternative is tried.
Safe filenames are relative paths below the run's directory, with `/` as
separator: not empty, not absolute (no leading `/`, no drive such as `C:`),
without backslashes, without empty, `.` or `..` segments or segments
ending in a dot or space (which Windows drops), without control
or format characters (for example, NUL, line breaks and line separators,
bidirectional overrides), valid UTF-8 of at most 1024 bytes, with segments
of at most 255 bytes; their NFKC normalization must be safe too, also in
size (so that, for example, fullwidth dots cannot become `..`). Plugins that add
files from elsewhere keep limits of their own (at most those of the
gateway), and reject runs that exceed them, for example, with `Rejected(..., 413)`,
so that clients learn why.

Apps build the payload from the multipart request, check it before the
plugins run, and turn it back into a multipart request when forwarding it;
the helpers of `foca.plugins.wes` are framework-neutral:

```python
from dataclasses import replace

from foca.plugins import Attachment
from foca.plugins.wes import (
    InvalidRunRequest,
    check_run_request,
    parse_run_request,
    run_request_form,
)

host = get_host()  # the app's plugin host
try:
    run = parse_run_request(
        # limit the request body in the web server first (see below)
        form,  # the text fields, for example, {"workflow_url": "main.cwl", "tags": "{}"}
        [  # the uploaded files; filenames are checked below
            Attachment(f.filename or "", f.read(), f.mimetype or "text/plain")
            for f in files
        ],
    )
    check_run_request(run, host.conf.attachments)
except InvalidRunRequest as exc:
    ...  # answer with exc.status (400, or 413 for too many or large files)
# inbound: the InboundRequest built from the HTTP request
pipeline_run = host.start(replace(inbound, payload=run), principal)
...
fields, files = run_request_form(attempt.outbound.payload)  # to forward
```

- `parse_run_request(fields, attachments)` parses the JSON fields and adds
  the files as a new list; `check_run_request(run, limits)` checks the run
  as the engine does after each plugin; errors are `InvalidRunRequest`s
  (`status` 400) or `AttachmentsTooLarge` (413), whose messages name
  fields and positions, never values.
- `run_request_form(run)` returns the text fields (JSON fields as compact
  JSON) and the files, and checks the fields and attachments again,
  except the limits.
- The engine reads the client's pipeline and backends from the run's
  `tags` (`host.start()` needs no `tags=`), and refuses `request` hook
  output that changes reserved tags, as for TES tasks.
- Keep the size of request bodies limited in the web server as well
  ([`server.max_content_length`](configuration/server.md#request-body-size),
  by default 10 MiB), so that larger uploads are refused before they are
  parsed; raise it for runs with larger attachments.
- Provenance records describe attachments by filename, media type, size and
  digest, never their content.

## Writing plugins

```python
from pydantic import BaseModel
from foca.plugins import Context, InboundRequest, NotApplicable, Plugin, Rejected


class Config(BaseModel):  # admin settings (`plugins.available.<id>.config`)
    registries: list[str]


class Params(BaseModel):  # parameters in a pipeline step
    strict: bool = True


class AllowedImages(Plugin[Config, Params]):
    """Allow executor images of listed registries only."""

    Config = Config
    Params = Params
    apis = frozenset({"tes"})  # or {"*"}
    maturity = "stable"  # experimental | stable | deprecated

    def on_request(self, request: InboundRequest, ctx: Context) -> None:
        executors = request.payload.get("executors", [])
        if not executors:
            raise NotApplicable("no executors")
        for executor in executors:
            registry = executor["image"].partition("/")[0]
            if registry not in self.config.registries:
                raise Rejected(f"Image not allowed: {executor['image']}", 403)
```

Register the class in the plugin's `pyproject.toml`:

```toml
[project.entry-points."foca.plugins"]
"org.example.tes.policy.images" = "example_plugins.images:AllowedImages"
```

Rules:

- Plugins get plain data (`foca.plugins.model`) and an explicit context
  (`Context`): the caller (`ctx.principal`, with claims and token), the
  validated parameters (`ctx.params`), the payload before any plugin
  (`ctx.original`), the deadline (`ctx.deadline`, `ctx.remaining()`), a
  per-request state (`ctx.state`), a key-value store across requests
  (`ctx.store`, cf. [plugin store](#plugin-store)), a logger (`ctx.log`),
  annotations for records (`ctx.record()`, no personal data) and, in the
  `forward` phase of a later stage, the stage (`ctx.stage`, cf. [later
  stages](#later-stages)). Don't
  import the web framework
  (Flask, Werkzeug, Connexion, Starlette): plugins then run unchanged on
  FOCA 1.0.
- Send HTTP requests with `ctx.http` (a `foca.utils.http.GuardedClient`
  bound to the call's deadline): it connects to public addresses only,
  uses `https`, follows no redirects and limits response sizes (cf.
  `plugins.defaults.http`). Its errors are `foca.utils.http.HttpError`s
  (with a `reason`); raise or let them propagate: the alternative then
  fails.
- `check_params(params)` may refuse parameters that the admin settings
  don't allow (raise `foca.plugins.InvalidParams`; other errors are plugin
  errors, which stop the app or fail the request); it runs when pipelines
  are resolved. Its message is shown to whoever set the parameters, as are
  those of validators of `Config` and `Params` (FOCA hides a whole value that
  it finds in them, not parts of it), so name what is wrong, not the value.
- One instance serves all requests of a process, from several threads:
  keep per-request data in `ctx.state`, and data across requests in
  `ctx.store`, not on `self`.
- `setup()` may run more than once per process, so it must be idempotent.
- Identifiers of plugins outside FOCA's own repositories start with a
  prefix of their own (for example, `org.example.`).
- Hooks are plain functions (`def`); FOCA 1.0 will also accept `async def`
  with the same arguments.

### Retry without a change

A `forward` hook whose change a backend may refuse (for example, an extra step
that makes a task too large) can ask the engine to send the request once
more to the same backend without it, instead of moving on to the next
candidate. It calls `ctx.retry_on_refusal()` and leaves its change out when
`ctx.refusal_retry` is set:

```python
from foca.plugins import Context, OutboundRequest, Plugin


class AddHashStep(Plugin[Config, Params]):
    """Add a step that hashes the task's outputs."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        # the backend refused the task with the step: in this retry, or, for
        # later stages, in the retry that the backend accepted
        if ctx.refusal_retry or ctx.state.get("without_hash_step"):
            ctx.state["without_hash_step"] = True
            ctx.record("hash_step", False)
            return
        ctx.retry_on_refusal()
        outbound.payload["executors"].append(self.hash_executor())
        ctx.record("hash_step", True)
```

- `ctx.retry_on_refusal()` may be called in `forward` hooks only; it
  raises `RuntimeError` in other phases. It counts only if the call
  succeeds (a failing call leaves no trace), and it applies to this
  attempt only. Any plugin of the attempt may call it; several calls give
  one retry, in whose `forward` phase `ctx.refusal_retry` is set for all
  hooks.
- A refused attempt is retried only for the reasons in
  `plugins.defaults.refusal_retry_reasons` (by default `http_400`,
  `http_413` and `http_422`); a retry is never retried, and it shares
  `forward_timeout` (see [Forwarding](#forwarding)).
- In the retry, `ctx.state` is the plugin's state from before the refused
  attempt's `forward` phase, and the outbound request is built anew from
  the inbound request, so the changes of all `forward` steps run again,
  and the app checks the result as for any attempt.
- Records show both attempts: the retry has the next `number` and
  `retry_of`, the number of the refused attempt (in `run.attempt_records`,
  the provenance's `attempts` and the `gateway.route` tag). Annotations
  (`ctx.record()`) may say which form a hook sent.
- The `forward` hooks of all plugins of the pipeline may therefore run
  twice per backend and request, not only the hook that asked for the
  retry. Only `ctx.state` is reset for the retry: what a hook did in the
  refused attempt beyond it stays, such as changes of `ctx.store`, calls
  of `ctx.http` and annotations (`ctx.record()`). Hooks with such side
  effects check `ctx.refusal_retry` to skip them in the retry, or make
  them idempotent.
- The snapshot for later stages holds the plugins' states after the
  attempt that the backend accepted, and in later stages
  `ctx.refusal_retry` is false: a hook that leaves its change out in the
  retry keeps a flag in `ctx.state`, as in the example, so that it leaves
  the change out of later stages too (see [Later stages](#later-stages)).

### Later stages

Some apps send a resource to its backend in several stages: proTES, for
example, sends a task again, changed, when a plugin asks for it after the
task's first stage finished. Such apps run the `forward` phase for each
later stage (see [Later stages in apps](#later-stages-in-apps)), so that
the changes of `forward` hooks (for example, resolving logical input URLs)
reach every stage. Hooks then get the stage in `ctx.stage` (a `StageInfo`
with `name` and `number`, from 1); for the first stage, and in the other
phases, `ctx.stage` is `None`. From FOCA 0.25.0 on: plugins that read
`ctx.stage` require `foca>=0.25` (on older versions, `ctx` has no `stage`,
and their `forward` hooks fail). A hook whose change applies to the first
stage only leaves later stages alone:

```python
from foca.plugins import Context, OutboundRequest, Plugin


class HashFirstStage(Plugin[Config, Params]):
    """Add a step that hashes the task's outputs, to its first stage only."""

    def on_forward(self, outbound: OutboundRequest, ctx: Context) -> None:
        if ctx.stage is not None:  # for example, a rerun without the step
            return
        outbound.payload["executors"].append(self.hash_executor())
```

What hooks get in a later stage:

- `ctx.principal` has the caller's `subject`, `subject_type`,
  `acting_for`, `issuer` and `groups`, but **no token and no claims**: the
  stage runs long after the request, in another process. Hooks that need
  the caller's token (for example, for token exchange or pass-through) can't
  work for later stages: they check `ctx.stage` and leave the stage alone,
  or raise `Rejected` if the stage must not run without them. Without such a
  check, a hook that reads the token gets `None`, and if it then fails, so
  does its step.
- `ctx.state` is the plugin's state after the `forward` phase of the
  attempt that the backend accepted for the first stage (a copy per call):
  changes in a later stage are not kept, neither for the next stage nor for
  the `response` phase, which doesn't run for later stages. The app stores
  the states with the resource, so they must be JSON data (objects with
  string keys, arrays, strings, numbers, booleans and `null`; no tuples,
  sets or other objects), at most 64 KiB for all plugins together, and must
  hold no tokens, other secrets, claims or other personal data (for
  example, no copy of `ctx.principal.claims`): FOCA refuses to take a
  snapshot whose states hold the caller's token, but it can't recognize
  other secrets or personal data.
- `ctx.task_id` and `ctx.request_id` are those of the request that created
  the resource; `ctx.original` is the stage's payload, as the app passed
  it; `ctx.refusal_retry` is false, and `ctx.retry_on_refusal()` has no
  effect, as the app sends the stage itself.
- The pipeline is the one resolved for the request, with the same
  parameters, so they must survive JSON: FOCA refuses to take a snapshot
  with parameters that change in JSON, such as secrets (`SecretStr`, which
  JSON masks) or excluded fields; keep secrets in the plugin's admin
  settings (`Config`). Alternatives whose plugin is no longer loaded, whose
  parameters are no longer valid, or, in the steps of a preset or the
  client's own steps, that the plugin's `roles` (or, for the client's own
  steps, `client_selectable`) no longer allow, are dropped from the stage:
  unlike at request time, where such parameters raise and such a preset or
  client pipeline is refused as a whole, only that alternative is left out,
  and a step that may be skipped and has no alternative left is dropped
  (with a warning in the logs); a step that may not be skipped fails the
  stage. A preset or a client's pipeline fails as a whole if
  `client_pipelines` no longer allows it. These checks use the current
  configuration, but the caller's roles at the time of the request (in the
  snapshot). Changes of the admin's pipeline don't apply to later stages of
  resources created before.
- `ctx.refusal_retry` is false in later stages, even if the backend
  accepted the first stage only in a retry without a hook's change. A hook
  that leaves its change out after a refusal keeps a flag in `ctx.state`
  in the retry (see [Retry without a change](#retry-without-a-change)), so
  that the snapshot carries it to later stages; otherwise it adds the
  refused change to every later stage again.

Test a hook's behavior in later stages with
`PluginHarness.run_forward_stage(StageInfo(name="normal", number=1))`, and
what it records there (`ctx.record()`) with
`PluginHarness.run_forward_stage_result(...)` (see [testing
plugins](#testing-plugins)).

### Plugin store

`ctx.store` keeps small JSON data across requests, for example, a cache of
lookups, or counters for a per-user budget of a third-party API:

```python
from foca.plugins import Context, NotApplicable, StoreError


def locate(self, host: str, ctx: Context) -> dict[str, float]:
    try:
        cached = ctx.store.get(f"geo:{host}")
    except StoreError:  # go on without the cache
        cached = None
    if cached is not None:
        return cached
    if ctx.principal.subject is None:  # anonymous: no per-user budget
        raise NotApplicable("lookups need an authenticated caller")
    user = ctx.store.key_for(
        "lookups", ctx.principal.subject_type, ctx.principal.subject
    )
    budget = self.config.daily_lookups
    # a StoreError here (for example, a full store) fails the call: no lookup
    if ctx.store.increment(user, ttl=86400, limit=budget) is None:
        raise NotApplicable("daily lookup budget used up")
    location = self.lookup(host, ctx)  # for example, with ctx.http
    try:
        ctx.store.set(f"geo:{host}", location, ttl=3600)
    except StoreError:  # for example, StoreFullError: go on without caching
        pass
    return location
```

- `get(key, default=None)`, `set(key, value, *, ttl=None)`, `delete(key)`
  (whether the key had a value) and `increment(key, by=1, *, ttl=None,
  limit=None)`: increments atomically, across processes, and returns the
  new value, or `None` without incrementing if it would exceed `limit` (or
  go below -(2^53 - 1)). A counter gets its TTL when it is created (absent
  or expired); later increments keep it, so `ttl=86400` counts per fixed
  day-long window. `get()` of a counter returns its value.
- Keys are strings of 1 to 256 characters; values are JSON data (I-JSON:
  mappings with string keys, lists, strings, finite numbers, integers up to
  2^53 - 1, booleans, `null`), at most `max_entry_size` bytes (default:
  4 KiB) as compact JSON. `get()` returns a copy; its `default` is only
  for absent or expired keys, so a stored `null` reads as `None` even with
  another `default` (store a sentinel such as `{}` to tell "known empty"
  from "unknown" with the default `None`). Values of `set()` are no
  counters (`increment()` on them raises `StoreError`); `set()` replaces
  counters.
- Every entry expires: after its `ttl` (seconds, at least 0.001), at most
  after the operator's `max_ttl` (default: 30 days), which is also the
  default. If the operator lowers `max_ttl`, existing entries expire at
  most `max_ttl` after the next start. FOCA caps a longer `ttl` without
  an error. From FOCA 0.24.0 on, plugins read the cap that applies to
  them as `ctx.store.max_ttl` (seconds, in every mode; plugins that use
  it require `foca>=0.24`), for example, to refuse a budget window of
  their own that is longer, as its counter would expire early and the
  budget would reset.
- The entries of a namespace take at most the operator's
  `max_namespace_size` (default: 16 MiB; each entry counts its key and
  value in UTF-8, counters 8 bytes, plus 64 bytes). `set()`, and
  `increment()` of a new counter, raise `foca.plugins.StoreFullError` (a
  `StoreError`) if the entry doesn't fit; replacing an entry by one that
  isn't larger, incrementing existing counters and deleting are never
  refused for size. Plugins that cache catch it and go on without
  caching; give cached entries a `ttl` that fits their use, so that they
  make room again. All plugins of a distribution share the namespace and
  its limit: entries keyed by client input (for example, a cache of hosts of
  inputs) can fill it, and new counters (such as budgets of new users) then
  fail too. Bound such caches yourself (for example, cache only what the plugin
  looked up within a budget), and decide what a budget does when the
  store fails (for example, fail closed: no lookup).
- Entries are in a namespace per distribution: plugins of one
  distribution share them, plugins of others can't read them; FOCA's
  built-in plugins use `foca`.
- With a database, all processes and replicas share the entries
  (`ctx.store.mode` is `shared`); without one, or if the operator turned the
  store off for the plugin (`plugins.available.<id>.store.enabled: false`),
  each process has its own (`local` or `off`): counters then hold per
  process, so budgets are only approximate, and each process keeps up to
  `max_namespace_size` per namespace. A plugin whose store is off
  doesn't see the entries of the other plugins of its distribution (the
  app logs a warning).
- The store works with mongomock too (for example, in apps' tests), which
  removes entries by the TTL index in real time.
- Calls are bounded by the deadline of the hook; database errors and
  timeouts raise `foca.plugins.StoreError` (invalid arguments
  `ValueError`; full namespaces its subclass `StoreFullError`), which fails
  the call like any other error: catch it where the plugin can go on
  without the store (for example, a cache).
- Keys and values are data the operator stores: keep personal data out,
  or pseudonymize it, for example, user identifiers with
  `ctx.store.key_for(*parts)` (a hash of the namespace and the parts:
  `hk:` and an HMAC-SHA256 if the operator set
  [`plugins.defaults.store.key_secret`](configuration/plugins.md#plugin-store),
  so that nobody without the secret can recompute it from a guessed
  identifier; otherwise `h:` and a plain SHA-256, which anyone can
  recompute from a guessed identifier. Either way, the entries remain
  personal data, kept at most `max_ttl`). Keys change when the operator
  changes, adds or removes the secret: earlier entries are then no longer
  found (they expire), so don't rely on them surviving. Don't store request
  payloads or secrets.
- Declare what the plugin stores in `data_stored`, for example,
  `data_stored = ("geolocations of backend hosts", "daily lookup counts
  per user (hashed)")`, as in `data_transfers` for third parties: the
  [plugin listing](#plugin-listing) shows it to clients, with the
  plugin's store mode (`storage`).
- Hooks that are abandoned at their deadline cannot use the store any
  more, but a write in progress may still complete.
- `ctx.store` and `data_stored` are new in FOCA 0.19: plugins that use
  them require `foca>=0.19` (cf. [Releasing plugins](#releasing-plugins)).

### Testing plugins

`foca.plugins.testing` runs plugins through the real engine, without app,
database or network:

```python
from foca.plugins.testing import (
    FakeHttp,
    PluginHarness,
    check_plugin_contract,
    make_inbound,
)


def test_images():
    harness = PluginHarness(
        AllowedImages, config={"registries": ["quay.io"]}, params={}
    )
    task = {"executors": [{"image": "quay.io/x"}]}
    assert harness.run_request(make_inbound(task)).payload == task
    assert harness.executions[0].outcome == "ok"


def test_contract():
    check_plugin_contract(AllowedImages, config={"registries": ["quay.io"]})
```

- `PluginHarness(PluginClass, config=..., params=..., api="tes")` builds a
  pipeline with one step of the plugin; `run_request()`, `run_route()`,
  `run_forward()` and `run_response()` run the earlier phases first and
  return the output of theirs; `run_refused(reason="http_413")` returns
  the outbound requests of a refused attempt and of its retry, if the
  plugin asked for one (see [Retry without a change](#retry-without-a-change)),
  and `run_forward(refusal_retry=True)` runs the `forward` phase as in a
  retry; `run_forward_stage(StageInfo(name=..., number=1), payload=...)`
  runs the first stage, takes its snapshot (as JSON, as an app stores it)
  and returns the outbound request of the `forward` phase for the later
  stage (see [Later stages](#later-stages)), and
  `run_forward_stage_result(...)` returns it with the stage's run
  (`result.run.executions`, `result.run.provenance()`; the harness's `run`
  stays the first stage's); `executions` holds the hook calls
  (outcome, error type, annotations, changes) and `run` the whole run
  (for example, `run.provenance()`). Other arguments of `PluginHost` pass through
  (for example, the app's `validate`).
- `ctx.store` keeps its entries in memory, shared by the runs of the
  harness; `harness.store` gives tests the same entries (for example, to add a
  cached value, or check a counter). Pass `store_backend=` (cf.
  `foca.plugins.store`) to use another backend.
- Builders give valid inputs: `make_principal()` (with `subject_type`
  and `acting_for` for service clients), `make_inbound()` (a TES task, or
  with `api="wes"` a WES run), `make_run_request()` (the payload of a WES
  run, by default with the attached workflow `main.cwl`; pass
  `attachments=[...]` for others, or `[]` for none), `make_backend()`,
  `make_outbound()` and `make_response()`. Harnesses and contract checks
  with `api="wes"` use WES runs as their default inputs.
- `ctx.http` is a `FakeHttp`: add responses (`http.add("GET", url,
  json=...)`, or `error=` one of `foca.utils.http`'s errors), pass it as
  `http=`, and check `http.calls`; requests without a response fail, and
  the deadline applies as with the real client. The harness passes it to
  `PluginHost(http_client=...)`, a factory of the `ctx.http` clients: a
  deliberate injection point for tests (for example, apps' tests with fake
  clients), which code sets and configuration cannot.
- `check_plugin_contract(PluginClass, ...)` raises a `ContractViolation`
  that lists every problem: invalid class or metadata (cf. `apis`,
  `maturity`, `capabilities`), no title, `Config` or `Params` without a
  JSON Schema, imports of web frameworks in the plugin's module (a lint,
  not a guarantee: `import` statements and `__import__()` or
  `import_module()` with literal names, in that module only; a module
  without source is a problem too), and hook calls that fail (`error`,
  `invalid_output`, `timeout`) on the sample inputs (`inbound=`,
  `candidates=`, `response=`, `http=`), once and from 20 threads with
  one instance; `forward` hooks run several times in each: for an
  attempt (also before the `response` phase), as in a retry of a refused
  attempt (`ctx.refusal_retry` set), and for an accepted first stage and
  a later stage (`ctx.stage` set), from a snapshot of a caller with a
  token: states that can't be in a snapshot
  (no JSON data, the caller's token, more than 64 KiB) and failed calls
  of the stage are problems too. These extra runs use the canned
  responses of `http=` and the entries of `ctx.store` as the others do, so
  give enough responses for every run. Phases after `request`
  run without the plugin's `request` hook, so a rejected sample hides
  nothing. Rejecting and `NotApplicable` are fine, except rejections in
  the `response` phase, which count as errors. Calls of `ctx.record()` beyond its limits raise
  `ValueError`, which fails the call, so the check reports them (records
  larger than `MAX_RECORD_SIZE` are cut when stored, not rejected). The
  engine itself makes sure that hooks can't change `ctx.original`, that
  failed calls change nothing and that routes return candidates only
  (other backends give `invalid_output`).
- `foca.plugins.pytest_plugin` has fixtures (enable them with
  `pytest_plugins = ["foca.plugins.pytest_plugin"]` in `conftest.py`):
  `plugin_contract` is `check_plugin_contract`, for the tests of plugin
  packages; with `fake_plugin_entry_points`, apps test the real allowlist
  path: it registers plugin classes as installed entry points of
  `foca.plugins` for one test, so `plugins.available` loads them as in
  production (`register_fake_plugins(monkeypatch, ...)` does the same
  with another monkeypatch).

### Releasing plugins

- Publish the distribution (for example, on PyPI) with its entry points; admins
  pin it in `plugins.available.<id>` (`distribution`, `version`), and
  provenance records the version, the `RECORD` digest and the image
  digest. The `RECORD` file depends on the installer (for example, pip or uv) and
  the install location, so the same version can have different digests.
- Raise `api_version` only for a new major version of the plugin API;
  set `maturity = "deprecated"` (and say what replaces the plugin in its
  description) one release before removing a plugin.
- Run the contract check in the plugin's CI, against the oldest and the
  newest FOCA version it supports.
- Declare the oldest FOCA version whose plugin API the plugin uses in
  its dependencies, for example, `foca>=0.19` for plugins that use `ctx.store` or
  declare `data_stored`: older versions load such plugins, but their hooks
  fail (`ctx` has no `store`) and listings don't show `data_stored`.

## Using the engine in apps

Gateway apps declare themselves when creating the FOCA app, with their API
and their payload checks:

```python
from foca import Foca
from foca.plugins.runtime import GatewayApp

foca = Foca(
    config_file="config.yaml",
    custom_config_model="my_gateway.config.CustomConfig",
    gateway=GatewayApp(
        api="tes",
        name="my-gateway",  # name and version of the app, for provenance
        version="1.2.0",
        validate=check_task,  # raises if a task is invalid
        sanitize=sanitize_task,  # returns the sanitized task
        validate_outbound=check_relay,  # optional, per attempt
    ),
)
app = foca.create_app()  # loads the plugins once, to fail fast
```

- `validate` runs after each successful `request` hook: if it raises, the
  hook's output counts as invalid, and the next alternative is tried.
- `sanitize` runs before `validate`: its exceptions (for example, `413` for too
  much inline content) stop the request and reach the app unchanged.
- `validate_outbound` checks each attempt's outbound request after the
  `forward` phase (for example, that the app can serialize it): if it raises, the
  attempt counts as not accepted (`invalid_outbound`).
- These callbacks (and the `build` function of `run.attempts()`) are
  trusted app code: they run in the request's thread, outside the plugin
  deadlines, so they must be fast and must not do I/O.
- A process serves one gateway app: every `Foca(gateway=...)` in the
  process, for example, also in a Celery worker module whose tasks use the host,
  must pass the same `GatewayApp`, also before the host is created. Define
  it once and import it: settings with other callables (for example, a new
  `lambda`) count as other settings and fail. `Foca(...)` without
  `gateway=` leaves the settings alone.
- Hosts and backend lists are built from the configuration of the first
  `Foca(gateway=...)` of the process, not of the FOCA app created last, and
  `create_app()` serves only that app: create the gateway app's `Foca(...)`
  before importing modules that create others. `create_app()` of another
  `Foca(gateway=...)` fails, for example, when retried after a failed startup, or
  in tests: there, `foca.plugins.runtime.reset()` closes the host and
  forgets the settings. The host is closed at exit.
- Configurations with keys of earlier middleware stacks (`middlewares`,
  `custom.middlewares`) are refused with a migration hint, before the app's
  custom model is validated.

The [gateway
example](https://github.com/elixir-cloud-aai/foca/tree/dev/examples/gateway)
shows all of this in a small app with a worker, a plugin and a Helm chart.

Controllers and Celery tasks get the host of their process with
`foca.plugins.runtime.get_host()`; each process creates its own host (and
thread pool) on first use, after Gunicorn or Celery forked it. In the
controller, after the app's own checks:

```python
from foca.plugins import BackendResponse, NotAccepted
from foca.plugins.adapter import current_principal, inbound_from_request, request_id
from foca.plugins.runtime import get_host

run = get_host().start(
    inbound_from_request(body), current_principal(), request_id=request_id()
)
run.request()
candidates = run.route(backends)
for attempt in run.attempts(candidates):
    try:
        remote_id = send(attempt.outbound, timeout=attempt.remaining())
    except NotAccepted as outcome:  # also OutcomeUnknown, its subclass
        attempt.report(outcome)
        continue
    attempt.succeeded(BackendResponse(status=200), remote_id=remote_id)
    break
if run.final_reason == "outcome_unknown":
    ...  # a backend may have the task: mark it as such, don't retry
```

The same backend may come twice in a row when a `forward` hook asked for a
retry of a refused attempt (see [Forwarding](#forwarding)): the second
attempt has `attempt.retry_of` set to the number of the first. Report each
attempt as usual; apps that count or log per backend should expect it.

`run.route()` refuses a client's `allow` of unknown identifiers with
`InvalidSelection` (`400`, cf. [per-request pipelines and
backends](#per-request-pipelines-and-backends)), with the run (`error.run`)
for the record of failed runs. Apps that pass only some of their backends
to `run.route()` (for example, the ones that can run the request) pass the others
as `known` (`run.route(candidates, known=others)`), so that an `allow` of
one of them isn't refused as unknown, but ends without a backend, which
the app can explain.

The app's client raises `NotAccepted(reason)` when a backend certainly did
not accept the request (for example, `connect_error`, `tls_error`, `not_public`,
`no_credentials`, `http_403`), and `OutcomeUnknown(reason)` when it may have
(for example, `read_timeout`, `connection_lost`, `http_502`); the loop then stops
after `OutcomeUnknown` without raising, with `run.final_reason` set to
`outcome_unknown`.

`foca.plugins.adapter` is the only module that uses Connexion and Flask: it
builds the plain request model (`inbound_from_request()`), the caller
(`current_principal()`), the request ID (`request_id()`: the [identifier of
the request](configuration/server.md#request-ids), or a new one), and problem responses
for gateway errors (`problem()`). A client's `X-Request-ID` stays in the headers of the
inbound request whatever `trust_incoming` says, so plugins should use the request ID of
their context rather than that header.

The caller (`Principal`) is identified as by access control and its
ownership helpers:

- `subject` and `subject_type`: the client ID of a service client
  (`client`), or else the user's subject (`user`), as stored with
  resources: user subjects (also in `acting_for`) are namespaced by their
  issuer (`<namespace>|<subject>`, by default with the issuer as namespace,
  unless the issuer keeps its subjects bare; cf. [several trusted
  issuers](authentication.md#several-trusted-issuers)); key
  quotas or records on both fields, as a client and a user may have the
  same identifier;
- `acting_for`: the user that a service client acts for (header
  `auth.on_behalf_of_header`), who owns the resources it creates (for example,
  tasks); service clients that may not act for users get `403`, invalid
  names `400` (the header of other callers is ignored here, but rejected
  by the ownership helpers);
- `groups`: the roles that access control applies
  (`foca.security.access_control.get_current_roles()`): the role mapped
  from the service client (`access_control.client_mapping`) and from group
  claims, and roles granted via global role rules (`g`, for example,
  `g, user:<namespace>|alice, admin`), also transitively; none for unidentified
  callers. So `roles` in the plugin configuration are access control
  roles.

### Later stages in apps

Apps that send a resource to its backend in several stages (see [later
stages](#later-stages)) run the `forward` phase for each later stage from a
snapshot of the request. Once a backend accepted the first stage, take the
snapshot and store it with the resource, then use it for each later stage
(a sketch: `run`, `attempt`, `result`, `backend` and `send()` are those of
the controller above):

```python
from foca.plugins import ForwardSnapshot, StageInfo

response = attempt.succeeded(result, remote_id=remote_id)
stored = run.forward_snapshot().model_dump(mode="json")  # for example, with the task

# later, for example in a worker, when the next stage is due
snapshot = ForwardSnapshot.model_validate(stored)
result = get_host().forward_stage_result(
    snapshot, backend, payload=next_task, stage=StageInfo(name="normal", number=1)
)
send(result.outbound)  # with the backend's credentials, as for an attempt
task["stage_provenance"].append(store.save(result.run))  # cf. "Provenance"
```

- `run.forward_snapshot()` raises `RuntimeError` before an attempt was
  accepted, and `ValueError` if a plugin's state is no JSON data or holds
  the caller's token, if the states exceed 64 KiB, or if a step's
  parameters change in JSON (for example, secrets; the message names the
  plugin, never the token): the app then stores no snapshot and can't run
  the `forward` phase for later stages. Take it only if the resource may
  have later stages, as it holds the plugins' states.
- The snapshot (`foca.plugins.stages.ForwardSnapshot`) holds the resolved
  pipeline (as in the provenance record), the caller without token and
  claims, each plugin's state after the accepted attempt's `forward` phase,
  the request's and resource's identifiers, and the request's method, path
  and `Via` header; never its payload, query or other headers. It holds the
  caller's identity and the plugins' states: keep it from users (also from
  the resource's owner), for example in a field that the API never returns.
  `ForwardSnapshot.model_validate()` refuses a stored snapshot of another
  format (`version`, now 1), or one whose steps don't fit the pipeline's
  source (the default pipeline has steps of origin `pipeline` only; a
  preset or a client's pipeline its own steps, of origin `preset` or
  `client`, and the admin's `prepend` and `append` steps), with
  `pydantic.ValidationError`: apps treat it as missing.
- FOCA trusts a valid snapshot: later stages check roles and
  `client_selectable` by the steps' origins (not for the admin's steps:
  `pipeline`, `prepend`, `append`), and use the caller's roles and the
  plugins' states as stored. The check of the origins refuses snapshots
  that FOCA never writes, but it is no protection against changes.
  Keeping stored snapshots from being changed is the app's job (storage
  that users can't write to). Apps that store
  them where that is not certain should sign them, for example with an
  HMAC over the snapshot's canonical JSON with a key of the app, and refuse
  snapshots whose signature doesn't match.
- `host.forward_stage_result(snapshot, backend, payload, stage)` builds
  the outbound request for `backend` with a copy of `payload`, with the
  request's method and path (or `method=` and `path=`), and no query or
  headers; runs the
  `forward` steps of the snapshot's pipeline, with `ctx.stage` set and each
  plugin's state restored; sets the `Via` header; runs the app's
  `validate_outbound`; and returns a `StageResult` with the outbound request
  (`result.outbound`) and the stage's run (`result.run`). It raises as the
  `forward` phase of an attempt would stop: `PipelineRejected` if a plugin
  rejected the stage, `PipelineFailed` if all alternatives of a required
  step failed (or none is left), `InvalidSelection` if the snapshot's
  pipeline is a preset or a client's own, which `client_pipelines` no
  longer allows (disabled, roles or `allowed`) or whose preset no longer
  exists, `LoopDetected` or `InvalidVia` for a stored `Via` header that
  names this gateway or would get too long, `NoBackendAvailable` for a
  backend at the gateway's own URL, `ValueError` for an invalid method or
  path, and the exception of `validate_outbound`. The gateway errors
  (`PipelineRejected`, `PipelineFailed`, `InvalidSelection`,
  `NoBackendAvailable`) carry the stage's run (`error.run`, with its
  `executions`, and `stage` in its provenance record, also in failure
  records of `store.save_failure(error.run, error)`); the stage is not
  retried at another backend, and the app decides what a failed stage
  means for the resource.
- The stage's run (`result.run`) records what the `forward` hooks did in
  the stage: `result.run.executions` holds their calls, with their
  annotations (`ctx.record()`) and changes (for example, which hook
  rewrote inputs or added executors), and `result.run.provenance()`
  returns the stage's provenance record (see [Provenance](#provenance)),
  with the plugins that ran, their executions and the `stage`; its `route`
  and `attempts` are empty and its `selection` is `null`, as the app chose
  the backend. Its `pipeline` is the pipeline as restored for the stage,
  without the alternatives and steps that were left out (see above);
  `stage.snapshot_hash` is the hash of the snapshot's pipeline (equal to
  `pipeline.resolved_hash` of the request's record), and `stage.dropped`
  lists what was left out, so that a record shows when a step of the
  request's pipeline did not run in the stage (also in the record of a
  failed stage, whose `pipeline` holds the steps that could be restored).
  For a preset or a client's pipeline, `pipeline.requested` refers to the
  tag, as in the request's record. FOCA
  doesn't add it to the request's record (`run.provenance()` of the first
  stage): apps that keep the provenance of a resource store it with the
  resource's other records, for example as a list of stage records next to
  the request's, through `ProvenanceStore.save(result.run)` as for the
  request (the pipeline and builds are then stored once).
- `host.forward_stage(...)` takes the same arguments and returns only the
  outbound request (`forward_stage_result(...).outbound`), as in FOCA
  0.25.0; its stage's run is then available on failure only, as
  `error.run`. `forward_stage_result()`, `StageResult` and the record's
  `stage` exist from FOCA 0.26.0 on: apps that use them require
  `foca>=0.26`.

## Provenance

Each run records what was requested and resolved (prospective) and what
actually ran (retrospective). `run.provenance()` returns it as plain JSON
data for the app to store with its resource (for example, the task):

- `engine`: versions of FOCA, the plugin API and the app (`app`: name and
  version from `GatewayApp(name=..., version=...)`, the host's `app_info`);
- `pipeline`: `source` (`default`, `preset` or `client`), `preset`,
  `requested` (a reference to the client's tag, for example,
  `tags[gateway.pipeline]`, as the tag is stored with the task anyway),
  `resolved` (steps with all parameters) and `resolved_hash`
  (`sha256:` of its RFC 8785 canonical JSON);
- `plugins`: the plugins that ran, by build key (a hash of identifier,
  distribution, version, entry point, RECORD digest and image digest);
- `executions`: per hook call, in order: step, phase, alternative, plugin,
  outcome, start time, duration, attempt number, error (the type only,
  as messages of plugins may hold secrets; logs get the message; FOCA's
  gateway errors and rejections keep theirs; see [Secrets in
  messages](#secrets-in-messages)), annotations
  (`ctx.record()`) and the changes: keyed hashes before and after
  (`hmac-sha256:`, with a random key per process, so that they can be
  compared within a record, but not guessed offline) and the changed JSON
  Pointers, without values (at most 256, then `truncated: true`; arrays
  whose length changed as a whole); fields that do not apply are left
  out;
- `route` (candidates in and out), the client's backend `selection` (with
  `discarded` items), the forwarding `attempts` (backend, outcome, reason,
  remote ID, timings, and `retry_of`: the number of the refused attempt
  that an attempt retries, if any, see [Forwarding](#forwarding)) and the
  `final_reason` (`forward_timeout`, `no_backend`, `outcome_unknown`) if
  forwarding failed. Backend URLs
  appear without user info, query and fragment;
- `stage`: for the run of a later stage only (see [Later stages in
  apps](#later-stages-in-apps)): its `name` and `number`, the
  `snapshot_hash` of the snapshot's pipeline (as `resolved_hash` of the
  request's record; `null` if it is no I-JSON), and `dropped`: the
  alternatives left out of the stage (`step`, `plugin` and `reason`:
  `not_loaded`, `not_allowed`, `invalid_params` or `check_failed`) and the
  steps without alternatives left (`step` and `reason`:
  `no_alternative_left`), in order, for all steps also when the stage
  fails; the first stage's record has no `stage`.

Records hold no IP addresses, tokens, header values or claims, and hashes
leave out credentials, client addresses (`Forwarded`, `X-Forwarded-For`,
`X-Real-IP`), `Set-Cookie` of responses and
`plugins.provenance.secret_headers`. Hashes of values with
little entropy (for example, short API keys, user names) can be guessed, so put
such headers in `secret_headers`, and declare secret plugin parameters as
`pydantic.SecretStr`, which records show as `**********`. Changed paths
are capped in number and length per call, and in size per run. Changed
paths name the keys of maps (for example, of `env` or `tags`), so keys should
hold no personal data. Records take at most 1 MiB of JSON
(`foca.plugins.provenance.MAX_RECORD_SIZE`): larger ones lose, in this
order, the changed paths, the annotations and the `resolved` pipeline
(`resolved_hash` stays), and get `truncated: true`. Plugins must
not `record()` personal data. Data that is no I-JSON (for example, integers beyond
2^53 - 1) is recorded as `error: not_json` instead of hashes (and of the
`resolved` pipeline); building and storing records never fails the
request. A record, shortened:

```json
{
  "engine": {"foca": "0.18.0", "plugin_api": 1,
             "app": {"name": "my-gateway", "version": "1.2.0"}},
  "request_id": "4f3c...",
  "pipeline": {"source": "preset", "preset": "encrypted-inputs",
               "requested": "tags[gateway.pipeline]",
               "resolved_hash": "sha256:9a1e..."},
  "plugins": {"sha256:77b0...": "org.example.tes.data.decrypt"},
  "executions": [
    {"step": "org.example.tes.data.decrypt", "phase": "request",
     "alternative": 0, "plugin": "sha256:77b0...",
     "plugin_id": "org.example.tes.data.decrypt", "outcome": "ok",
     "started_at": "2026-10-25T09:00:00.000Z", "duration_ms": 12.5,
     "annotations": {"volumes": 1},
     "changes": {"before": "hmac-sha256:01aa...",
                 "after": "hmac-sha256:c4d2...",
                 "paths": ["/payload/volumes"]}}
  ],
  "route": {"candidates_in": ["tes-a", "tes-b"],
            "candidates_out": ["tes-b", "tes-a"]},
  "selection": null,
  "attempts": [{"number": 1, "backend": "tes-b", "outcome": "accepted",
                "reason": null, "remote_id": "task-1",
                "started_at": "2026-10-25T09:00:00.020Z",
                "duration_ms": 80.1, "retry_of": null}],
  "final_reason": null
}
```

`foca.plugins.ProvenanceStore` stores the shared parts once, in
collections that the app owns and declares in its `db` config:

```python
store = ProvenanceStore(
    db.plugin_builds, db.pipelines, db.failed_runs  # names of the app
)
task["provenance"] = store.save(run)  # default/preset pipelines by hash
...
except GatewayError as error:
    store.save_failure(error.run, error)  # only if `record_failed` is on
```

- `plugin_builds` and `pipelines` are keyed by hash (`_id`) and need no
  index; only default and preset pipelines (admin-defined) are stored
  there, client pipelines stay inline and are deleted with the task. If
  writing them fails, the record keeps the pipeline and the build
  documents (`builds`) inline, with `stored: false`.
- Writes are synchronous: their timeouts are those of the app's MongoDB
  client (for example, `serverSelectionTimeoutMS`, `socketTimeoutMS` and
  `w`/`wtimeoutMS` in the connection string, cf. `MONGO_URI`), and add
  to the time of the request.
- Failed runs (for example, rejected requests, which have no task) are stored
  only with `plugins.provenance.record_failed: true`; give the collection
  a TTL index (`foca.plugins.provenance.FAILURE_INDEXES`, 30 days by
  default) for the retention you need. Failure records hold the same data
  as other records, plus the time and the error type; their `_id` is
  `run-` and the run's random ID (not the request ID, which clients can
  choose with [`trust_incoming`](configuration/server.md#request-ids); it
  is kept as the field `request_id`), so storing a
  record of the same run again replaces it. Records written by FOCA 0.19
  are keyed by request ID and keep their keys until they expire.
- The image digest of the app (env var `FOCA_IMAGE_DIGEST`, for example, set by a
  Helm chart) is stored with the builds, if set.

## Gateway tags

Gateways record where a request went in the tags of the task or run (TES
and WES string maps), under the reserved prefix (`plugins.tags.prefix`,
default `gateway.`), so that clients and dashboards see it with
`GET /tasks/{id}` (views `BASIC`, `FULL`) or `GET /runs/{id}`:

| Key | Value | Written |
|---|---|---|
| `gateway.pipeline_hash` | `sha256:` of the resolved pipeline (RFC 8785) | at creation |
| `gateway.pipeline_source` | `default`, `preset:<name>` or `client` | at creation |
| `gateway.plugins` | comma-separated `id@version` of the plugins that ran in the `request` phase, whatever their outcome (the provenance has all phases) | at creation |
| `gateway.provenance` | path of the provenance endpoint, if the app serves one | at creation |
| `gateway.backend` | base URL of the backend that accepted (or may have) | after forwarding |
| `gateway.backend_task_id` | identifier at the backend, if it accepted | after forwarding |
| `gateway.forwarded_at` | RFC 3339 UTC time of that attempt | after forwarding |
| `gateway.attempts` | number of attempts, for example, `3` | after forwarding |
| `gateway.route` | compact JSON of the last `max_route_entries` attempts: `url`, `outcome`, `reason`, and `retry_of` for a retry of a refused attempt (see [Forwarding](#forwarding)) | after forwarding |
| `gateway.route_truncated` | `true` if `gateway.route` omits earlier attempts or cuts the URL of the latest | after forwarding |

Values are at most 1 KiB (`gateway.route`: 4 KiB, earliest attempts dropped
first); URLs have no user info or query, and failures are reason codes,
never messages; `gateway.pipeline_hash` is left out for pipelines without
hash (no I-JSON), and `gateway.plugins` is empty if its first entry does
not fit. References that do not fit (`gateway.provenance`,
`gateway.backend_task_id`) are left out rather than cut, and lone
surrogates become `?`. FOCA provides the tags, and apps write them: they merge
`foca.plugins.tags.creation_tags(run)` into new tasks after the `request`
phase and `routing_tags(run)` after forwarding, and relay requests without
any key under the prefix (`strip_for_forwarding(tags, prefix)`), so nested
gateways write their own:

```python
from foca.plugins.tags import creation_tags, without_server_tags

prefix = host.conf.tags.prefix
task["tags"] = {
    **without_server_tags(request.payload.get("tags"), prefix),
    **creation_tags(run),
}
```

Dashboards can trust these tags: `request` hooks whose output adds,
changes or removes a key under the prefix (also the client's own
`gateway.pipeline` and `gateway.backends`) give `invalid_output`, so
plugins cannot forge them, and `without_server_tags()` drops all keys but
the client's before the merge, as a second line of defence. This applies
to payloads with a `tags` map (TES tasks, and WES runs as plugins see them,
cf. [WES requests](#wes-requests)); apps of other APIs apply
`without_server_tags()` themselves.

Clients may set only `gateway.pipeline` and `gateway.backends`; requests
with other keys under the prefix are refused (`400`). Clients that submit
a fetched task again (for example, to re-run it) must drop the other `gateway.*`
keys first.

## Plugin listing

Clients that choose pipelines per request (for example, SDKs, dashboards) list
what they may choose with `GET <base>/plugins` and
`GET <base>/plugins/{plugin_id}`, both authenticated. The listing holds
exactly what selection accepts from the caller: the plugins it may use in
its own pipelines (if it may send them: `client_pipelines` enabled, an
authenticated caller with its `roles`, `inline` allowed; then loaded,
`client_selectable`, and allowed for one of the caller's roles), with
title, description, group and subgroup (from identifiers
`<group>.<subgroup>.<name>`), phases, capabilities, maturity, distribution,
version, third-party data transfers (`data_transfers`), what the plugin
keeps in its store (`data_stored`) and the store's mode (`storage`:
`shared`, `local` or `off`, cf. [Plugin store](#plugin-store)), and the
JSON Schema of the parameters, never the admin settings; and the presets
it may choose (`presets` allowed, and the roles of their plugins).
`data_stored` and `storage` are required fields from version 1.1.0 of the
listing's specification on (`foca>=0.19`). It
also holds the steps of the default pipeline, the limits of
`client_pipelines` (with whether the caller has anything to choose, and
the identifiers of the `prepend` and `append` steps) and
`client_backends`, and the tag prefix. Callers without anything
to choose get no steps, as step identifiers default to plugin identifiers.
Plugins that the caller may not use give `404` (`plugin-not-found`),
whatever the reason, with the message `Plugin not available: path parameter
'plugin_id'`.

Apps serve the listing by adding FOCA's OpenAPI 3 specification
(`foca.plugins.api.SPEC_PATH`) to the files of their API specification, so
that the paths get the app's base path, security and access control. List
it first, so that the app's own `info` and `servers` win (later files update
earlier ones). Its operations set their own `x-openapi-router-controller`, so
a controller that the app adds to all operations with `add_operation_fields`
does not apply to them. Their operation IDs (`listFocaPlugins`,
`getFocaPlugin`) are taken in the merged specification, where operation IDs
must be unique. FOCA declares the media type of the app's error responses
(`exceptions.media_type`) for the errors of these operations when it registers
the specification:

```python
from pathlib import Path

from foca import Foca
from foca.plugins.api import SPEC_PATH

foca = Foca(config_file="config.yaml")
spec = foca.conf.api.specs[0]
files = spec.path if isinstance(spec.path, list) else [spec.path]
spec.path = [Path(SPEC_PATH), *files]
app = foca.create_app()
```

With access control enforced, allow the listing in the app's policies;
FOCA adds no policies of its own, for example:

```yaml
security:
  access_control:
    policies:
      - [p, user, "/ga4gh/tes/v1/plugins", GET]
      - [p, user, "/ga4gh/tes/v1/plugins/:plugin_id", GET]
      - [p, user, "/ga4gh/tes/v1/tasks/:id/provenance", GET]
```

These patterns need a model that matches paths with `keyMatch2` (for example,
FOCA's `resource_role_model.conf`), where `:plugin_id` matches one path
segment (a trailing `*`, for example, `plugins*`, does not match
`/plugins/<id>`); with `default_model.conf`, which matches paths exactly,
list each path explicitly.

The public service info gets generic descriptors only: apps add
`foca.plugins.api.service_info_fields(plugins_url=...)` to the fields of
their `service_info.runtime_fields` function, which gives

```json
{"gateway": {"client_pipelines": true, "client_backends": false,
             "capabilities": ["routing", "tagging"],
             "plugins_url": "https://gw.example.org/ga4gh/tes/v1/plugins"}}
```

without plugin identifiers, distributions or versions, which would map the
code a gateway runs to unauthenticated callers. Before the plugin host of
the process is in use (for example, when FOCA checks the service info on app
creation), the capabilities come from the plugin classes, so that no
plugin is set up before workers fork.

## Problem types

Gateway errors are problem details with the extension member
`problem_type`:

| Problem type (`#…`) | Status | When |
|---|---|---|
| `rejected` | 400, 403, 409, 413, 422 | a plugin rejected the request |
| `plugin-step-failed` | 500 | all alternatives of a required step failed |
| `invalid-pipeline` | 400 | the pipeline tag is invalid or not allowed |
| `invalid-backends` | 400 | the backends tag is invalid or not allowed, or an `allow` names only unknown identifiers |
| `reserved-tag` | 400 | the client set another tag under the reserved prefix, or the tags are no map |
| `no-backend-available` | 503 | no backend accepted the request |
| `forward-timeout` | 503 | the forwarding attempts took longer than `forward_timeout` |
| `invalid-via` | 400 | the `Via` header would exceed 1024 characters with the gateway's entry |
| `plugin-not-found` | 404 | the plugin is unknown or not available to the caller |
| `loop-detected` | 508 | the request passed this gateway already |
| `gateway-error` | 500 | other errors of the gateway |
