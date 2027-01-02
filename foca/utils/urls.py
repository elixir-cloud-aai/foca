"""Check and normalize URLs, for example, of resources stored by an app.

Also builds public URLs of the app (cf. :py:func:`get_public_url`), for example, for
`Location` headers, and the paths of its APIs and resources, as used in access
control policies (cf. :py:func:`get_api_base_path` and
:py:func:`get_resource_path`).

Apps decide which of their fields hold URLs, and which schemes each field
allows (cf. :py:func:`check_url_fields`): FOCA does not know their data.
Supported schemes are `http` and `https`, with a host, and `mailto`, with
email addresses (for example, for contact URLs, as in the GA4GH service info
specification).
"""

import ipaddress
import re
import string
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Literal, NamedTuple, get_args
from urllib.parse import SplitResult, quote, urlsplit, urlunsplit

import idna
from flask import current_app

from foca.context import _get_operation_id, _match_request, current_request

URLScheme = Literal["http", "https", "mailto"]
"""Supported URL schemes, for example, for app configuration models."""

SUPPORTED_SCHEMES: frozenset[str] = frozenset(get_args(URLScheme))
"""Schemes that URLs can be checked for: `http`, `https` and `mailto`."""
HTTP_SCHEMES: frozenset[str] = frozenset({"http", "https"})
"""Schemes of HTTP(S) URLs: `http` and `https`."""

# Default ports of HTTP(S) URLs, removed by normalization
_DEFAULT_PORTS = {"http": 80, "https": 443}
# Categories of characters rejected in URLs (cf. `_check_characters()`):
# control and format characters, surrogates (unpaired; they cannot be
# encoded) and separators
_REJECTED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp", "Zs"})
# Format characters allowed in international host names, where IDNA 2008
# allows them in some contexts (CONTEXTJ): zero width non-joiner and joiner
_JOINERS = frozenset("\u200c\u200d")
_PERCENT_ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
# Percent signs not starting a percent-encoding
_MALFORMED_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
# IPv6 zone identifiers (RFC 6874), after `%25`; unreserved characters only,
# without percent-encodings, as checked by `urlsplit()` of newer Python
# versions (3.11.4 and later)
_ZONE_ID = re.compile(r"[A-Za-z0-9\-._~]+")
# Labels of domain names (letters, digits, hyphens; RFC 1123, section 2.1)
_LDH_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# Registered names (RFC 3986, section 3.2.2), without percent-encodings,
# which would let different spellings of a host (e.g., `ex%61mple.org`)
# and encoded control characters pass
_REG_NAME = re.compile(r"[A-Za-z0-9\-._~!$&'()*+,;=]*")
# Label separators of host names: `.` and the full stops that IDNA (UTS 46)
# maps to it
_LABEL_SEPARATORS = re.compile(r"[.\u3002\uff0e\uff61]")
# Maximum lengths of host names, without a trailing dot, and of their labels
# (RFC 1035, section 2.3.4)
_MAX_HOST_LENGTH = 253
_MAX_LABEL_LENGTH = 63
# Maximum length of hosts before normalization: decomposed characters (NFD)
# take up to 4 code points (e.g., Hangul syllables 3)
_MAX_DECOMPOSED_LENGTH = 4 * (_MAX_HOST_LENGTH + 1)
# Last labels of hosts that WHATWG URL parsers (e.g., browsers) take as
# IPv4 addresses, e.g., `127.1` or `0x7f.0.0.1`
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")
# Unreserved characters (RFC 3986, section 2.3)
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
# ASCII characters allowed in paths, queries and fragments (RFC 3986,
# section 3.3 to 3.5): unreserved characters, sub-delimiters, `:`, `@`, `/`
# and `?`, and `%` of percent-encodings; others (e.g., `<`, `|`, `\`)
# must be percent-encoded
_URI_CHARACTERS = _UNRESERVED | frozenset("!$&'()*+,;=:@/?%")
# Printable ASCII characters, kept when percent-encoding non-ASCII ones
_ASCII_PRINTABLE = "".join(chr(code) for code in range(33, 127))


class InvalidURL(ValueError):
    """A URL is invalid or uses a scheme that is not allowed.

    The message says why, naming the URLs as passed to the check (for example,
    `URLs in 'contactUrl' need valid email addresses.`), so that it can be
    returned to clients. Unless an app maps the exception to other problem
    details (cf. `exceptions.mapping`), FOCA's problem handler responds with
    `400 Bad Request`.

    Attributes:
        code: HTTP status code of responses to requests with invalid URLs.
    """

    code = 400


