"""Miscellaneous utility functions."""

import re
import string
from secrets import choice

from pydantic import ValidationError

# Types of errors of pydantic whose messages quote parts of the input (also
# caught if they quote all of it, see `describe_validation_error()`)
_INPUT_IN_MESSAGE = frozenset(
    {
        "byte_size_unit",
        "bytes_invalid_encoding",
        "import_error",
        "union_tag_invalid",
        "uuid_parsing",
        "zoneinfo_str",
    }
)
# Shorter strings often are in messages by chance, and are hardly secrets
_MIN_QUOTED_INPUT = 4

# Matches references to constants of the `string` module (e.g.,
# `string.digits`), as used in charset expressions that were evaluated by
# previous versions of `generate_id()`
_STRING_EXPRESSION = re.compile(
    r"\bstring\s*\.\s*(?:"
    + "|".join(
        [
            "ascii_letters",
            "ascii_lowercase",
            "ascii_uppercase",
            "digits",
            "hexdigits",
            "octdigits",
            "printable",
            "punctuation",
            "whitespace",
        ]
    )
    + r")\b"
)

REDACTED = "<redacted>"
"""Placeholder for what :py:func:`redact_urls` removes."""

# The patterns of `redact_urls()` scan texts in linear time: each match starts
# at a fixed prefix, and a failed one goes no further than the next prefix

# User info of URLs (also with slashes escaped as in JSON), up to the last `@`
# of the authority; also passwords with raw quotes or angle brackets, unless
# what follows the colon is a port or the host is an IPv6 address. With a raw
# `?` or `#` before the `@`, it isn't clear where a password ends, and whether it
# is one, so the second group has the rest of the URL. Digests of images
# (`docker://image@sha256:...`) follow no user info
_USER_INFO = re.compile(
    r"(\\?/\\?/)(?:[^\s/?#\"<>]*@(?!sha\d{3}:)"
    r"|[^\s/?#:\"<>\[]*:(?!\d+(?:[?#\"'<>,]|$))[^\s/?#]*"
    r"(?:@(?!sha\d{3}:)|([?#][^\s/@]*@[^\s\"<>]*)))",
    re.IGNORECASE,
)
# HTTP(S) and WebSocket URLs, wherever they occur (also with escaped slashes), and
# the targets that urllib3, and so `requests`, quotes in messages of connection
# errors (`... with url: /path?query`): the part up to the query, and the query
# with any fragment. Whitespace, double quotes and angle brackets end a URL;
# single quotes don't, as URLs may contain them. The query is optional, so that
# the search goes on after URLs without one
_HTTP_URL = re.compile(
    r"((?:(?:https?|wss?):\\?/\\?/|with url: )[^\s?\"<>]*)(?:\?([^\s\"<>]+))?",
    re.IGNORECASE,
)
# Punctuation that may follow a URL in a text; not redacted, for readability
_AFTER_URL = "'\\,;:.)]}"
# Parameters that sign URLs, with their values, for the forms of URLs that
# `_HTTP_URL` doesn't match (e.g., other schemes, or none); short names only at
# the start of a parameter, also with separators escaped as in JSON, HTML or URLs
_SIGNATURE = re.compile(
    r"((?:X-(?:Amz|Goog)-(?:Signature|Credential|Security-Token)"
    r"|(?:(?<=[?&])|(?<=\\u0026)|(?<=&amp;)|(?<=%26)|(?<=%3F))(?:Signature|sig))"
    r"(?:=|%3D))[^\s&\"'<>\\]+",
    re.IGNORECASE,
)


