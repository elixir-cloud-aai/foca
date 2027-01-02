# Utilities

FOCA provides a few helpers that are commonly needed in microservices. See
the [API reference](reference.md) for all arguments.

## Generating identifiers

`generate_id()` generates random identifiers, for example, for resources:

```python
from foca.utils.misc import generate_id

resource_id = generate_id(charset="ABCDEFGHJKLMNPQRSTUVWXYZ23456789", length=8)
```

Characters are drawn with Python's `secrets` module, so identifiers are not
predictable from previously generated ones. The defaults (6 letters or
digits) are fine for resource identifiers if they are checked on insert, with a
unique index and a new identifier on a conflict, as collisions become likely with
tens of thousands of resources (use a longer `length` then), but do not use them
for secrets such as tokens. Pass the characters themselves as
`charset`; expressions such as `string.ascii_uppercase + string.digits` are
not evaluated.

For the character set and length in the custom configuration of an app, use
the model `foca.models.config.IdConfig`, which rejects character sets that aren't
fit for identifiers (empty, expressions, `/` or dots only). By default, it has
uppercase letters and digits, and `generate_id()` has letters of both cases and
digits:

```python
from foca.models.config import FOCABaseConfig, IdConfig
from foca.utils.misc import generate_id


class CustomConfig(FOCABaseConfig):
    id: IdConfig = IdConfig()


def new_id(conf: CustomConfig) -> str:
    return generate_id(charset=conf.id.charset, length=conf.id.length)
```

## Paginating lists

`foca.utils.pagination` has helpers for lists with an offset and a limit:
`get_page()` checks the parameters (`400 Bad Request` for invalid ones, and limits
above `max_limit`, by default 1000, are reduced to it; `default_limit` is 100
unless set otherwise), and `get_page_links()`
builds links to the other pages from the [public URL](#building-public-urls) of
the app, with the path and the other query parameters of the request:

```python
from foca import get_collection
from foca.utils.pagination import get_link_header, get_page, get_page_links


def getPets(offset=None, limit=None):
    page = get_page(offset, limit, default_limit=50)
    pets = get_collection(db="myDb", collection="pets")
    items = list(
        pets.find({}, {"_id": False}).sort("id").skip(page.offset).limit(page.limit)
    )
    links = get_page_links(page, total=pets.count_documents({}))
    return {"items": items, "links": links}, 200, {"Link": get_link_header(links)}
```

```json
{
  "first": "https://api.example.org/pets?offset=0&limit=50",
  "next": "https://api.example.org/pets?offset=50&limit=50",
  "last": "https://api.example.org/pets?offset=100&limit=50"
}
```

The relations are `first`, `prev`, `next` and `last`. Without `total` (counting
may be expensive), there is no `last`, and always a `next`. Declare the
parameters and the response in your API specification. The app needs
`server.public_url`; otherwise, `get_page_links()` raises a `RuntimeError`.

Offsets have the usual limits of such pagination: items may be skipped or returned
twice if the list changes between requests, and MongoDB reads all items it skips,
so that large offsets on large collections are slow. If that matters for an API,
use [page tokens](#page-tokens) instead, or reject large offsets in the
controller.

### Page tokens

Many GA4GH APIs page lists with opaque page tokens instead (for example, `pageSize`
and `pageToken`, or `page_size` and `page_token`, and `next_page_token` in the
response). Such pages continue after the last item of the previous page
(keyset pagination), so no item is skipped or repeated when other items are
added or deleted between requests, and MongoDB reads no skipped items. Items
added before that last item, in the sort order, belong to pages already read,
so they don't come; items whose sort values change between requests may be
missed or come twice, so sort by values that don't change, for example, the time of
creation.
`foca.utils.pagination` has helpers for them:

- `get_page_size()` checks the page size of a request against a default and
  a maximum (by default 100 and 1000). Unlike `get_page()`, it refuses sizes
  above the maximum, as there are no links that would tell clients the
  actual size.
- `PageKey` names the fields to sort by, and whether all of them are sorted
  in descending order, for example, newest first. It issues the token of the page
  after an item (`token()`) and gets the MongoDB filter for the items after
  a token (`after()`); `sort` is the sort specification for `pymongo`.
- `find_page()` gets a page of a collection, filtered by your query: a
  `TokenPage` with the `items` and the token of the next page (`next_token`),
  which is `None` on the last page.

Parameter names stay with your API: you pass them, so that errors name them.
Pass `None` as the token for the first page; an empty token is invalid, as
no page has one. Some clients send an empty token for the first page (for example,
generated clients with a default of `""`): if your API accepts that, pass
`None if pageToken == "" else pageToken`. Tokens that aren't strings (for example,
from JSON bodies) are invalid too.

```python
from foca import get_collection
from foca.utils.pagination import PageKey, find_page, get_page_size

# Newest first; `_id` decides between pets created at the same time
PETS = PageKey(("created", "_id"), descending=True)


def listPets(user, pageSize=None, pageToken=None):
    size = get_page_size(pageSize, parameter="pageSize", default=50, maximum=500)
    page = find_page(
        get_collection(db="myDb", collection="pets"),
        {"owner": user},
        key=PETS,
        size=size,
        token=pageToken,
        parameter="pageToken",
    )
    response = {"pets": [{"name": pet["name"]} for pet in page.items]}
    if page.next_token is not None:
        response["nextPageToken"] = page.next_token
    return response
```

Choose the sort fields so that their values together are unique, ending with
a unique field such as `_id`, and give every item a value for each of them
that is an `ObjectId`, a `datetime`, an integer of 8 bytes or a string (not
`None`); otherwise, `token()` raises a `ValueError`. Each field must have
values of the same type in all items: MongoDB compares values of one type
only, so pages would skip items of other types. Paths through arrays are
refused, and the values of the last item of a page must fit into a token of
4096 characters (about 3000 bytes of JSON), so don't sort by long strings.
`find_page()` raises a `ValueError` (so the app answers `500`) for a page
that has a next page and whose last item has no valid token. Items without
a sort field sort as `null`, which no comparison of that field in the
filter of a next page matches: in ascending order, they come first among
the items with the same values of the earlier fields (a `500` once one ends
a page with a next page); in descending order, they come last among them
and may be skipped. So sort by values that the app sets itself (for example, times
of creation and identifiers), not by values that users write (such as names),
unless the app checks their type and length when they are written. If you
pass a `projection` to `find_page()`, include the sort fields. An index on
the sort fields, in the same order, helps MongoDB to find the items after a
token.

Errors of the app's own calls raise `ValueError` (see the [API
reference](reference.md) for each): for example, page keys without fields, with a
string or list instead of a tuple of fields, with fields named twice, or
with names that have empty parts or parts starting with `$`; a `default` of
`get_page_size()` larger than its `maximum` (with a `maximum` below 100,
pass a `default` too).