def check_url(
    url: object,
    schemes: Collection[str] = HTTP_SCHEMES,
    *,
    name: str = "URLs",
) -> None:
    """Check that a URL is valid and uses one of the allowed schemes.

    URLs are checked as written, without normalizing them (cf.
    :py:func:`normalize_url`), so that they can be stored as written:

    * `http` and `https` URLs need a valid host: a domain or registered name
      (international host names, also `xn--` labels, must be valid as per
      IDNA 2008, UTS 46; without percent-encodings), an IPv4 address in
      dotted-decimal form (not, for example, `127.1`), or an IPv6 address in
      brackets (with an optional zone identifier, as per RFC 6874). They
      must not have user info or an invalid port (or `0`).
    * `mailto` URLs (RFC 6068) need comma-separated email addresses, each
      with a local part and a domain name (at least two labels of letters,
      digits and hyphens after IDNA encoding, the last one not only digits,
      at most 253 characters), and must not have an authority (`//`). Addresses
      are not checked as per RFC 5322.
    * URLs must not contain whitespace (also leading or trailing; strip it
      beforehand to tolerate it), control or format characters (for example,
      bidirectional controls, soft hyphens), except zero width (non-)joiners
      in international host names, or malformed percent-encodings:
      `urllib.parse.urlsplit()` would strip some of them, so that a stored
      URL would differ from the one checked. Paths, queries and fragments
      must not contain ASCII characters that URLs only allow
      percent-encoded (RFC 3986; for example, `<`, `|`, `[` or backslashes); non-ASCII
      characters are allowed (RFC 3987).

    Args:
        url: URL.
        schemes: Allowed schemes, lowercase; a subset of `SUPPORTED_SCHEMES`
            (`http`, `https`, `mailto`). Schemes of URLs are compared
            case-insensitively.
        name: Name of the URLs in messages, for example, `Service URLs` or
            `URLs in 'contactUrl'`.

    Raises:
        InvalidURL: The URL is not a string, is invalid, or uses a scheme
            that is not allowed.
        ValueError: `schemes` is empty or has unsupported or uppercase
            schemes (not an `InvalidURL`, as this is an error of the app).
    """
    allowed = _check_schemes(schemes)
    url = _check_string(url, name=name)
    scheme, colon, rest = url.partition(":")
    if colon and scheme.lower() == "mailto" and "mailto" in allowed:
        _check_mailto(url, rest=rest, name=name)
        return
    _split_http_url(url, schemes=allowed, name=name)


def normalize_url(
    url: object,
    schemes: Collection[str] = HTTP_SCHEMES,
    *,
    name: str = "URLs",
    keep_query: bool = False,
    keep_fragment: bool = False,
) -> str:
    """Check an HTTP(S) URL and normalize it, for example, to compare base URLs.

    The URL is checked like by :py:func:`check_url`. Normalization (cf.
    RFC 3986, section 6.2.2) lowercases the scheme and host, encodes
    international host names (IDNA 2008, UTS 46), writes IPv6 addresses in
    canonical form, removes a trailing dot of hosts and default ports (`80`
    for `http`, `443` for `https`), percent-encodes non-ASCII characters
    (UTF-8), decodes percent-encoded unreserved characters, uppercases other
    percent-encodings, and resolves dot segments. Repeated and trailing
    slashes of paths are removed, and so are queries and fragments, unless
    kept, so that spellings of the same base URL (for example, of a service) are
    equal; `http` and `https` URLs differ. Empty queries and fragments
    (for example, `?`) are removed in any case.

    Args:
        url: HTTP(S) URL.
        schemes: Allowed schemes, lowercase; a subset of `HTTP_SCHEMES`
            (for example, `["https"]`).
        name: Name of the URLs in messages, for example, `Service URLs`.
        keep_query: Whether to keep the query, with normalized
            percent-encodings.
        keep_fragment: Whether to keep the fragment, with normalized
            percent-encodings.

    Returns:
        Normalized URL.

    Raises:
        InvalidURL: The URL is not a string, is invalid, or uses a scheme
            that is not allowed (cf. :py:func:`check_url`).
        ValueError: `schemes` is empty or has schemes other than `http` and
            `https` (not an `InvalidURL`, as this is an error of the app).
    """
    allowed = _check_schemes(schemes, supported=HTTP_SCHEMES)
    url = _check_string(url, name=name)
    parts, host = _split_http_url(url, schemes=allowed, name=name)
    scheme = parts.scheme.lower()
    if parts.port is not None and parts.port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{parts.port}"
    return urlunsplit(
        (
            scheme,
            host,
            _normalize_path(parts.path),
            _normalize_percent_encodings(parts.query) if keep_query else "",
            _normalize_percent_encodings(parts.fragment) if keep_fragment else "",
        )
    )