def redact_urls(text: str) -> str:
    """Remove secrets in URLs from a text, for example, an error message to be logged.

    URLs are found anywhere in the text. They lose

    - user info, whatever their scheme; if a raw `?` or `#` makes unclear where
      it ends, all that follows the scheme;
    - queries, with any fragment after them, in HTTP(S) and WebSocket URLs and
      in the targets that messages of `urllib3` and `requests` quote (`with
      url: /path?query`);
    - in other forms (for example, `s3://` URLs, or paths), only the values of the
      parameters that sign URLs: `Signature`, `sig`, and `Signature`,
      `Credential` and `Security-Token` with the prefix `X-Amz-` or `X-Goog-`.

    Queries and values are replaced by :py:data:`REDACTED`; scheme, host and
    path, and the text around URLs, stay. Not recognized are secrets outside of
    URLs, in paths, in fragments of URLs without a query, and, other than
    signatures, in queries of other URLs. Raw spaces, double quotes and angle
    brackets end a URL. Takes time linear in the length of the text.

    Args:
        text: Text.

    Returns:
        The text without user info, queries and signatures of URLs; unchanged
        if there are none.

    Examples:
        >>> redact_urls("GET https://example.org/in?X-Amz-Signature=1f2e: 403")
        'GET https://example.org/in?<redacted>: 403'
    """

    def without_user_info(match: re.Match[str]) -> str:
        rest = match[2]
        if rest is None:
            return match[1]
        return f"{match[1]}{REDACTED}{rest[len(rest.rstrip(_AFTER_URL)) :]}"

    def without_query(match: re.Match[str]) -> str:
        query = match[2] or ""
        secret = query.rstrip(_AFTER_URL)
        if not secret:
            return match[0]
        return f"{match[1]}?{REDACTED}{query[len(secret) :]}"

    text = _HTTP_URL.sub(without_query, _USER_INFO.sub(without_user_info, text))
    return _SIGNATURE.sub(rf"\g<1>{REDACTED}", text)


def describe_validation_error(exc: Exception) -> str:
    """Describe an error of validating settings, without the invalid input.

    The message of a :py:class:`pydantic.ValidationError` shows the input
    unless the model sets `hide_input_in_errors`, which models of plugins and
    apps need not do, and a missing field or a mistyped key may sit next to,
    or be, a secret that isn't masked yet. Callers that pass the description
    on should also not chain `exc`, as tracebacks show the messages of
    chained errors.

    Names of keys are shown (for example, of unknown ones), as they tell what to
    correct, and so are messages of validators written for a model, unless
    they contain the input as a whole; URLs in them lose their queries (cf.
    :py:func:`redact_urls`).

    Args:
        exc: Error raised by validating. Others than validation errors (for example,
            bugs of validators) are described by their type only.

    Returns:
        Locations and messages of the errors, for example,
        `api_key: Field required; limit: Input should be a valid integer`.
    """
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    parts = []
    for error in exc.errors(include_url=False, include_context=False):
        value = error["input"]
        quoted = (
            isinstance(value, str)
            and len(value) >= _MIN_QUOTED_INPUT
            and value in error["msg"]
        )
        message = (
            f"invalid value ({error['type']})"
            if quoted or error["type"] in _INPUT_IN_MESSAGE
            else error["msg"]
        )
        location = ".".join(str(part) for part in error["loc"])
        parts.append(f"{location}: {message}" if location else message)
    return redact_urls("; ".join(parts))


def generate_id(
    charset: str = "".join([string.ascii_letters, string.digits]),
    length: int = 6,
) -> str:
    """Generate random string composed of specified character set.

    Characters are drawn with :py:func:`secrets.choice`, i.e., they are not
    predictable from previously generated identifiers. Whether identifiers
    are hard enough to guess for a given purpose still depends on `charset`
    and `length`: the defaults yield about 36 bits of entropy, which is fine
    for collision-resistant resource identifiers, but too little for
    secrets such as tokens.

    Args:
        charset: A string of allowed characters. Duplicate characters are
            ignored.
        length: Length of returned string.

    Returns:
        Random string of specified length and composed of specified character
        set.

    Raises:
        TypeError: Raised if `charset` is not a non-empty string or if
            `length` is not a positive integer.
        ValueError: Raised if `charset` looks like an expression using the
            `string` module (for example, ``string.ascii_uppercase + string.digits``)
            that previous versions evaluated. Pass the characters themselves
            instead (for example, ``ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789``).
    """
    if not isinstance(charset, str) or charset == "":
        raise TypeError(f"Argument to 'charset' is not a non-empty string: {charset}")
    if _STRING_EXPRESSION.search(charset):
        raise ValueError(
            f"Argument to 'charset' looks like an expression: '{charset}'. "
            "Expressions are no longer evaluated; pass a string of the "
            "allowed characters instead."
        )
    if not isinstance(length, int) or isinstance(length, bool) or not length > 0:
        raise TypeError(f"Argument to 'length' is not a positive integer: {length}")
    charset = "".join(sorted(set(charset)))
    return "".join(choice(charset) for __ in range(length))
