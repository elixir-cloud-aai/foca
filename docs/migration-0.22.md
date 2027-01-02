# Migrating to 0.22.0

FOCA 0.22.0 prepares for the ASGI release, which removes Flask: see
[Deprecated, removed in the ASGI release](#deprecated-removed-in-the-asgi-release)
and [Preparing for the ASGI release](preparing-for-asgi.md). Nothing is
removed in 0.22.0, but some defaults change, which clients, tests and log
checks may notice: the `detail` of responses to invalid requests and what is
logged at `INFO` (see [Validation reasons without request
values](#validation-reasons-without-request-values)), and how FOCA treats
routes that aren't operations of the specifications (see [Routes that aren't
operations](#routes-that-arent-operations)).

## Framework-neutral errors

FOCA prepares for its release on ASGI, without Flask. The classes of Werkzeug
and Connexion keep working in this release; replace them as follows before
the first release candidate on ASGI.

Raise and map the classes of `foca.errors` rather than those of Werkzeug and Connexion:

| Instead of | Use |
| --- | --- |
| `werkzeug.exceptions.BadRequest` | `foca.errors.BadRequest` |
| `werkzeug.exceptions.Unauthorized` | `foca.errors.Unauthorized` |
| `werkzeug.exceptions.Forbidden`, `connexion.exceptions.Forbidden` | `foca.errors.Forbidden`; `foca.errors.AccessDeniedProblem` in exception maps for Connexion's |
| `werkzeug.exceptions.NotFound` | `foca.errors.NotFound` |
| `werkzeug.exceptions.MethodNotAllowed` | `foca.errors.MethodNotAllowed` |
| `werkzeug.exceptions.Conflict` | `foca.errors.Conflict` |
| `werkzeug.exceptions.RequestEntityTooLarge` | `foca.errors.PayloadTooLarge` |
| `werkzeug.exceptions.UnprocessableEntity` | `foca.errors.UnprocessableContent` |
| `werkzeug.exceptions.InternalServerError` | `foca.errors.InternalServerError` |
| `werkzeug.exceptions.ServiceUnavailable` | `foca.errors.ServiceUnavailable` |
| `werkzeug.exceptions.HTTPException` | `foca.errors.HTTPError` |
| `connexion.exceptions.BadRequestProblem` | `foca.errors.RequestValidationProblem` |
| `connexion.exceptions.ExtraParameterProblem` | `foca.errors.ExtraParameterProblem` |
| `connexion.exceptions.OAuthProblem` | `foca.errors.AuthenticationProblem` |

Other arguments of the Werkzeug classes (`valid_methods`, `retry_after`) are
keywords in the new classes, for example, `MethodNotAllowed(valid_methods=["GET"])`.

### Challenges in `headers`

`foca.errors.Unauthorized` carries its `WWW-Authenticate` challenges in
`headers`, like any other header, also those of FOCA's token validation and
access control. Werkzeug's `www_authenticate` is deprecated on this class:

- Pass challenges as headers, for example,
  `Unauthorized(headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})`,
  instead of `Unauthorized(www_authenticate=...)`.
- Read them from `exc.get_headers()` instead of `exc.www_authenticate`, for example,
  to tell an invalid token (`Bearer error="invalid_token"`) from other
  rejections.

Give several challenges as one header each, for example,
`headers=[("WWW-Authenticate", "Basic"), ("WWW-Authenticate", "Bearer")]`;
FOCA reads one challenge per header.

Both still work, with a `DeprecationWarning`: the argument adds its
challenges to `headers`, and the attribute returns copies of those of
`headers` (`None` if there are none), so changes to them are lost unless
they are set again. They are removed with the first release
candidate on ASGI.

Exception maps with raw Werkzeug classes keep working, but FOCA logs a warning, once per
class, except for `werkzeug.exceptions.Forbidden`, which is the same class as
`AccessDeniedProblem` for now, so replace it yourself; they stop working with the first
release candidate on ASGI.

## Configuration access

`foca.get_config()` and `foca.get_custom_config()` are the only supported ways
to read the configuration in apps. Nothing breaks in this release, but the
following are deprecated, emit a `DeprecationWarning` and are removed with the
first release candidate on ASGI, which has no Flask app to attach the
configuration to:

| Instead of | Use |
| --- | --- |
| `current_app.config.foca`, `app.config.foca` | `get_config()`, in the app context of the app if it isn't the current one |
| `foca.config.access.get_app_config(app)` | `get_config()`, as above |
| `foca.config.access.set_app_config(app, config)` | Nothing for apps that FOCA creates; in scripts, `Foca.use_config()` (see [Preparing for the ASGI release](preparing-for-asgi.md#configuration)) |
| `current_app.config.foca.custom` | `get_custom_config(MyCustomConfig)`, typed |
| Setting `app.config.foca` | Change the configuration that `get_config()` returns, for example, `get_config().db = ...` |

`get_config()` returns the configuration of the current app, or, outside app
contexts (for example, in Celery workers or scripts), that of the most recently
created FOCA app, or of the most recent call of `Foca.use_config()` if that
came later.

`use_config()` is for scripts that use a configuration and its collections
(`get_collection()`) without creating an app: it registers the databases
without creating indexes and writes nothing to the database. It gives no app
context (see [Preparing for the ASGI
release](preparing-for-asgi.md#configuration)).

Where you passed an app that isn't the current one, for example, in tests, enter its
app context:

```python
# Before
config = get_app_config(app)
# After
with app.app_context():
    config = get_config()
```

To find remaining uses, turn deprecation warnings into errors in your tests
(see [Finding what still has to
move](preparing-for-asgi.md#finding-what-still-has-to-move)) or search for
`config.foca` and `get_app_config`.

To warn, FOCA gives Flask configurations of Flask's own class (as Connexion
creates them) a subclass of it until the attribute is removed:
`isinstance(app.config, flask.Config)` holds, but `type(app.config) is
flask.Config` doesn't. Apps with a configuration class of their own
(`config_class`) keep it, and `app.config.foca` doesn't warn there.

## Request and claims accessors

Nothing breaks. To prepare for the release on ASGI, where Flask's request and
Connexion's context are gone or differ (for example, in which part of the path they
give), read the request in controllers and helpers via FOCA's accessors:

| Instead of | Use |
| --- | --- |
| `flask.request.method`, `.path`, `.script_root`, `.url`, `.headers`, `.content_length`, `.remote_addr` | `foca.context.current_request()`: `method`, `path`, `root_path`, `url`, `headers`, `content_length`, `client_address` |
| `flask.request.environ["SERVER_PROTOCOL"]` | `current_request().protocol` |
| `flask.request.args`, to build URLs (for example, links to other pages) | `current_request().query` (as sent, read-only; `getlist()` for all values) |
| `flask.request.endpoint` | `current_request().operation_id` (the `operationId` of the specification), or `foca.utils.urls.get_operation_id()` |
| `flask.request.blueprint`, to find the API of the request | `foca.utils.urls.get_api_base_path()` |
| `flask.request.url_rule`, `.view_args` | `current_request().route` (the path template of the specification with the base path of the API, for example, `/ga4gh/tes/v1/tasks/{id}`, not Flask's `<id>`), `.path_params` |
| `request_ctx.connexion_context["token_info"]`, `connexion.context` | `foca.security.auth.current_token_info()` |
| Claims from the token info | `foca.security.auth.current_claims()` (`get_current_claims()` returns the same) |

Take path, query and body parameters, for example, instead of `request.json` or
`request.args`, from the arguments that Connexion passes to controllers. See
[Reading the current request](utilities.md#reading-the-current-request).

FOCA's own access control, resource ownership, token validation, plugin
gateway, URL and pagination helpers, logging and request validation read the
request in the same way. The one exception is the request body size limit
(`server.max_content_length`), which is middleware: it reads the raw input
(`wsgi.input`) before Connexion does, and moves to ASGI middleware with the
release on ASGI. What changes with it:

- The `operation_id` field of [log records](configuration/log.md) and the
  operation named in logs of nonconforming responses come from FOCA's route
  table: the `operationId` of the specification, also for operations routed
  via `x-openapi-router-controller` (before, for example, `controllers_findPets` for
  `findPets`), and empty for routes that aren't operations of the app's
  specifications (for example, added via Flask, or Flask's automatic answers to
  `OPTIONS`), and for Connexion apps not created by FOCA.
- `get_api_base_path()` and `get_resource_path()` find the API of the
  current request from FOCA's registry of APIs instead of Flask's
  blueprints. For requests to routes that aren't operations (for example, the
  Swagger UI of an API), they fall back as for requests outside the APIs.
- Query strings that aren't UTF-8 no longer fail pagination links or the
  check for unexpected query parameters; such bytes stay percent-encoded.

The controllers of the permissions API, `postPermission()` and
`putPermission()`, take the rule as the request body that Connexion passes as
`body`, so FOCA's specification no longer sets `x-body-name`. Specifications of
your own that route operations to them (for example, via `access_control.api_specs`,
copied from FOCA's) keep working with `x-body-name: permission`, but it is
deprecated: the controllers emit a `DeprecationWarning` for requests that pass
the body as `permission`, which Python shows only where deprecation warnings
are enabled, for example, in tests or with `-W default::DeprecationWarning`, so check
your specifications. Remove `x-body-name` from their request bodies; with any
other name, the controllers fail (`500`). When you call them directly, for example, in
tests, pass the rule as keyword argument `body`.

## Routes that aren't operations

FOCA now finds routes in its own route table, which holds the operations of
the specifications registered with the app (see [Finding the route of a path](utilities.md#finding-the-route-of-a-path)),
instead of in Flask's `url_map`. For routes that aren't operations, for example, the
Swagger UI, `openapi.json` or routes added to Flask directly, this changes:

- `is_permitted_for()` is `False` for their paths, not `True`.
- `me_path` on such a path is no longer refused or warned about.
- Ownership controllers routed through such a route (for example, a plain Flask rule
  rather than a specification) refuse requests. They also refuse requests that
  the policies of access control haven't allowed, for example, direct calls in a
  request context of your tests: call them through an enforced route.
- The `route` of requests that the plugin gateway passes to plugins is the
  path for such requests.

An app that doesn't use `create_connexion_app()` gets the route table from
`register_openapi()` and the registrations of access control; APIs it added
before aren't in it, and ownership controllers on them refuse requests.

## Test client

Nothing breaks. On ASGI, Flask's test client bypasses the middleware that
serves requests (security, validation, CORS, errors), and Flask's test
contexts are gone. Move your tests to `foca.testing` (see [Test
client](testing.md#test-client)), whose API stays:

| Instead of | Use |
| --- | --- |
| `app.app.test_client()` | `with foca.testing.Client(app) as client:`, or the fixture `foca_client` of the pytest plugin with a fixture `foca_app` of yours |
| `response.json`, `response.get_json()` | `response.json()` |
| `response.data`, `response.get_data()` | `response.content` |
| `response.get_data(as_text=True)` | `response.text` |
| `response.content_type`, `response.mimetype` | `response.headers["content-type"]` |
| `client.get(..., query_string=...)` | `client.get(..., params=...)` |
| `client.post(..., data=b"...", content_type="...")` | `client.post(..., content=b"...", headers={"Content-Type": "..."})` |
| `client.open(path, method="PUT")` | `client.request("PUT", path)` |
| `client.set_cookie(...)` | A `Cookie` header |
| `app.app.test_request_context(path, method=..., headers=..., query_string=...)` | `foca.testing.request_context(path, method, headers, app=app, params=...)`; for code that reads the body, send a request with `Client` |
| Setting `request_ctx.connexion_context["token_info"]` | `request_context(..., token_info={...})` |
| `app.app.app_context()`, to call controllers or helpers | `request_context(app=app)`, which gives the app context too; `get_config()` needs neither (see [Configuration access](#configuration-access)) |

`form` data (`data={...}`) stays as it is. Redirects aren't followed unless
you pass `follow_redirects=True`, as with Flask's client. `params` replace
query parameters of the same name in the URL, as in httpx, rather than adding
to them. Don't rely on the client address of requests of the client, which
changes with the release on ASGI; set it with `request_context(...,
client_address=...)`. Tests of WSGI middleware, which need other WSGI
environment values, keep using Werkzeug's `Client` on the Flask app until the
release on ASGI.

## Invalid fields in `400` responses

Responses to invalid requests keep their `title` and `status`, and add the
members `type`, `code` and `errors`, which list all invalid fields of the
request, not only the first, those of the body and the parameters together
(see [Invalid request](problems/invalid-request.md)). `detail` now names the
invalid fields by location and code by default (see [Validation reasons
without request values](#validation-reasons-without-request-values)).
Requests rejected for invalid parameters or bodies now raise
`foca.errors.InvalidFieldsProblem`, a subclass
of `RequestValidationProblem`, so exception maps and `except` clauses keep
working. Check the following:

- With `exceptions.public_members`, add `type`, `code` and `errors` to send
  the invalid fields.
- A `type` or `code` mapped to `RequestValidationProblem` is kept; remove it
  to get those of FOCA.
- Clients and tests that compare whole problem details of `400` responses
  get the new members.
- Rejected requests with invalid fields are logged by the locations and
  codes of the fields (for example, `Request rejected: #/name (too-long)`) instead
  of the validator's message, which quotes the rejected values.
- Declare `errors` in the problem details of your API specifications, for example,
  with FOCA's reusable schemas, and raise `InvalidFieldsProblem` for your own
  checks of fields.

## Deprecations in the logs

Nothing breaks. Besides emitting a `DeprecationWarning`, FOCA now logs each of
its deprecations once per process (once per Gunicorn worker) at `WARNING`, on
the logger `foca.deprecation` (see
[Deprecations](configuration/log.md#deprecations)), so that deprecated uses
show in the logs of deployed apps, where Python hides the warnings. Silence
them by setting a higher level for that logger.

## Finding Flask imports

Nothing breaks. FOCA's repository has the [ast-grep](https://ast-grep.github.io/)
rule `flask-import`
([`.ast-grep/rules/flask-import.yml`](https://github.com/elixir-cloud-aai/foca/blob/dev/.ast-grep/rules/flask-import.yml);
it isn't part of the Python package), which finds what still has to move
before the ASGI release: imports of Flask and its extensions (for example,
Flask-Cors), Werkzeug, Connexion's Flask modules, and Connexion's `request`
and `context`. Its note names the replacement for each: the
accessors above, `foca.errors`, `foca.testing`, `foca.get_config()`, and
tuples as responses. Werkzeug stays installed, but don't import it.

To adopt it, copy the file into your app's `.ast-grep/rules/`, set its
`files:` to your package and tests (for example, `my_app/**` and `tests/**`), and run
`ast-grep scan` (for example, via pre-commit). The rule has the severity `warning`
from FOCA 0.22, so the scan reports but doesn't fail; with the ASGI release,
FOCA's copy becomes an `error`: update your copy then.

## Deprecated, removed in the ASGI release

Nothing is removed in 0.22. The first release candidate of the ASGI release moves
to Connexion 3 `AsyncApp` and removes Flask, Flask-Cors and everything in FOCA
that takes a Flask app. In 0.22, FOCA's functions that take a Flask app
(`get_app_config()`, `set_app_config()`, `enable_cors()` and
`foca.factories.celery_app.create_celery_app()`), `app.config.foca` and
`www_authenticate` of `foca.errors.Unauthorized` emit a `DeprecationWarning`,
and exception maps with raw Werkzeug classes are logged as deprecated; FOCA
logs each deprecation once per process. Flask's own objects can't warn; the
ast-grep rule `flask-import` reports them (see [Finding Flask
imports](#finding-flask-imports)).

[Preparing for the ASGI release](preparing-for-asgi.md) lists everything that
goes away, with what to use now, examples, and how to find what is left.

## Validation reasons without request values

The `detail` of responses to requests rejected by Connexion's validation
changes by default. Before, with `exceptions.validation_details` (the
default), it was the validator's reason, which quotes rejected values, for example,
`'abcd' is too long - 'name'`, and for parameters also the schema. Now it
names the invalid fields by location and code, for example, `Invalid fields: #/name
(too-long)`, or, if no invalid fields are listed (for example, for a body that
isn't valid JSON or has unpaired surrogates), it is
the mapped `detail`, if any, or `The request is invalid.`
The invalid fields are listed in `errors`, without their values (see
[Request-specific
details](configuration/exceptions.md#request-specific-details)). Status and
`title` are unchanged; for the logs, see the end of this section. This
applies to all request validation exceptions, also to `BadRequestProblem`
(`RequestValidationProblem`) and `InvalidFieldsProblem` that FOCA or your
app raise: their own `detail` is replaced the same way; raise
`InvalidFieldsProblem` to name the invalid fields.

The invalid fields are named by location, so names that clients choose still
show: the names of unknown query and form parameters and unknown keys of the
body (percent-encoded) are in `detail` and in the `INFO` record `Request
rejected`, for example, `Invalid fields: abc123 (unknown-parameter)` for a
request with the query `?abc123=1`. Values that clients put into such names
are echoed.

Update tests and clients that check the old messages in `detail`: check the
invalid fields in `errors` instead, for example, their `pointer` or `parameter` and
`code`. If clients depend on the reasons, set the new option
`exceptions.validation_reasons: true` to keep them.

Access control lists an invalid user acted for (empty, blank, with
surrounding whitespace, not identifiable, or not a valid value of policy
rules, for example, with a comma; such users caused `500 Internal Server Error`
before, when the app made them owners, and are now rejected wherever the
user acted for is read, for example, also for listings and plugins) that a service
client names in the `auth.on_behalf_of_header` as an invalid field of that
header, with the code `invalid-value`, never the user, so that `detail` is,
for example, `Invalid fields: X-On-Behalf-Of (invalid-value)` by default; it was
`The request is invalid.` If your app passes the user (for example, from a body
field), check the field yourself and raise `InvalidFieldsProblem` to name
it.

FOCA also logs fewer values of clients at `INFO` and above: rejected users
acted for, invalid identifiers and values of policy rules (`PUT
/permissions/{id}`), and the role and subject of refused role grants and of
grants to groups that don't apply (`group_mapping` without
`keep_group_subjects`) are no longer logged there (values of rules and of
role grants at `DEBUG` only).
Request paths, which hold values of clients in path parameters, and the
reasons of request validation are moved to `DEBUG` too:

- The request logs of `log_traffic` (also of FOCA's own controllers) name
  the route of the request instead of its path, for example, `Incoming request:
  "GET /ga4gh/tes/v1/tasks/{id} HTTP/1.1" from 127.0.0.1` for a request to
  `/ga4gh/tes/v1/tasks/123`, or `<unknown route>` if no operation serves
  the request; the path is logged at `DEBUG` (`Path of request ...`).
- Denials of access control name the route instead of the path, for example,
  `Access denied: DELETE /items/{id} to 'alice'`; the path is logged at
  `DEBUG` (`Path of the denied request: ...`).
- Requests rejected by request validation without invalid fields are logged
  with the mapped `detail`, if any, or the title (for example, `Request rejected:
  Bad Request`) instead of the validator's reason, which is logged at
  `DEBUG` (`Reason for rejecting the request: ...`). This applies with
  `exceptions.validation_details` (the default); without it, the exception
  is logged at `ERROR`, with the reason, as before.

Update log checks that look for them; to keep the paths and reasons in
your logs, log at `DEBUG` (for example, for the logger `foca`).

### Plugin gateway messages

The plugin gateway's refusals of per-request pipelines and backends (`400`,
problem types `invalid-pipeline`, `invalid-backends`, `reserved-tag`)
follow the same rule, whatever the option: their `detail` names fields
(including keys, for example, of params), settings and the positions of steps
(from 0), never the client's values (see [Per-request pipelines and
backends](plugins.md#per-request-pipelines-and-backends)). These messages
change:

- Invalid steps: `Invalid pipeline: 0.alternatives.0.plugin (value_error)`,
  i.e., the location and the error type, instead of the validator's message
  (for example, `Invalid plugin identifier: '...'`); errors of a whole step (for example,
  of its `id`, or of both `plugin` and `alternatives`) are located by the
  step, for example, `Invalid pipeline: 0 (value_error)`.
- `Invalid pipeline: NaN, Infinity and -Infinity are not allowed`, instead
  of naming the constant.
- `Preset not available` and `Plugin not available in step 1`, without the
  name of the preset or plugin.
- `Step identifiers must be unique: step 1 repeats one; set unique 'id's`,
  instead of `Duplicate step identifier '...'`.
- Invalid params of plugins name the step by its position instead of its
  identifier, for example, `Invalid params of plugin 'foca.routing.ordered' in step
  0: 'seed' is not allowed (cf. 'allow_seed')`.
- `Tags under 'gateway.' other than 'gateway.pipeline' and
  'gateway.backends' are reserved for the gateway`, instead of naming the
  client's tag.
- `Invalid pipeline: JSON cannot be parsed` for errors of the JSON parser
  itself (for example, `Exceeds the limit (4300 digits) for integer string
  conversion…`), unless `exceptions.validation_reasons` is on, which keeps
  the parser's message.
- `GET /plugins/{plugin_id}`: `Plugin not available: path parameter
  'plugin_id'`, without the identifier.

Update tests and clients that check these messages; the problem types are
unchanged. Errors in the configuration of the gateway (at startup) keep
their messages.