def check_url_fields(
    data: Mapping[str, Any],
    fields: Mapping[str, Collection[str]],
) -> None:
    """Check the URLs in fields of an object, for example, of a request body.

    Args:
        data: Object, for example, a resource.
        fields: Allowed schemes (cf. :py:func:`check_url`) by field, as
            paths of keys separated by dots (for example, `organization.url`).
            Missing fields (also if a parent is missing or not an object)
            are not checked; fields set to `None` are checked, i.e.,
            rejected.

    Raises:
        InvalidURL: The URL in a field is invalid or uses a scheme that is
            not allowed for the field; the message names the field (for example,
            `URLs in 'organization.url' must be strings.`).
        ValueError: The schemes of a field are empty or unsupported (cf.
            :py:func:`check_url`), also if the field is missing.
    """
    for field, schemes in fields.items():
        allowed = _check_schemes(schemes)
        value: object = data
        for key in field.split("."):
            if not isinstance(value, Mapping) or key not in value:
                break
            value = value[key]
        else:
            check_url(value, schemes=allowed, name=f"URLs in '{field}'")


def _check_link(
    url: object,
    schemes: Collection[str] = frozenset({"https"}),
    *,
    name: str = "URLs",
) -> None:
    """Check the target of a link: a URL, or a reference relative to the page.

    Relative references are paths with an optional query and fragment, or
    either alone (e.g., `/privacy`, `docs/index.html` or `#access`). They must
    lead to the host of the page, also as browsers read them, so they must not
    start with `//`, and have the characters of URLs only (e.g., no backslash,
    which browsers take as a slash). What may be read as a scheme (a colon
    before the first `/`, `?` or `#`) is checked as a URL, so that, e.g.,
    `javascript:` is rejected in any spelling.

    Args:
        url: URL or relative reference.
        schemes: Allowed schemes of URLs (cf. :py:func:`check_url`).
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: The URL is not a string, is empty or invalid, or uses a
            scheme that is not allowed.
    """
    url = _check_string(url, name=name)
    if not url:
        raise InvalidURL(f"{name} must not be empty.")
    if ":" in re.split(r"[/?#]", url, maxsplit=1)[0]:
        check_url(url, schemes=schemes, name=name)
        return
    if url.startswith("//"):
        raise InvalidURL(f"{name} must not start with '//'.")
    path, _, fragment = url.partition("#")
    for part in (path, fragment):
        _check_characters(part, name=name)
        _check_uri_characters(part, name=name)
        _check_percent_encodings(part, name=name)


def get_public_url(path: str = "") -> str:
    """Get the public URL of a path of the current app.

    Must be called in a request context. The URL is built from the public URL
    of the app (`server.public_url`, as configured, including any path prefix
    of a reverse proxy), followed by the root path of the app
    (`current_request().root_path`, for example, set via `SCRIPT_NAME`) and `path`,
    both percent-encoded (UTF-8; all characters but unreserved ones and `/`, also
    `%`, so that percent-encodings in `path` are kept literally, for example,
    `%2e%2e` as `%252e%252e`). Slashes separate segments, also repeated ones
    (for example, `a//b`), which are kept, except leading and trailing ones; a slash
    within a segment (for example, of an identifier) cannot be expressed, so do not
    allow slashes in identifiers that are part of public URLs.

    The URL is not built from the request (for example, its `Host` or
    `X-Forwarded-*` headers), as clients control these, unless a proxy sets
    them.

    Args:
        path: Path below the root path of the app (for example,
            `current_request().path`),
            not percent-encoded; empty for the root path of the app. A
            leading slash is optional.

    Returns:
        Public URL, without trailing slash, unless it is the URL of the
        host's root (for example, for an empty path, without path prefix and root
        path).

    Raises:
        RuntimeError: The app has no public URL (`server.public_url`), or
            there is no request context.
        InvalidURL: The root path of the app or `path` has dot segments
            (`.` or `..`), which clients would resolve, for example, to URLs outside
            of the app. As `path` may come from clients (for example, identifiers in
            the request path), FOCA's problem handler responds with `400 Bad
            Request` unless the app handles the exception. Also raised for
            paths with characters that cannot be encoded (unpaired
            surrogates).
    """
    from foca.config.access import get_config  # noqa: PLC0415 (import cycle)

    public_url = get_config().server.public_url
    if public_url is None:
        raise RuntimeError(
            "No public URL of the app configured: set `server.public_url`"
        )
    root = current_request().root_path
    if any(segment in (".", "..") for segment in f"{root}/{path}".split("/")):
        raise InvalidURL("Paths of public URLs must not have dot segments.")
    parts = urlsplit(public_url)
    # The path prefix of `public_url` is normalized, i.e., encoded as it
    # appears in URLs, and is therefore not encoded again
    try:
        segments = (parts.path, quote(root), quote(path))
    except UnicodeEncodeError as exc:
        raise InvalidURL(
            "Paths of public URLs must not contain unpaired surrogates."
        ) from exc
    url_path = "/".join(filter(None, (segment.strip("/") for segment in segments)))
    return urlunsplit((parts.scheme, parts.netloc, f"/{url_path}", "", ""))


