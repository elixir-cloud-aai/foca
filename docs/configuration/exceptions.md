# `exceptions`

FOCA responds to all exceptions with
[problem details](https://www.rfc-editor.org/rfc/rfc9457)
(by default as `application/problem+json`, cf.
[Media type](#media-type)), for example:

```json
{"title": "Not Found", "status": 404}
```

By default, exceptions with an HTTP error status code (for example, the classes of
`foca.errors`, such as `foca.errors.NotFound`) get that status
and its standard reason phrase as title, and all other exceptions `500
Internal Server Error`. For `413`, `414`, `416` and `422`, titles are the
[RFC 9110](https://www.rfc-editor.org/rfc/rfc9110) phrases on all Python
versions (for example, `Content Too Large`; Python 3.12 and earlier have older ones,
such as `Request Entity Too Large`). To customize problem details, map exception
classes to problem details in a dictionary:

```yaml
exceptions:
  mapping: my_app.exceptions.problems
  public_members: [title, status, detail]
  logging: oneline
  media_type: application/problem+json
```

```python title="my_app/exceptions.py"
from foca.errors import NotFound


class PetNotFound(NotFound):
    pass


problems = {
    NotFound: {"title": "Not Found", "status": 404},
    PetNotFound: {
        "title": "Pet Not Found",
        "status": 404,
        "detail": "We have never heard of this pet.",
        "type": "https://example.org/problems/pet-not-found",
    },
}
```

Each entry must have an integer `status` (400 to 599, used as the response's
status code) and a string `title`; other members are optional. Exceptions
that are not listed are handled like their closest listed base class, so a
subclass of `PetNotFound` gets the problem details of `PetNotFound`, and other
subclasses of `NotFound` those of `NotFound`. The bases `HTTPError` and
`HTTPException` come after all specific classes. An entry for `Exception` is only
used for exceptions without status code. With `public_members`, only the
listed members are returned to clients (by default, all are).

Exceptions are logged with their full problem details, here on a single line,
including any traceback (`logging`: `oneline`, `minimal`, `regular` or
`none`). URLs in what is logged lose their user info and
queries, which may hold secrets such as the signatures of presigned URLs (see
[`redact_urls()`](../utilities.md#removing-secrets-in-urls-from-messages)).

Declare the media type of error responses (by default
`application/problem+json`) and a problem details schema for error responses
in your API specifications, as FOCA's permissions API and the examples do.

## Exception classes

Raise and map the classes of `foca.errors`, which stay the same on all web frameworks:
`BadRequest`, `Unauthorized`, `Forbidden`, `NotFound`, `MethodNotAllowed`, `Conflict`,
`PayloadTooLarge`, `UnprocessableContent`, `InternalServerError` and
`ServiceUnavailable`, with their base class `HTTPError`. Each has `code` and
`description`, and takes `headers` for the error response:

```python
from foca.errors import ServiceUnavailable

raise ServiceUnavailable("Try again later", headers={"Retry-After": "120"})
```

For now they subclass their Werkzeug counterparts, and a mapping of either applies to
both. Mapping raw Werkzeug classes still works, but logs a warning once per class; it
stops working with the first release candidate on ASGI (see the [migration
guide](../migration-0.22.md)).

Map Connexion's problems by these names, which also stay the same:

| Name | Connexion 2 class | Raised for |
| --- | --- | --- |
| `RequestValidationProblem` | `BadRequestProblem` | Invalid requests. |
| `ExtraParameterProblem` | `ExtraParameterProblem` | Unknown parameters. |
| `AuthenticationProblem` | `OAuthProblem` | Missing or malformed credentials. |
| `AccessDeniedProblem` | `Forbidden` | Denied access. |

```python
from foca.errors import AuthenticationProblem, NotFound, RequestValidationProblem

problems = {
    NotFound: {"title": "Not Found", "status": 404},
    RequestValidationProblem: {"title": "Bad Request", "status": 400},
    AuthenticationProblem: {"title": "Unauthorized", "status": 401},
}
```

## Request-specific details

Problem details mapped to an exception class are the same for all its
exceptions. So that clients learn why a request was rejected by Connexion's
validation (for example, for a missing parameter or a request body that does not
match its schema), `validation_details` is on by default:

```yaml
exceptions:
  validation_details: true
  validation_reasons: false
  max_detail_length: 500
```

Responses to Connexion's validation exceptions (`BadRequestProblem` and
`ExtraParameterProblem`) get a `detail` that names the invalid fields by
location and code, without their values (see below), with the title and
status as mapped, for example:

```json
{
  "title": "Bad Request",
  "status": 400,
  "detail": "Invalid fields: #/name (too-long)"
}
```

Responses also list all invalid fields of the request in the member
`errors` (those of the body and the parameters together), with `type` and
`code` of the problem type
[Invalid request](../problems/invalid-request.md), so that clients can show
each message at its field; raise `foca.errors.InvalidFieldsProblem` to list
the invalid fields of checks of your own the same way:

```json
{
  "title": "Bad Request",
  "status": 400,
  "detail": "Invalid fields: #/name (too-long)",
  "type": "https://foca.readthedocs.io/en/latest/problems/invalid-request/",
  "code": "invalid-request",
  "errors": [
    {
      "detail": "Must be at most 3 characters long.",
      "pointer": "#/name",
      "code": "too-long"
    }
  ]
}
```

Like all error responses, they have the configured media type and only the
public members (without `detail` in `public_members`, no `detail` is
sent; list `type`, `code` and `errors` there to send the invalid fields). The
invalid fields are logged at `INFO` by location and code (for example, `Request
rejected: #/name (too-long)`), otherwise the mapped `detail`, if any, or the
title (for example, `Request rejected: Bad Request`), instead of the exception. As
validators quote rejected values in their reasons, the reason is logged at
`DEBUG` only (for example, `Reason for rejecting the request: 'abcd' is too long -
'name'`). Logged values are shortened and escaped, and nothing is logged if
`logging` is `none`. Connexion's validation logger
(`connexion.decorators.validation`) logs the validator's message in full
and unescaped (and rejected values can be as large as the request body), so
its messages on rejected requests are filtered out, for all apps of the
process.
Exceptions that your app raises as `BadRequestProblem` (for example, FOCA's
[access control](../access-control.md) for an invalid user acted for) are
handled the same way: by default, their `detail` is replaced by the invalid
fields, if listed, otherwise the mapped or fixed `detail`; with
`validation_reasons: true`, their `detail` is sent, so keep internals out of
it. FOCA's access control lists a user acted for that is named in the
`auth.on_behalf_of_header` and invalid (for example, blank) as an invalid field
that names the header, not the user, for example, `Invalid fields: X-On-Behalf-Of
(invalid-value)`; for a user that your app passes (for example, from a body field),
FOCA doesn't know the field, so check it yourself and raise
`InvalidFieldsProblem` to name it. Set
`validation_details: false` to respond with the problem details mapped to
the exception class instead (without `errors`), whatever was wrong with the
request, and to log the exception (Connexion's validation logger then logs
its messages too, unless another app of the process has validation details on).

By default (`validation_reasons: false`), `detail` quotes no values of the
request: it names the invalid fields by location and code, for example, `Invalid
fields: #/name (too-long)`, if they are listed (and `errors` is public),
otherwise it is the mapped `detail`, if any, or `The request is invalid.`
The invalid fields are listed in `errors` without their values; their
pointers and parameter names may still include keys or parameter names of
the request (for example, an unexpected property). Validators' reasons quote what
they reject: values of the request (for example, `'abcd' is too long`), unexpected
keys and, for parameters, the schema. Set `validation_reasons: true` only if
clients depend on the reasons (as `detail` was up to FOCA 0.21): `detail`
is then the validator's reason (for form data, the reasons joined by `; `),
or the mapped `detail` if there is no reason, for example, `'abcd' is too long -
'name'`. The logs are the same either way. The option
applies with `validation_details` only, to all request validation
exceptions, including `RequestValidationProblem` that FOCA (for example, access
control) or your app raise; raise `InvalidFieldsProblem` to tell clients
which fields are invalid. Errors of the plugin gateway's selection of
pipelines and backends aren't request validation; their messages name
fields, settings and the positions of steps, by default never the client's
values (see [per-request
choices](../plugins.md#per-request-pipelines-and-backends)). The gateway
uses `validation_reasons` alone (also without `validation_details`) to
decide whether errors of the JSON parser itself on a client's pipeline
(for example, on integers with too many digits), which may describe the value, are
passed on; by default, they are described as `Invalid pipeline: JSON cannot
be parsed`.

A response to a body whose `name` is too long, by default:

```json
{
  "title": "Bad Request",
  "status": 400,
  "detail": "Invalid fields: #/name (too-long)",
  "type": "https://foca.readthedocs.io/en/latest/problems/invalid-request/",
  "code": "invalid-request",
  "errors": [
    {
      "detail": "Must be at most 3 characters long.",
      "pointer": "#/name",
      "code": "too-long"
    }
  ]
}
```

Details longer than `max_detail_length` (by default 500 characters, at least
1) are shortened in the middle, keeping their start and end (for example, the field
names at the end of a validator's message), joined by `…`.

To respond with request-specific details from your controllers (for example, which
identifier conflicts), use `problem_response()`, with extension members as
keyword arguments:

```python
from foca.errors.exceptions import problem_response
from foca.errors import Conflict


def post_service(body):
    service_id = body["id"]
    if exists(service_id):
        return problem_response(
            Conflict(f"Service '{service_id}' exists."),
            serviceId=service_id,
        )
    ...
```

```json
{
  "title": "Conflict",
  "status": 409,
  "detail": "Service 'x' exists.",
  "serviceId": "x"
}
```

The response has the problem details mapped to the class of the werkzeug
exception, with its status code, its description as `detail` (shortened to
`max_detail_length`) and the extension members, and, like all error
responses, the configured media type, only the public members and the
headers of the exception (for example, `WWW-Authenticate`); with `public_members`,
list the extension members there, too. Exceptions that are not werkzeug
HTTP exceptions (for example, Connexion's) or have no HTTP error status code or
description raise a `ValueError`, as do the extension members `title`,
`status`, `detail` and `type` (map problem types to exception classes
instead). To shorten request-specific
values in your own log messages the same way, use `shorten_detail()`, and
escape them with `foca.utils.logging.escape_log_value()`:

```python
from foca.errors.exceptions import shorten_detail
from foca.utils.logging import escape_log_value

logger.info("Rejected: %s", escape_log_value(shorten_detail(reason)))
```

## Invalid responses

With [`validate_responses`](api.md), responses that don't match the API
specification are errors of the app: clients get the problem details of the
exception (by default `500 Internal Server Error`), without the validator's
message. FOCA logs the operation and the validation error (the path of the
failed keyword in the schema and, for `required`, the missing properties), but
nothing of the response body, which may hold personal data or be large, and no
traceback, for example:

```text
{"title": "Internal Server Error", "status": 500} Response of operation '/ga4gh/v1.my_app_controllers_get_pet' does not conform to its specification: failed at schema path '/properties/name/type'
```

With `logging: none`, nothing is logged; all other values give this one line,
without a traceback, as the validator's message in it has the response body.
For the same reason, the messages of Connexion's validation logger on invalid
responses are always filtered out, for all apps of the process, also with
`validation_details: false`. Connexion also logs response bodies at `DEBUG`, as
extra fields of its records (logger `connexion.apis.abstract`), which formatters
that write such fields would show; keep that logger above `DEBUG` in production.

## Media type

All error responses have the media type (`Content-Type`) set in
`media_type`: errors raised by your controllers, request validation and
security errors raised by Connexion (for example, `400 Bad Request` for a missing
parameter or `401 Unauthorized` for a missing token), and `404 Not Found` and
`405 Method Not Allowed` for unknown routes and methods. Only the media type
changes; the body is always the same problem details JSON object. Clients
cannot choose the media type (for example, via `Accept`).

Keep the default `application/problem+json` unless your app implements an
API specification that declares another media type for error responses,
for example, `application/json`, as many GA4GH API specifications do:

```yaml
exceptions:
  media_type: application/json
```

The media type must be a JSON media type without parameters, i.e., of the
form `type/json` or `type/subtype+json` (for example, `application/json`,
`application/problem+json` or `application/vnd.example.error+json`), as the
body is JSON; other values raise a `pydantic.ValidationError`. Media types
are case-insensitive and stored in lower case.

FOCA's default [permissions API](access-control.md) specification declares
the configured media type for its error responses. Custom specifications
(`security.access_control.api_specs`) and your own specifications must
declare it themselves.

## Headers

Error responses keep the headers of HTTP exceptions (`foca.errors` and Werkzeug) and of
Connexion's `ProblemException` (`headers`), except headers describing the
body (`Content-Type`, cf. [Media type](#media-type), `Content-Length`,
`Content-Encoding` and `Transfer-Encoding`), for example:

- `Allow` for `405 Method Not Allowed` (unknown methods, or
  `MethodNotAllowed(valid_methods=[...])`)
- `WWW-Authenticate` for `401 Unauthorized`
  (`Unauthorized(headers={"WWW-Authenticate": "Basic realm=x"})`)
- `Retry-After` for, for example, `503 Service Unavailable`, if set
  (`ServiceUnavailable(retry_after=120)`)

Headers are dropped if the exception is mapped to problem details with
another status, as they may not apply to it.

`401 Unauthorized` responses of FOCA's
[token validation](../authentication.md) and access control carry a Bearer
challenge as per [RFC 6750](https://www.rfc-editor.org/rfc/rfc6750#section-3),
so that clients can tell, for example, that they need to log in again:

- `WWW-Authenticate: Bearer error="invalid_token", error_description="The
  access token could not be validated"` for invalid tokens (for example, malformed,
  expired or of an untrusted issuer)
- `WWW-Authenticate: Bearer` otherwise, for example, if the identity provider is not
  available or the token lacks the identity claim of
  [access control](../access-control.md), as logging in again would not
  help

Security errors raised by Connexion without a challenge of their own (for example,
for a missing token) get `WWW-Authenticate: Bearer`, as FOCA supports Bearer
tokens only. For operations secured with other schemes (for example, HTTP Basic),
raise exceptions with their own challenge in your security functions
(`Unauthorized(headers={"WWW-Authenticate": "Basic realm=x"})`). To tell
why a token was rejected, read the challenges from `exc.get_headers()`;
`www_authenticate` of `foca.errors.Unauthorized` is deprecated.

::: foca.models.config.ExceptionConfig
    options:
      members: false

::: foca.models.config.ExceptionLoggingEnum