Invalid requests get `400 Bad Request` with the invalid field in the member
`errors` of the [problem details](problems/invalid-request.md), naming the
parameter but not quoting its value:

| Code | Parameter | Meaning |
| --- | --- | --- |
| `invalid-type` | page size | The size is not an integer. |
| `too-small`, `too-large` | page size | The size is less than 1, or more than the maximum. |
| `invalid-format` | page token | The token is not one that the key issued, for example, truncated, changed, or from a key with another number of sort fields. |

Tokens are encoded (URL-safe base64 of JSON), not encrypted or signed:
clients can read the sort values of the last item of a page from its token,
and fabricate tokens with other values, which only start the same list
elsewhere; a token of another key with as many sort fields isn't refused
either. So keep access control in the query, and sort by fields that the
items' readers may see. Tokens don't expire; a token of an item that was
deleted still continues after it.

## Checking and normalizing URLs

Apps that store URLs sent by clients (for example, service URLs, documentation or
contact links, access URLs) should check them before storing them, and
compare base URLs in a normalized form, for example, to detect duplicate
registrations. FOCA does not know which fields of your data hold URLs, so you
name the fields and the schemes each allows (`http`, `https` and `mailto` are
supported). For example, to let deployments restrict service URLs, which
clients send tokens to, to `https`, add an option to your [custom
configuration](configuration/custom.md):