class _RegisteredApi(NamedTuple):
    """API registered with an app (cf. :py:func:`_register_api`).

    Attributes:
        base_path: Base path of the API, empty for an API at the root.
        operation_ids: Identifiers of the operations of the API, as in its
            specification.
        paths: Paths of the API, relative to its base path, as in its
            specification; only known for the permissions API.
        is_app_api: Whether the API is one of the app's specifications
            (`api.specs`), rather than one that FOCA adds (the permissions
            API).
        name: Name of the specification in `api.specs`, if it has one.
        specification: Specification, as served; only known for the app's.
        spec_path: Path of the served specification, with the base path;
            `None` if it isn't served or isn't one of the app's.
        ui_path: Path of the Swagger UI, with the base path; `None` if it
            isn't served or isn't that of one of the app's specifications.
    """

    base_path: str
    operation_ids: frozenset[str]
    is_app_api: bool
    paths: tuple[str, ...] = ()
    name: str | None = None
    specification: Any = None
    spec_path: str | None = None
    ui_path: str | None = None


# Key of the app's extensions holding the APIs registered with it
_APIS_EXTENSION = "foca_apis"


def get_operation_id() -> str:
    """Get the identifier of the operation of the current request.

    Returns:
        Identifier of the operation, as in the specification, or as resolved
        if the specification has none (cf.
        :py:attr:`foca.context.RequestSnapshot.operation_id`); empty outside
        of requests and for requests that no operation serves.
    """
    return _get_operation_id()


def _register_api(
    app: Any,
    base_path: str,
    operations: Iterable[dict[str, Any]],
    *,
    is_app_api: bool = True,
    paths: Iterable[str] = (),
    name: str | None = None,
    specification: Any = None,
    spec_path: str | None = None,
    ui_path: str | None = None,
) -> None:
    """Remember an API of an app, for the helpers for paths.

    Args:
        app: Flask app.
        base_path: Base path of the API.
        operations: Operation Objects of the API.
        is_app_api: Whether the API is one of the app's specifications.
        paths: Paths of the API, relative to its base path.
        name: Name of the specification in `api.specs`, if it has one.
        specification: Specification, as served.
        spec_path: Path of the served specification, relative to the base
            path, if it is served.
        ui_path: Path of the Swagger UI, relative to the base path, if it is
            served.
    """
    prefix = base_path.rstrip("/")
    app.extensions.setdefault(_APIS_EXTENSION, []).append(
        _RegisteredApi(
            base_path=prefix,
            operation_ids=frozenset(
                operation["operationId"]
                for operation in operations
                if isinstance(operation.get("operationId"), str)
            ),
            is_app_api=is_app_api,
            paths=tuple(paths),
            name=name,
            specification=specification,
            spec_path=None if spec_path is None else f"{prefix}{spec_path}",
            ui_path=None if ui_path is None else f"{prefix}{ui_path}",
        )
    )


