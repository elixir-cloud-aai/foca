"""Tests for miscellaneous utility functions."""

import string
import time
from typing import Annotated, Literal
from uuid import UUID

import pytest
from pydantic import (
    Base64Bytes,
    BaseModel,
    BeforeValidator,
    ByteSize,
    ConfigDict,
    Field,
    ImportString,
    ValidationError,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from foca.utils.misc import (
    REDACTED,
    describe_validation_error,
    generate_id,
    redact_urls,
)


class _Settings(BaseModel):
    """Settings for tests of `describe_validation_error()`.

    Attributes:
        required: Required field.
        limit: Limit.
    """

    model_config = ConfigDict(extra="forbid")

    required: str
    limit: int = 1


class _Refusing(BaseModel):
    """Model with an error that has no location."""

    @model_validator(mode="after")
    def refuse(self) -> "_Refusing":
        """Refuse all values.

        Raises:
            ValueError: Always.
        """
        raise ValueError("refused")


def test_describe_validation_error() -> None:
    """Locations and messages are described, inputs are not."""
    with pytest.raises(ValidationError) as info:
        _Settings.model_validate({"apikey": "s3cr3t", "limit": "s3cr3t"})
    text = describe_validation_error(info.value)
    assert "required: Field required" in text
    assert "apikey: Extra inputs are not permitted" in text
    assert "limit: " in text
    assert "s3cr3t" not in text


class _Kind(BaseModel):
    """A member of a discriminated union.

    Attributes:
        kind: Discriminator.
    """

    kind: Literal["a"]


class _OtherKind(BaseModel):
    """Another member of a discriminated union.

    Attributes:
        kind: Discriminator.
    """

    kind: Literal["b"]


class _Quoting(BaseModel):
    """Model with errors whose messages of pydantic quote the input.

    Attributes:
        union: Discriminated union.
        path: Python path.
        size: Size in bytes.
        uuid: UUID.
        encoded: Encoded bytes.
        number: Number converted by a validator.
    """

    union: Annotated[_Kind | _OtherKind, Field(discriminator="kind")] | None = None
    path: ImportString[object] | None = None
    size: ByteSize | None = None
    uuid: UUID | None = None
    encoded: Base64Bytes | None = None
    number: Annotated[float, BeforeValidator(float)] | None = None


@pytest.mark.parametrize(
    ("data", "location"),
    [
        ({"union": {"kind": "s3cr3t"}}, "union"),
        ({"path": "s3cr3t"}, "path"),
        ({"size": "5 s3cr3t"}, "size"),
        ({"uuid": "s3cr3t"}, "uuid"),
        ({"encoded": "s3cr3t%"}, "encoded"),
        ({"number": "s3cr3t"}, "number"),
    ],
)
def test_describe_validation_error_quoted_input(
    data: dict[str, object], location: str
) -> None:
    """Messages of pydantic that quote the input are not passed on."""
    with pytest.raises(ValidationError) as info:
        _Quoting.model_validate(data)
    text = describe_validation_error(info.value)
    assert text.startswith(f"{location}")
    assert "s3cr3t" not in text


def test_describe_validation_error_time_zone() -> None:
    """Errors of time zones, which older versions of pydantic lack."""
    error = PydanticCustomError("zoneinfo_str", "invalid timezone: s3cr3t")
    details = InitErrorDetails(type=error, loc=("zone",), input=1)
    exc = ValidationError.from_exception_data("Model", [details])
    assert describe_validation_error(exc) == "zone: invalid value (zoneinfo_str)"


def test_describe_validation_error_other_errors() -> None:
    """Other errors are described by their type, as they may show the input."""
    assert describe_validation_error(KeyError("s3cr3t")) == "KeyError"


def test_describe_validation_error_without_location() -> None:
    """Errors of whole models have only their message."""
    with pytest.raises(ValidationError) as info:
        _Refusing.model_validate({})
    assert describe_validation_error(info.value) == "Value error, refused"


class TestGenerateId:
    """Tests for `generate_id()`."""

    def test_default(self) -> None:
        """Use only default arguments."""
        res = generate_id()
        assert isinstance(res, str)
        assert set(res) <= set(string.ascii_letters + string.digits)

    def test_charset_literal_string(self) -> None:
        """Argument to `charset` is non-default literal string."""
        charset = string.digits
        res = generate_id(charset=charset)
        assert set(res) <= set(string.digits)

    def test_charset_literal_string_duplicates(self) -> None:
        """Argument to `charset` is literal string with duplicates."""
        charset = string.digits + string.digits
        res = generate_id(charset=charset)
        assert set(res) <= set(string.digits)

    def test_charset_not_evaluated(self) -> None:
        """Argument to `charset` is used literally, not evaluated."""
        charset = "''.join([])"
        res = generate_id(charset=charset, length=20)
        assert len(res) == 20
        assert set(res) <= set(charset)

    @pytest.mark.parametrize(
        "charset",
        [
            "string.abc",
            "my_string.xyz",
            "substring.digits",
        ],
    )
    def test_charset_literal_with_dot(self, charset: str) -> None:
        """Literal charset resembling attribute access is used literally."""
        res = generate_id(charset=charset, length=20)
        assert len(res) == 20
        assert set(res) <= set(charset)

    def test_charset_digit_string(self) -> None:
        """Argument to `charset` is a string of a single digit."""
        res = generate_id(charset="1", length=3)
        assert res == "111"

    @pytest.mark.parametrize(
        "charset",
        [
            "string.ascii_uppercase + string.digits",
            "string.digits",
            "''.join([string.ascii_letters, string.digits])",
            "string . ascii_uppercase+string .digits",
        ],
    )
    def test_charset_expression(self, charset: str) -> None:
        """Argument to `charset` is a former `string` module expression."""
        with pytest.raises(ValueError, match="no longer evaluated"):
            generate_id(charset=charset)

    def test_charset_empty(self) -> None:
        """Argument to `charset` is an empty string."""
        with pytest.raises(TypeError):
            generate_id(charset="")

    def test_charset_not_string(self) -> None:
        """Argument to `charset` is not a string."""
        with pytest.raises(TypeError):
            generate_id(charset=int)  # type: ignore[arg-type]  # invalid on purpose

    def test_length(self) -> None:
        """Non-default argument to `length`."""
        length = 1
        res = generate_id(length=length)
        assert len(res) == length

    def test_length_not_int(self) -> None:
        """Argument to `length` is not an integer."""
        length = ""
        with pytest.raises(TypeError):
            generate_id(length=length)  # type: ignore[arg-type]  # invalid on purpose

    def test_length_bool(self) -> None:
        """Argument to `length` is a boolean."""
        with pytest.raises(TypeError):
            generate_id(length=True)

    def test_length_not_positive(self) -> None:
        """Argument to `length` is not a positive integer."""
        length = -1
        with pytest.raises(TypeError):
            generate_id(length=length)


def test_describe_validation_error_redacts_urls() -> None:
    """URLs that validators quote lose their queries."""

    def refuse(value: str) -> str:
        raise ValueError("not readable: https://h.example.org/o?sig=s3cr3t")

    class Refusing(BaseModel):
        url: Annotated[str, BeforeValidator(refuse)]

    with pytest.raises(ValidationError) as info:
        Refusing(url="input")
    assert describe_validation_error(info.value) == (
        f"url: Value error, not readable: https://h.example.org/o?{REDACTED}"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # nothing to redact
        ("", ""),
        ("no URL here", "no URL here"),
        ("What? a@b.example.org, 1 // 2", "What? a@b.example.org, 1 // 2"),
        ("https://h.example.org:8080/a/b#c", "https://h.example.org:8080/a/b#c"),
        ("Is it https://h.example.org/o?", "Is it https://h.example.org/o?"),
        ("(see https://h.example.org/o?).", "(see https://h.example.org/o?)."),
        # queries, with any fragment
        ("https://h.example.org/o?a=1", f"https://h.example.org/o?{REDACTED}"),
        ("HTTP://h.example.org?a=1 x", f"HTTP://h.example.org?{REDACTED} x"),
        ("https://h.example.org/o?a=1#b c", f"https://h.example.org/o?{REDACTED} c"),
        ("https://h.example.org/o#a?b=1", f"https://h.example.org/o#a?{REDACTED}"),
        (
            "http://h1.example.org/?a=1\nhttp://h2.example.org/?b=2",
            f"http://h1.example.org/?{REDACTED}\nhttp://h2.example.org/?{REDACTED}",
        ),
        # the text around URLs is kept
        (
            "GET https://h.example.org/o?a=1: 403",
            f"GET https://h.example.org/o?{REDACTED}: 403",
        ),
        (
            "Not allowed: 'https://h.example.org/o?a=1'.",
            f"Not allowed: 'https://h.example.org/o?{REDACTED}'.",
        ),
        (
            '<a href="https://h.example.org/o?a=1">',
            f'<a href="https://h.example.org/o?{REDACTED}">',
        ),
        (
            "{'url': 'https://h.example.org/o?a=1', 'n': 1}",
            f"{{'url': 'https://h.example.org/o?{REDACTED}', 'n': 1}}",
        ),
        (
            r'"{\"url\": \"https://h.example.org/o?a=1\"}"',
            rf'"{{\"url\": \"https://h.example.org/o?{REDACTED}\"}}"',
        ),
        # quotes in URLs
        (
            "https://h.example.org/o'b?name=o'b&sig=1 x",
            f"https://h.example.org/o'b?{REDACTED} x",
        ),
        # directly after other text, and in other URLs
        ("\x1b[31mhttps://h/o?a=1", f"\x1b[31mhttps://h/o?{REDACTED}"),
        ("s3://b/k?u=https://h/o?a=1", f"s3://b/k?u=https://h/o?{REDACTED}"),
        # escaped slashes
        (r"https:\/\/h\/o?token=1", rf"https:\/\/h\/o?{REDACTED}"),
        ("wss://h/o?token=1", f"wss://h/o?{REDACTED}"),
        # targets without scheme and host, as urllib3 quotes them
        (
            "Max retries exceeded with url: /b/in?token=1 (Caused by X)",
            f"Max retries exceeded with url: /b/in?{REDACTED} (Caused by X)",
        ),
        # user info
        ("https://u:pw@h.example.org/o", "https://h.example.org/o"),
        ("https://token@h.example.org/o", "https://h.example.org/o"),
        ("ftp://u:p@w@h.example.org/o", "ftp://h.example.org/o"),
        # a raw `?` or `#` before an `@`: user info can't be told from the query
        ("mongodb://u:p#w?x@h/db: no", f"mongodb://{REDACTED}: no"),
        ("https://u:p?w@x@h/o", f"https://{REDACTED}"),
        ("https://h/a//b:c?u=a@b&token=1", f"https://h/a//{REDACTED}"),
        ("https://h:?u=a@b&token=1", f"https://{REDACTED}"),
        ("https://u:p'w@h.example.org/o", "https://h.example.org/o"),
        ("//u:pw@h.example.org/o", "//h.example.org/o"),
        ("https://u:pw@h.example.org?a=b@c", f"https://h.example.org?{REDACTED}"),
        ('https://u:p"w@h.example.org/o', "https://h.example.org/o"),
        (
            r'{"u":"https:\/\/u:pw@h\/o","m":"a@b"}',
            r'{"u":"https:\/\/h\/o","m":"a@b"}',
        ),
        ("https://u:p?w@h?u=a@b&token=1", f"https://{REDACTED}"),
        ("https://[::1]:80?u=a@b&token=1", f"https://[::1]:80?{REDACTED}"),
        # an `@` after the host, and digests of images, are no user info
        ("https://h.example.org?a=b@c.d", f"https://h.example.org?{REDACTED}"),
        ("https://h.example.org:80?a=b@c", f"https://h.example.org:80?{REDACTED}"),
        ("https://h.example.org/@me", "https://h.example.org/@me"),
        (
            '{"url":"https://h.example.org:80","mail":"a@b"}',
            '{"url":"https://h.example.org:80","mail":"a@b"}',
        ),
        ("docker://image@sha256:abc", "docker://image@sha256:abc"),
        ("docker://u:pw@image@sha256:abc", "docker://image@sha256:abc"),
        # signatures in other forms of URLs, whose other queries are kept
        ("s3://b/k?versionId=1", "s3://b/k?versionId=1"),
        (
            "s3://b/k?v=1&X-Amz-Signature=ab%2B&X-Amz-Date=2",
            f"s3://b/k?v=1&X-Amz-Signature={REDACTED}&X-Amz-Date=2",
        ),
        (
            "/o?x-goog-credential=a%2Fb&X-Goog-Signature=1f",
            f"/o?x-goog-credential={REDACTED}&X-Goog-Signature={REDACTED}",
        ),
        (
            "Invalid URL 'h/o?X-Amz-Security-Token=ab': No scheme",
            f"Invalid URL 'h/o?X-Amz-Security-Token={REDACTED}': No scheme",
        ),
        ("/o?se=1&sig=a%2Bb%3D", f"/o?se=1&sig={REDACTED}"),
        ("/o?Expires=1&Signature=ab", f"/o?Expires=1&Signature={REDACTED}"),
        (r"/o?a=1\u0026sig=ab\u0026b=2", rf"/o?a=1\u0026sig={REDACTED}\u0026b=2"),
        ("/o?a=1&amp;sig=ab&amp;b=2", f"/o?a=1&amp;sig={REDACTED}&amp;b=2"),
        (
            "u=s3%3A%2F%2Fb%2Fk%3FX-Amz-Signature%3Dab%26sig%3Dcd",
            f"u=s3%3A%2F%2Fb%2Fk%3FX-Amz-Signature%3D{REDACTED}",
        ),
        ("/o%3Fsig%3Dcd", f"/o%3Fsig%3D{REDACTED}"),
        # no parameters of URLs
        ("killed by signal, sig=9", "killed by signal, sig=9"),
        ("s3://b/run/sig=1/x.txt", "s3://b/run/sig=1/x.txt"),
    ],
)
def test_redact_urls(text: str, expected: str) -> None:
    """Queries, user info and signatures go, the rest stays; also if repeated."""
    assert redact_urls(text) == expected
    assert redact_urls(expected) == expected


@pytest.mark.parametrize(
    "unit",
    [
        "a",
        "/",
        "@",
        "?",
        "'",
        "://",
        "//a:",
        "//a:1",
        "//a:b?c",
        "@?",
        "\\/",
        "//a@sha256:",
        "a:@",
        "https:",
        "https://",
        "https://h",
        "https://h/?'",
        "https://u:p@h/?a=1,",
        "with url: ",
        "with url: /?",
        "&sig=",
        "&sig",
        "X-Amz-",
        "%26",
    ],
)
@pytest.mark.parametrize("prefix", ["", "//", "//a:", "https://h?"])
def test_redact_urls_linear(prefix: str, unit: str) -> None:
    """Long messages are redacted in linear time.

    Quadratic time would take minutes for messages of this length.
    """
    text = prefix + unit * (400_000 // len(unit)) + "\n"
    started = time.monotonic()
    redact_urls(text)
    assert time.monotonic() - started < 5