```python
from typing import Literal

from pydantic import BaseModel, Field

from foca import get_config
from foca.utils.urls import (
    HTTP_SCHEMES,
    SUPPORTED_SCHEMES,
    check_url_fields,
    normalize_url,
)


# Field `services` of the custom configuration model
class ServicesConfig(BaseModel):
    url_schemes: list[Literal["http", "https"]] = Field(default=["https"], min_length=1)


def post_service(body: dict) -> str:
    url_schemes = get_config().custom.services.url_schemes
    check_url_fields(
        body,
        fields={
            "url": url_schemes,
            "documentationUrl": HTTP_SCHEMES,
            "contactUrl": SUPPORTED_SCHEMES,
            "organization.url": HTTP_SCHEMES,
        },
    )
    key = normalize_url(body["url"], schemes=url_schemes, name="Service URLs")
    ...
```

* `check_url(url, schemes)` checks a URL as written, so that it can be stored
  as is. It rejects, among others, URLs with whitespace (also leading or
  trailing; strip it first to tolerate it), control or format characters,
  unencoded characters that URLs do not allow (for example, `<` or `|`) or user
  info, and hosts that are not valid domain names or IP addresses, or that
  are longer than DNS allows (253 characters, labels of 63; also checked
  before international names are encoded).
* `check_url_fields(data, fields)` checks the URLs in the given fields of an
  object, as dot-separated paths of keys (for example, `organization.url`). Missing
  fields are not checked.
* `normalize_url(url, schemes)` checks an HTTP(S) URL and returns it
  normalized (for example, lowercase host, no default port or trailing slash).
  Queries and fragments are removed, unless you pass `keep_query=True` or
  `keep_fragment=True`.