def _get_api_base_paths(app: Any, is_app_api: bool = True) -> list[str]:
    """Get the base paths of the APIs of an app.

    Args:
        app: Flask app.
        is_app_api: Whether to get those of the app's specifications, or those
            that FOCA adds (the permissions API).

    Returns:
        Base paths, in the order of registration.
    """
    return [api.base_path for api in _get_apis(app) if api.is_app_api is is_app_api]


def _get_apis(app: Any) -> list[_RegisteredApi]:
    """Get the APIs registered with an app.

    Args:
        app: Flask app.

    Returns:
        APIs, in the order of registration.
    """
    return app.extensions.get(_APIS_EXTENSION, [])


def get_api_base_path(operation_id: str | None = None) -> str:
    """Get the base path of an API of the current app.

    Works during requests and on startup, when there is no request; must be
    called in an app context. The API is the one with the operation, if
    given (of several with the operation, the one handling the current
    request); otherwise, the API handling the current request, or the only API
    of the app's specifications (`api.specs`).

    Args:
        operation_id: Identifier of an operation of the API, as in its
            specification (`operationId`). Needed if the app has several APIs
            and there is no request handled by one of them.

    Returns:
        Base path, for example, `/ga4gh/registry/v1`, without trailing slash; empty
        for an API at the root, so that paths can be appended.

    Raises:
        LookupError: No API has the operation. Operations in Path Item Objects
            in other files (`$ref`) aren't known.
        RuntimeError: There is no operation and no request handled by an API,
            and the app has no or several APIs, or several APIs have the
            operation and no request is handled by one of them.
    """
    apis = _get_apis(current_app)
    prefix = _get_request_base_path(apis)
    if operation_id is not None:
        base_paths = [
            api.base_path for api in apis if operation_id in api.operation_ids
        ]
        if not base_paths:
            raise LookupError(f"No API of the app has the operation '{operation_id}'")
        if prefix in base_paths:
            return str(prefix)
        if len(set(base_paths)) > 1:
            raise RuntimeError(
                f"Several APIs of the app have the operation '{operation_id}', "
                "and no request is handled by one of them"
            )
        return base_paths[0]
    if prefix is not None and any(api.base_path == prefix for api in apis):
        return prefix
    base_paths = _get_api_base_paths(current_app)
    if not base_paths:
        raise RuntimeError("The app has no API to get the base path of")
    if len(base_paths) > 1:
        raise RuntimeError(
            "The app has several APIs: name an operation of the API to get the "
            "base path of"
        )
    return base_paths[0]


def _get_request_base_path(apis: list[_RegisteredApi]) -> str | None:
    """Get the base path of the API handling the current request.

    Args:
        apis: APIs registered with the current app.

    Returns:
        Base path of the API whose operation serves the current request, as
        recorded with its route, if that API is registered; `None` if there
        is no request, no operation serves it, or its API isn't registered
        (e.g., the endpoint `GET /me`).
    """
    found = _match_request()
    if found is None:
        return None
    base_path = found.route.base_path
    return base_path if any(api.base_path == base_path for api in apis) else None


def get_resource_path(*segments: str, operation_id: str | None = None) -> str:
    """Get the path of a resource of an API of the current app.

    The path as used in access control policies and for roles on resources,
    i.e., as the request path of the resource: not percent-encoded. Works
    during requests and on startup (cf. :py:func:`get_api_base_path`).

    Use the path for roles on resources and to check permissions, where it
    is matched literally. Values of policy rules are patterns (for example, regular
    expressions), so don't add it to policies if segments come from clients,
    as `.*` would match other resources.

    Args:
        *segments: Path segments below the base path of the API, for example,
            `"services", service_id`.
        operation_id: Identifier of an operation of the API (cf.
            :py:func:`get_api_base_path`).

    Returns:
        Path, for example, `/ga4gh/registry/v1/services/abc`.

    Raises:
        LookupError: No API has the operation.
        RuntimeError: The API cannot be determined (cf.
            :py:func:`get_api_base_path`).
        ValueError: No segment is given, or a segment is empty, a dot segment
            (`.` or `..`), has a slash, is `*` or starts with `:` (wildcards of
            policy rules), so that the path would address other resources.
    """
    if not segments or any(
        not segment
        or segment in (".", "..", "*")
        or segment.startswith(":")
        or "/" in segment
        for segment in segments
    ):
        raise ValueError(
            "Resource paths need at least one segment, and each segment must "
            "be non-empty, without slashes, no dot segment and no wildcard of "
            f"policy rules: {segments!r}"
        )
    return "/".join((get_api_base_path(operation_id), *segments))


