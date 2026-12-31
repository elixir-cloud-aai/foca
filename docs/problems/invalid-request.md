# Invalid request

<!-- The URL of this page is the problem type
`https://foca.readthedocs.io/en/latest/problems/invalid-request/`
(`foca.errors.fields.INVALID_REQUEST_TYPE`): don't move or rename it. -->

Problem type `https://foca.readthedocs.io/en/latest/problems/invalid-request/`,
code `invalid-request`: the request has invalid fields, listed in `errors`.

FOCA apps respond to requests with invalid fields with `400 Bad Request` and
[problem details](https://www.rfc-editor.org/rfc/rfc9457) that list every
invalid field in the extension member `errors`, in the form of the example
of [RFC 9457, section 3](https://www.rfc-editor.org/rfc/rfc9457#section-3),
so that clients can show each message at its field, without validation rules
of their own:

```json
{
  "type": "https://foca.readthedocs.io/en/latest/problems/invalid-request/",
  "title": "Bad Request",
  "status": 400,
  "detail": "Invalid fields: #/name (too-long); #/organization/url (invalid-format); #/url (required)",
  "code": "invalid-request",
  "errors": [
    {
      "detail": "Must be at most 3 characters long.",
      "pointer": "#/name",
      "code": "too-long"
    },
    {
      "detail": "Must be a valid URI.",
      "pointer": "#/organization/url",
      "code": "invalid-format"
    },
    {
      "detail": "Is required.",
      "pointer": "#/url",
      "code": "required"
    }
  ]
}
```

Invalid parameters are named instead, for example,
`{"detail": "Must be at most 10.", "parameter": "limit", "code": "too-large"}`.
`title` and `status` are as before, and clients that only show `detail`
keep working: by default, it names the invalid fields by location and code,
for example, `Invalid fields: #/name (too-long)`. With
`exceptions.validation_reasons: true`, it describes the first invalid field
in the validator's words instead, which may quote the rejected value (see
[Request-specific
details](../configuration/exceptions.md#request-specific-details)). Nothing
in the format is specific to FOCA: generic RFC 9457 clients understand
`errors`, and clients can show the messages without knowing the codes.

## Entries

Each entry of `errors` has:

- `detail`: a readable message. Messages are written from the schema (for example,
  the maximum length), never from the rejected value, which may hold secrets,
  such as credentials in URLs. Locations, though, may have keys and parameter
  names of the request, for example, of unknown properties and parameters.
- `pointer`: the field in the request body, as a
  [JSON Pointer](https://www.rfc-editor.org/rfc/rfc6901) in URI fragment form,
  for example, `#/organization/url` or `#/tags/0` (`#` for the whole body); or
  `parameter`: the name of the query, path, header, cookie or form data
  parameter.
- `code`: a stable, kebab-case code of what is wrong, for example, `too-long`.

There are at most 100 entries. Long messages, parameter names and pointers
are shortened to `exceptions.max_detail_length` (pointers to the closest
containing field that fits).

## Codes

FOCA's request validation uses these codes:

| Code | Meaning |
| --- | --- |
| `required` | A required property or parameter is missing. |
| `invalid-type` | The value has the wrong type. |
| `invalid-value` | The value is not one of the allowed values (`enum`). |
| `invalid-format` | The value doesn't have its format, for example, `uri` or `date-time`. |
| `too-long` | The string is too long (`maxLength`). |
| `too-short` | The string is too short (`minLength`). |
| `pattern-mismatch` | The string doesn't match its pattern. |
| `too-large` | The number is too large (`maximum`). |
| `too-small` | The number is too small (`minimum`). |
| `not-multiple-of` | The number is not a multiple of `multipleOf`. |
| `too-many-items` | The array has too many items (`maxItems`). |
| `too-few-items` | The array has too few items (`minItems`). |
| `duplicate-items` | The array has duplicate items (`uniqueItems`). |
| `too-many-properties` | The object has too many properties (`maxProperties`). |
| `too-few-properties` | The object has too few properties (`minProperties`). |
| `missing-dependency` | A property requires others (`dependencies`). |
| `unknown-property` | The object has a property its schema doesn't allow (`additionalProperties: false`). |
| `unknown-parameter` | The request has a parameter that the specification doesn't define (`strict_validation`). |
| `no-match` | The value matches none, or more than one, of the schemas of `anyOf` or `oneOf`. |
| `not-allowed` | The value matches the schema of `not`. |
| `read-only` | The request sets a read-only property. |
| `invalid` | Any other constraint. |

### Codes of the permissions API

Requests to FOCA's [permissions API](../access-control.md#rule-values) are
first checked against its specification, like all requests: fields that the
schema rejects are reported with the codes above (for example, `required` at
`#/rule/v0` for an empty `rule`, or `invalid-type` for a `page` that is not an
integer). The permissions API then checks rules, identifiers and pages
itself, which matters for what the schema can't check (for example, the policy types
and number of values of the app's model) and for custom `api_specs` with
looser schemas. These checks stop at the first invalid field, so each
response names one, with these codes:

| Code | Reported at | Meaning |
| --- | --- | --- |
| `invalid-type` | `#`, `#/rule`, `#/policy_type`, `#/rule/vN` | The body or `rule` is not an object, or `policy_type` or a value is not a string. |
| `required` | `#/rule`, `#/policy_type` | `rule` or `policy_type` is missing. |
| `pattern-mismatch` | `#/policy_type` | `policy_type` is not `p` or `g`, optionally followed by digits. |
| `unknown-policy-type` | `#/policy_type` | `policy_type` is not defined in the app's access control model. |
| `unknown-property` | `#/rule/<key>` | `rule` has a key other than `v0` to `v5`. |
| `non-consecutive-keys` | `#/rule` | The keys of `rule` are not consecutive, starting from `v0`. |
| `wrong-value-count` | `#/rule` | `rule` has more or fewer values than its policy type's definition has fields. |
| `too-short`, `too-long` | `#/rule/vN` | A value is empty or longer than 1024 characters. |
| `invalid-character` | `#/rule/vN`, parameter `id` | A value has a comma or line break, or starts with `#`; or `id` has characters other than those of `access_control.id_charset`. |
| `invalid-pattern` | `#/rule/vN` | The action of a policy rule is not a valid regular expression. |
| `opt-in-role` | `#/rule/v1` | A role rule grants an opt-in role. |
| `unknown-user` | `#/rule/vN`; the subject's path parameter (for example, `userId`) of the [endpoints for managing roles](../access-control.md#endpoints-for-managing-roles) | A value, or the subject of a role, names a user that no trusted issuer has, for example, `user:alice` without the namespace of an issuer that namespaces its subjects (with the models that FOCA ships; see [Users of no trusted issuer are refused](../migration-0.24.md#users-of-no-trusted-issuer-are-refused)). |
| `refused-policy-type` | `#/policy_type` | The app refuses rules of the policy type in the API (`access_control.api_refused_rules.policy_types`). |
| `refused-role` | `#/rule/v1` | A role rule grants a role that the app refuses in the API (`access_control.api_refused_rules.roles`). |
| `refused-path` | `#/rule/vN` | A path of the rule may apply to a path that the app refuses in the API (`access_control.api_refused_rules.paths`). |
| `invalid-length` | parameter `id` | `id` doesn't have the length `access_control.id_length`. |
| `too-small`, `too-large` | parameters `page_size`, `page` | `page_size` is out of range, or `page` is negative or beyond the last page. |

Apps add codes of their own for their own checks (see below), for example,
`scheme-not-allowed`; document them in their API specifications.

## What is collected

All invalid fields of the request body (JSON or form data, against the
schema of the request body) are listed, and all invalid parameters, together
in one response: first the fields of the body, then the parameters; `detail`
describes the first invalid field of the body, if any. With
`strict_validation`, unknown parameters are listed together with the invalid
declared ones; for operations without declared parameters, unknown query
parameters are only listed if the body is valid. If the invalid declared
parameters can't be listed (see below), the others are listed without them;
if the parameters can't be checked at all, the body's fields are listed
alone, and a warning is logged.
Body and parameters are listed together with FOCA's validators only, not
with validators of your own in the Connexion option `validator_map`. The
app's own checks run on valid requests only.
Requests rejected for other reasons, for example, a body that is not valid JSON or
has unpaired surrogates, or form fields of an OpenAPI 3 request body that
can't be converted to their type, get no `errors`, even if parameters are
invalid too, and, by default, the mapped `detail` or a fixed one (with
`exceptions.validation_reasons: true`, the reason, as before). Otherwise,
if any invalid field can't be listed (for example, for an unexpected schema), the
request is rejected as before, without `errors`, and a warning is logged.

## Checks of your app

Raise `foca.errors.InvalidFieldsProblem` with the invalid fields of checks of
your own, for example, of URLs, so that clients get them like those of the schema
validation:

```python
from foca.errors import FieldError, InvalidFieldsProblem, json_pointer


def post_service(body):
    errors = []
    for index, service in enumerate(body["services"]):
        if not service["url"].startswith("https://"):
            errors.append(
                FieldError(
                    detail="Must use HTTPS.",
                    code="scheme-not-allowed",
                    pointer=json_pointer("services", index, "url"),
                )
            )
    if errors:
        raise InvalidFieldsProblem(errors)
    ...
```

`json_pointer()` escapes the keys as per RFC 6901 and URI fragments. Write
messages without the rejected values. `InvalidFieldsProblem` is a
`RequestValidationProblem`: it is mapped and handled like Connexion's request
validation errors: by default, `detail` names the invalid fields by location
and code. With `exceptions.validation_reasons: true`, its own `detail` is
sent, or, without one, the locations and messages of the fields.

## Configuration

Invalid fields are part of the request-specific details of
`exceptions.validation_details` (on by default; cf.
[`exceptions`](../configuration/exceptions.md#request-specific-details)):
without them, responses have the problem details mapped to the exception
class only. A `type` or `code` mapped to the exception class (for example, to
`RequestValidationProblem`) is kept, for example, for a problem type URI of your
own. With `exceptions.public_members`, list
`type`, `code` and `errors` there to send them; otherwise `detail` is the
mapped `detail`, if any, or a fixed message, unless
`exceptions.validation_reasons: true` sends the validator's reason, which
may quote rejected values (cf.
[`exceptions`](../configuration/exceptions.md#request-specific-details)).

## API specifications

Declare the problem details with `errors` in your API specifications. FOCA
ships reusable OpenAPI 3 schemas, `Problem` and `FieldError`, in
`foca/api/problem-details.yaml` (in the installed package:
`importlib.resources.files("foca.api") / "problem-details.yaml"`). Copy the
file next to your specification and merge it into it, then refer to the
schemas in your error responses:

```yaml
api:
  specs:
    - path:
        - specs/openapi.yaml
        - specs/problem-details.yaml
```

```yaml title="specs/openapi.yaml"
paths:
  /services:
    post:
      responses:
        "400":
          description: The request is invalid.
          content:
            application/problem+json:
              schema:
                $ref: "#/components/schemas/Problem"
```

FOCA's [permissions API](../access-control.md) declares the same schemas.