See the [API reference](reference.md#utilities) for all rules. Invalid URLs
raise `InvalidURL`, a `ValueError` whose message says why, naming the URLs
as passed via `name` (for example, `URLs in 'contactUrl' need valid email
addresses.`). FOCA's problem handler responds to uncaught `InvalidURL`s with
`400 Bad Request`, without the message; to return it to clients, catch the
exception in your controller. Unsupported schemes raise a plain `ValueError`,
as they are an error of the app, not of the client. For configuration fields
that may also allow `mailto`, use `URLScheme` (`Literal["http", "https",
"mailto"]`) from `foca.utils.urls`.

## Building public URLs

`get_public_url()` builds the URL of a path of the app as clients see it,
for example, for the `Location` header of a created resource, from the
[public URL](configuration/server.md#public-url) of the app
(`server.public_url`):

```python
from foca.utils.urls import get_public_url


def post_pet(body: dict) -> tuple[dict, int, dict[str, str]]:
    pet_id = ...
    return {"id": pet_id}, 201, {"Location": get_public_url(f"/pets/{pet_id}")}
```

With `public_url: https://api.example.org/my-app/`, this returns
`https://api.example.org/my-app/pets/<pet_id>`. The path follows the public
URL and the root path of the app (`current_request().root_path`), both
percent-encoded (for example, `/pets/a b` becomes `/pets/a%20b`). URLs have no
trailing slash, unless they are the root of the host (for example,
`https://api.example.org/`). Slashes in the path separate segments, so do not
allow them in identifiers that are part of public URLs. Call
`get_public_url()` in a request context; it raises a `RuntimeError` if
`public_url` is not set, and an `InvalidURL` (`400 Bad Request`, unless
handled) for paths with dot segments (`.` or `..`, for example, identifiers from
clients), which clients would resolve, for example, to URLs outside of the app.

## Building paths of APIs and resources

`get_api_base_path()` and `get_resource_path()` return paths as used in
[access control policies](access-control.md#checking-other-paths), i.e., as
request paths, not percent-encoded. They work during requests and on startup.
See [checking other paths](access-control.md#checking-other-paths) for
examples.

## Reading the current request

`foca.context.current_request()` returns a read-only snapshot of the request
being handled. It means the same whatever the web framework that FOCA builds
on, so use it rather than `flask.request`, `connexion.request` or
`connexion.context`, which differ or are missing in later versions. Take path,
query and body parameters from the arguments that Connexion passes to
controllers, and claims from
[`current_claims()`](authentication.md#using-token-claims):

```python
from foca.context import current_request


def get_task(id: str) -> dict:
    request = current_request()
    request.method  # "GET"
    request.protocol  # "HTTP/1.1", as the server gives it
    request.path  # "/ga4gh/tes/v1/tasks/123"
    request.root_path  # "/tes", the root path of the app (`SCRIPT_NAME`)
    request.url  # "https://example.org/tes/ga4gh/tes/v1/tasks/123?view=FULL"
    request.query["view"]  # "FULL", as sent; `getlist()` for all values
    request.headers["accept"]  # case-insensitive; `getlist()` for all values
    request.content_length  # `None` if not declared
    request.client_address  # "203.0.113.5"
    request.route  # "/ga4gh/tes/v1/tasks/{id}"
    request.operation_id  # "GetTask", as in the specification
    request.path_params  # {"id": "123"}
    ...
```

`path` is below the root path of the app and not percent-encoded, as in
[access control policies](access-control.md#checking-other-paths); `route`,
`operation_id` and `path_params` are those of
[`match()`](#finding-the-route-of-a-path) for the path and method, or `None`
and empty if no operation serves the request. `operation_id` is the
`operationId` of the specification, or the one the resolver gave if the
specification has none. `query` holds the query parameters as sent, decoded as
by Werkzeug (`+` as space, blank values kept, bytes that aren't UTF-8 left
percent-encoded), with case-sensitive names; it is meant for building URLs,
for example, links to other pages of a list, while controllers take the parameters of
their operation, converted and checked, from their arguments. Its
representation, like that of `headers`, shows names only. The
snapshot doesn't change with the request; take a new one where needed.
Outside requests, for example, on startup or in Celery tasks, `current_request()`
raises a `RuntimeError`.

## Finding the route of a path

`foca.api.routes` knows the routes to the operations of an app's specifications, from
the moment they are registered, so also on startup and outside of requests (with the
Flask app as last argument, or in its context). Use it rather than the routes of the web
framework, which won't be there in later versions:

```python
from foca.api.routes import get_routes, match

found = match("/ga4gh/tes/v1/tasks/123", "GET")
if found is not None:
    found.route.path  # "/ga4gh/tes/v1/tasks/{id}"
    found.route.operation_id  # "GetTask", as in the specification
    found.params  # {"id": "123"}
```

`match()` returns what a request would be routed to, or `None`, for example, if the path would
redirect. Path templates include the base path of the API and exclude the root path of
the app (`SCRIPT_NAME` or ASGI's `root_path`); paths to match are request paths, with the
same parts and not percent-encoded, as in [access control
policies](access-control.md#checking-other-paths). A route's `function` is what the
resolver returned, with FOCA's wrappers: `inspect.unwrap()` gives the controller. Its
`security` holds the effective security requirements, `security_schemes` the schemes of
the specification, by name, and `bearer_info_functions` the functions validating bearer
tokens (`x-bearerInfoFunc`), as resolved when the operation was added. Routes that
aren't operations, for example, of the Swagger UI or added to Flask directly, aren't included.

## Logging requests and responses

Decorate controllers with `log_traffic` to log requests and responses:

```python
import logging

from foca.utils.logging import log_traffic


@log_traffic
def get_pet(pet_id: str) -> dict: ...


@log_traffic(log_request=False, log_level=logging.DEBUG)
def list_pets() -> list[dict]: ...
```

Requests are logged with method, route, protocol and client address, for example,
`Incoming request: "GET /pets/{pet_id} HTTP/1.1" from 127.0.0.1`, and
responses with their type and status code. The route is the path template
of the operation (cf.
[`current_request().route`](#reading-the-current-request)), so that values
of the request, such as path parameters, aren't logged at the level of the
traffic log; requests that no operation serves are logged with
`<unknown route>`. The path of the request (for example, `/pets/1`) is logged at
`DEBUG` only, once per request. Response bodies may contain secrets or
personal data, so they are only logged with `log_response_body=True`. All
logged values are escaped, so that clients cannot forge log records (for example,
with line breaks in paths).

To decide on each request whether to log, for example, from your app's
configuration, use `log_traffic_if()` with a function returning whether to
log; it takes the same options as `log_traffic`. The function is called
without arguments on every request, in the request context, so that
`get_config()` works; for example, with a `log_pet_requests` option in your
[custom configuration](configuration/custom.md):

```python
from foca.config.access import get_config
from foca.utils.logging import log_traffic_if


@log_traffic_if(lambda: get_config().custom.log_pet_requests)
def get_pet(pet_id: str) -> dict: ...
```

Called outside of a request context (for example, in an app context, by a CLI
command), the decorated function runs without logging, and the function
deciding whether to log is not called.

FOCA's own controllers log their traffic unless disabled via
[`service_info.log_traffic`](configuration/service-info.md#serving-the-service-info)
and
[`security.access_control.log_traffic`](access-control.md#configuring-the-api).

To log other values that may be controlled by clients, escape them with
`escape_log_value()`.

## Removing secrets in URLs from messages

URLs in error messages may hold secrets: user info, tokens, or the signature
of a presigned URL, which anyone who reads the message can use until it
expires. Messages of HTTP libraries quote URLs, too (for example, connection
errors of `requests`). Before you log, store or return such a message, pass it
through `redact_urls()`:

```python
import logging

import requests

from foca.utils.misc import redact_urls

logger = logging.getLogger(__name__)

try:
    requests.get(url, timeout=5).raise_for_status()
except requests.RequestException as exc:
    logger.warning("Input not read: %s", redact_urls(str(exc)))
```

```text
Input not read: 403 Client Error: Forbidden for url: https://bucket.example.org/in?<redacted>
```

- URLs lose their user info, whatever their scheme. If a raw `?` or `#` in it
  makes unclear where it ends, all that follows the scheme is removed.
- HTTP(S) and WebSocket URLs lose their queries, with any fragment after them, and so do the
  targets without scheme and host that `requests` and `urllib3` quote
  (`with url: /in?...`).
- Of other URLs (for example, `s3://` ones) and of paths, only the values of
  parameters that sign URLs are removed: `Signature`, `sig`, and `Signature`,
  `Credential` and `Security-Token` with the prefix `X-Amz-` or `X-Goog-`.
- Scheme, host, path and the text around URLs stay, and texts without URLs are
  returned unchanged.

Not recognized are:

- secrets outside of URLs, in their paths, or in fragments of URLs without a
  query (`https://example.org/#access_token=...`);
- secrets other than signatures in the queries of other URLs, also of those
  without scheme (for example, `Invalid URL 'example.org/in?token=...'` of
  `requests`) and of databases (`postgresql://...?password=...`);
- what follows a raw space, double quote or angle bracket in a URL, unless it
  is a signature: percent-encode URLs before you quote them.

FOCA uses the function for the [exceptions](configuration/exceptions.md) it
logs, for descriptions of invalid settings and for the [messages of
plugins](plugins.md#secrets-in-messages).

## Sending requests to untrusted URLs

URLs that come from users or service registries are server-side request
forgery (SSRF) vectors: a request may reach internal hosts, follow a
redirect to them, hang, or read without bounds. `GuardedClient` of
`foca.utils.http` guards against that:

```python
from foca.utils.http import GuardedClient, RequestMaybeSent, RequestNotSent

client = GuardedClient(timeout=10)  # or deadline=<time.monotonic() value>
try:
    response = client.post(f"{url}/tasks", json=task)
except RequestNotSent as exc:  # certainly not received: try elsewhere
    ...
except RequestMaybeSent as exc:  # may have been received: don't retry
    ...
```

- Connections go to public addresses only (`is_public_address()`:
  globally reachable, not multicast, not IPv6 site-local, embedded IPv4
  addresses checked). Each host is resolved once, all its addresses are
  checked, the connection goes to a checked address, and its peer address
  is checked again before sending, so DNS rebinding cannot redirect a
  request to an internal host; `allow_private_addresses=True` turns the
  checks off (for example, for private deployments and tests).
- Redirects are returned, never followed, with their bodies read within the
  same limits as other responses; proxies and `.netrc` files of the
  environment are ignored; only `https` is allowed (unless
  `allow_http=True`), and TLS certificates are always verified (see
  below for other certificate authorities). Cookies
  are not kept, so requests do not share state. Authentication handlers
  with response hooks (for example, `HTTPDigestAuth`) are refused, as they read
  bodies without limit.
- Each request ends by the deadline as a whole (resolving, connecting,
  sending and reading, also from servers that send slowly; connections
  within 10 s at most), and bodies are limited to `max_response_size`
  bytes (16 MiB by default).
- All guarded lookups in a process share one resolver, including plugins'
  `ctx.http`, the backend registry, `check_public_host` and `fetch_json`.
  Gateways set [resolver limits](configuration/plugins.md#host-resolution)
  at startup. From FOCA 0.24.0 on, standalone applications can call
  `foca.utils.http.configure_resolver(threads=64, failure_ttl=0)` before
  making requests. Changing limits while lookups are running raises
  `RuntimeError`.
- When all slots are busy, any caller needing a new lookup gets `ResolverBusy`
  immediately (a `DeadlineExceeded`, reason `resolver_busy`), and a warning
  naming `resolve_threads` is logged, at most once a minute; see [host
  resolution](configuration/plugins.md#host-resolution) for plugins that resolve
  hosts that clients choose. Concurrent requests for the same name share one
  lookup with independent deadlines. A timed-out request leaves its slot
  occupied until the system lookup finishes. Only failed lookups can be cached,
  for the configured number of seconds (zero disables it).
- Errors carry a reason code (`reason`, for example, `dns_error`, `resolver_busy`,
  `deadline_exceeded`, `connect_error`, `tls_error`, `not_public`,
  `invalid_request` (a body that is no JSON), `invalid_header` (also for names,
  values and credentials that can't be encoded), `read_timeout`,
  `connection_lost`), and tell requests that certainly did not reach the
  server, as no byte of them was sent (`RequestNotSent`), from those that
  may have, as sending started (`RequestMaybeSent`). What counts is the
  point at which the error occurs, not its kind: a connection reset or TLS
  error while connecting is `RequestNotSent` (`connect_error`, `tls_error`),
  while waiting for or reading the response `RequestMaybeSent`
  (`connection_lost`). Their messages name URLs without user info, query
  and fragment, with control characters escaped.
- Network-specific NAT64 prefixes (RFC 6052) cannot be told from other
  IPv6 addresses: only the well-known prefix `64:ff9b::/96` is checked for
  embedded IPv4 addresses, so deployments with their own NAT64 prefix
  must block private destinations at the translator.

TLS certificates are verified with the public certificate authorities (of
`certifi`); `REQUESTS_CA_BUNDLE` and other settings of the environment are
ignored. For backends with certificates of a private certificate authority
(for example, a company CA, or a test setup with its own CA), pass that authority
as `ca_bundle`, a file (PEM, one or more certificates) or a directory (with
hashed names, as by `openssl rehash`):

```python
client = GuardedClient(timeout=10, ca_bundle="/etc/ssl/private-ca.pem")
```

Certificates are then verified with the certificate authorities of the
bundle only, not with the public ones; to trust both, put both into one
file. Verification can't be turned off: `False`, `True`, bytes and empty
paths are refused (`TypeError`, `ValueError`), and `ca_bundle` can't be
changed after the client is created. A bundle that doesn't exist, or holds
no certificate, fails each request before it is sent (`RequestNotSent`,
`tls_error`).

`check_public_host(url)` resolves a host and checks all its addresses, for example,
before a discovered URL is stored; `fetch_json(url, timeout)` reads a JSON
document (for example, of a service registry) with status `200` only, verified with
the public certificate authorities or, with `ca_bundle`, with those of a
bundle (as for `GuardedClient`). Registry reads of backend lists take the
bundle from the registry entry's `registry_ca_bundle` (cf. [Backend
lists](plugins.md#backend-lists)). Plugins get a client bound to their
deadline as `ctx.http` (cf. [Gateway plugins](plugins.md#writing-plugins)),
which verifies with the public certificate authorities only, for now.

## Accessing the newest database document

`find_one_latest()` and `find_id_latest()` return the most recently inserted
document of a MongoDB collection (without its `_id`) and its `_id`,
respectively, or `None` if the collection is empty:

```python
from foca import get_collection
from foca.utils.db import find_one_latest

latest = find_one_latest(get_collection(db="myDb", collection="myCollection"))
```

## Access control helpers

Helpers for checking permissions and managing resource-scoped roles in
controllers are described in [Access control](access-control.md).