def _check_schemes(
    schemes: Collection[str], supported: frozenset[str] = SUPPORTED_SCHEMES
) -> frozenset[str]:
    """Check that allowed schemes are supported.

    Args:
        schemes: Allowed schemes.
        supported: Supported schemes.

    Returns:
        Allowed schemes, as a set (e.g., of the items of an iterator).

    Raises:
        ValueError: `schemes` is a string or empty, or has schemes that are
            not in `supported` (e.g., uppercase ones).
    """
    if isinstance(schemes, str):
        raise ValueError(f"Allowed URL schemes must be a collection: {schemes!r}")
    allowed = frozenset(schemes)
    if not allowed:
        raise ValueError("Allowed URL schemes must not be empty")
    unsupported = allowed - supported
    if unsupported:
        raise ValueError(
            f"Unsupported URL schemes: {sorted(unsupported)}; supported schemes: "
            f"{sorted(supported)}"
        )
    return allowed


def _check_string(url: object, name: str) -> str:
    """Check that a URL is a string.

    Args:
        url: URL.
        name: Name of the URLs in messages.

    Returns:
        URL.

    Raises:
        InvalidURL: The URL is not a string.
    """
    if not isinstance(url, str):
        raise InvalidURL(f"{name} must be strings.")
    return url


def _check_mailto(url: str, rest: str, name: str) -> None:
    """Check a `mailto` URL.

    Args:
        url: URL.
        rest: URL after the scheme and colon.
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: The URL is invalid (cf. :py:func:`check_url`).
    """
    _check_characters(url, name=name)
    # without an authority, `urlsplit()` does not raise
    if rest.startswith("//"):
        raise InvalidURL(f"{name} need valid email addresses.")
    parts = urlsplit(url)
    for part in (parts.path, parts.query, parts.fragment):
        _check_uri_characters(part, name=name)
        _check_percent_encodings(part, name=name)
    if not parts.path:
        raise InvalidURL(f"{name} need valid email addresses.")
    _check_addresses(parts.path, name=name)


def _check_characters(
    url: str, name: str, allowed: frozenset[str] = frozenset()
) -> None:
    """Check that a URL has no whitespace, control or format characters.

    Args:
        url: URL, or part of it.
        name: Name of the URLs in messages.
        allowed: Characters allowed although in `_REJECTED_CATEGORIES` (e.g.,
            `_JOINERS` in hosts, which the IDNA check validates).

    Raises:
        InvalidURL: The URL has whitespace, control or format characters,
            other than `allowed` ones.
    """
    if any(
        char not in allowed
        and (char.isspace() or unicodedata.category(char) in _REJECTED_CATEGORIES)
        for char in url
    ):
        raise InvalidURL(
            f"{name} must not contain whitespace, control or format characters."
        )


def _check_uri_characters(text: str, name: str) -> None:
    """Check that a part of a URL has only characters that URLs allow.

    Args:
        text: Path, query or fragment of a URL; non-ASCII characters are
            allowed, as in internationalized URLs (RFC 3987).
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: The text has ASCII characters that must be
            percent-encoded (cf. `_URI_CHARACTERS`).
    """
    if any(char.isascii() and char not in _URI_CHARACTERS for char in text):
        raise InvalidURL(
            f"{name} must not contain characters that URLs do not allow "
            "unencoded (e.g., '<', '|', '\\')."
        )


def _check_a_labels(host: str, message: str) -> None:
    """Check the IDNA A-labels (`xn--` labels) of a host.

    Args:
        host: Host, in ASCII.
        message: Message of the exception.

    Raises:
        InvalidURL: An A-label is not valid as per IDNA 2008 (e.g., `xn--a`).
    """
    for label in host.lower().split("."):
        if label.startswith("xn--"):
            try:
                idna.decode(label)
            except idna.IDNAError as exc:
                raise InvalidURL(message) from exc


def _check_host_length(host: str, message: str) -> None:
    """Check the length of a host name and of its labels, before encoding.

    IDNA encoding takes time quadratic in the length of the host in some
    versions of `idna` (before 3.15, CVE-2026-45409), so long hosts are
    rejected before they are encoded. Labels are separated by `.` and the
    full stops that IDNA maps to it (e.g., U+3002, ideographic full stop);
    as international labels get longer when encoded (`xn--` labels), hosts
    are only rejected if they would be too long anyway, except for labels
    with characters that IDNA ignores (e.g., variation selectors).

    Args:
        host: Host, possibly with international labels, and a trailing dot.
        message: Message of the exception.

    Raises:
        InvalidURL: The host, without a trailing dot, is longer than 253
            characters, or one of its labels is longer than 63.
    """
    # Composed as by IDNA, so that combining marks (e.g., of decomposed
    # accented letters) do not count separately
    # Hosts that are too long even decomposed are rejected before
    # normalization, which takes time quadratic in the length of sequences
    # of combining marks
    if len(host) > _MAX_DECOMPOSED_LENGTH:
        raise InvalidURL(message)
    labels = _LABEL_SEPARATORS.split(unicodedata.normalize("NFC", host))
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    if sum(map(len, labels)) + len(labels) - 1 > _MAX_HOST_LENGTH or any(
        len(label) > _MAX_LABEL_LENGTH for label in labels
    ):
        raise InvalidURL(message)


def _check_percent_encodings(text: str, name: str) -> None:
    """Check that the percent signs in a URL, or part of it, start encodings.

    Args:
        text: URL, or part of it.
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: The text has malformed percent-encodings.
    """
    if _MALFORMED_PERCENT.search(text):
        raise InvalidURL(f"{name} must not contain malformed percent-encodings.")


def _check_addresses(path: str, name: str) -> None:
    """Check the email addresses of a `mailto` URL, minimally.

    Args:
        path: Path of the URL, with comma-separated addresses.
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: An address has no local part, one with `@` (unless
            percent-encoded), or no domain name (cf. `_check_domain()`).
    """
    for address in path.split(","):
        local, _, domain = address.rpartition("@")
        if not local or "@" in local or not domain:
            raise InvalidURL(f"{name} need valid email addresses.")
        _check_domain(domain, name=name)


def _check_domain(domain: str, name: str) -> None:
    """Check the domain of an email address.

    Args:
        domain: Domain.
        name: Name of the URLs in messages.

    Raises:
        InvalidURL: The domain is not a domain name (e.g., an IP address,
            or not valid as per IDNA 2008): after IDNA encoding, it needs at
            least two labels of letters, digits and hyphens (1 to 63
            characters, no leading or trailing hyphen), the last one not
            only digits, and at most 253 characters (also before encoding,
            cf. `_check_host_length()`).
    """
    message = f"{name} need email addresses with a domain name."
    _check_host_length(domain, message=message)
    if not domain.isascii():
        try:
            domain = idna.encode(domain, uts46=True, transitional=False).decode()
        except idna.IDNAError as exc:
            raise InvalidURL(message) from exc
    labels = domain.split(".")
    if (
        len(domain) > 253
        or len(labels) < 2
        or labels[-1].isdigit()
        or not all(_LDH_LABEL.fullmatch(label) for label in labels)
    ):
        raise InvalidURL(message)
    _check_a_labels(domain, message=message)


def _split_http_url(
    url: str, schemes: frozenset[str], name: str
) -> tuple[SplitResult, str]:
    """Split an HTTP(S) URL, checking it.

    Args:
        url: URL.
        schemes: Allowed schemes; only `http` and `https` are accepted.
        name: Name of the URLs in messages.

    Returns:
        Parts of the URL, and its normalized host (cf. `_normalize_host()`).

    Raises:
        InvalidURL: The URL is invalid, has characters rejected by
            `_check_characters()` (joiners only in the host) or
            `_check_uri_characters()`, malformed percent-encodings, no
            scheme or an invalid or no host, a scheme that is not allowed,
            user info, or an invalid port (or `0`).
    """
    _check_characters(url, name=name, allowed=_JOINERS)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise InvalidURL(f"{name} must be valid URLs: {exc}.") from exc
    for part in (parts.path, parts.query, parts.fragment):
        _check_characters(part, name=name)
        _check_uri_characters(part, name=name)
        _check_percent_encodings(part, name=name)
    if parts.scheme and parts.scheme.lower() not in schemes & HTTP_SCHEMES:
        allowed = ", ".join(f"'{scheme}'" for scheme in sorted(schemes))
        raise InvalidURL(f"{name} must use one of these schemes: {allowed}.")
    if not parts.scheme or not parts.hostname:
        raise InvalidURL(f"{name} need a scheme and a host.")
    if parts.username is not None or parts.password is not None:
        raise InvalidURL(f"{name} must not contain user info.")
    if port == 0:
        raise InvalidURL(f"{name} need a valid port.")
    # Without user info, the host is in brackets if the authority starts
    # with one (e.g., an IPv6 address)
    bracketed = parts.netloc.startswith("[")
    return parts, _normalize_host(parts.hostname, bracketed=bracketed, name=name)


def _normalize_host(host: str, bracketed: bool, name: str) -> str:
    """Normalize the host of a URL.

    Args:
        host: Lowercase host, without brackets (cf.
            `urllib.parse.SplitResult.hostname`).
        bracketed: Whether the host is in brackets in the URL.
        name: Name of the URLs in messages.

    Returns:
        Host without a trailing dot; IPv6 addresses in canonical form, in
        brackets; international host names encoded (IDNA 2008, UTS 46).

    Raises:
        InvalidURL: The host is invalid or empty, e.g., an IP literal in
            brackets other than an IPv6 address (e.g., IPvFuture), an IPv6
            address with a `%` not followed by `25` and a zone identifier
            (`_ZONE_ID`, non-empty), a host with percent-encodings or empty
            labels (other than a trailing dot), a host longer than 253
            characters or with labels longer than 63 (cf.
            `_check_host_length()`), or a host whose last label is numeric
            (cf. `_NUMERIC_LABEL`) but that is not an IPv4 address in
            dotted-decimal form.
    """
    if bracketed:
        address, percent, zone = host.partition("%")
        try:
            address = ipaddress.IPv6Address(address).compressed
        except ValueError as exc:
            raise InvalidURL(f"{name} need a valid host: {exc}.") from exc
        if not percent:
            return f"[{address}]"
        if not zone.startswith("25") or not _ZONE_ID.fullmatch(zone[2:]):
            raise InvalidURL(f"{name} need a valid host: '{host}'.")
        return f"[{address}%{zone}]"
    _check_host_length(host, message=f"{name} need a valid host: too long.")
    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True, transitional=False).decode()
        except idna.IDNAError as exc:
            raise InvalidURL(f"{name} need a valid host: {exc}.") from exc
    if not _REG_NAME.fullmatch(host):
        raise InvalidURL(f"{name} need a valid host: '{host}'.")
    _check_a_labels(host, message=f"{name} need a valid host: '{host}'.")
    # One trailing dot (of a fully qualified domain name) is removed; empty
    # labels otherwise (e.g., `a..org`, `.a.org`, `a.org..`) are rejected, as
    # removing them would make different hosts equal
    host = host.removesuffix(".")
    if not host:
        raise InvalidURL(f"{name} need a scheme and a host.")
    if "" in host.split("."):
        raise InvalidURL(f"{name} need a valid host: '{host}'.")
    if _NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1]):
        try:
            return str(ipaddress.IPv4Address(host))
        except ValueError as exc:
            raise InvalidURL(f"{name} need a valid host: {exc}.") from exc
    return host


def _normalize_path(path: str) -> str:
    """Normalize the path of a URL (cf. RFC 3986, section 6.2.2).

    Args:
        path: URL path, without malformed percent-encodings (cf.
            `_split_http_url()`).

    Returns:
        Path with normalized percent-encodings (cf.
        `_normalize_percent_encodings()`), dot segments resolved, and without
        repeated and trailing slashes.
    """
    segments: list[str] = []
    for segment in _normalize_percent_encodings(path).split("/"):
        if segment == "..":
            if segments:
                segments.pop()
        elif segment not in ("", "."):
            segments.append(segment)
    return "".join(f"/{segment}" for segment in segments)


def _normalize_percent_encodings(text: str) -> str:
    """Normalize the percent-encodings of a part of a URL.

    Args:
        text: Part of a URL, without malformed percent-encodings.

    Returns:
        Text with non-ASCII characters percent-encoded (UTF-8), unreserved
        characters decoded, and other percent-encodings in uppercase.
    """
    return _PERCENT_ENCODED.sub(_decode_unreserved, quote(text, safe=_ASCII_PRINTABLE))


def _decode_unreserved(match: re.Match[str]) -> str:
    """Decode a percent-encoded character if it is unreserved.

    Args:
        match: Match of a percent-encoded character (`_PERCENT_ENCODED`).

    Returns:
        The character if it is unreserved, otherwise its percent-encoding in
        uppercase.
    """
    char = chr(int(match.group(1), 16))
    return char if char in _UNRESERVED else match.group(0).upper()
