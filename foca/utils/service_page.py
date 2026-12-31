"""Texts, links and colors of the service page, without I/O.

Used by the config models of the page (cf.
:py:class:`foca.models.config.ServicePageConfig`) and by the module rendering it
(cf. :py:mod:`foca.api.service_page`).

Longer texts are written in a small subset of Markdown, which is parsed into
plain data that the page's template lays out and escapes, so that no HTML is
ever taken from, or built of, the configuration.
"""

import re
from collections.abc import Iterator
from typing import Literal, NamedTuple

from foca.utils.urls import _check_link

CONTACT_SCHEMES: frozenset[str] = frozenset({"https", "mailto"})
"""Schemes of links to people or organizations."""

GENERIC_FONTS: frozenset[str] = frozenset(
    {
        "cursive",
        "fantasy",
        "monospace",
        "sans-serif",
        "serif",
        "system-ui",
        "ui-monospace",
        "ui-rounded",
        "ui-sans-serif",
        "ui-serif",
    }
)
"""Generic font families of CSS, which must not be quoted."""

# Names of font families; without quotes, backslashes and characters that end
# a string or a declaration
_FONT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]*")

_LIST_ITEM = re.compile(r"[-*][ \t]+(?P<text>.*)")
# Code, bold text and links, whichever starts first; not nested
_INLINE = re.compile(
    r"`(?P<code>[^`]+)`"
    r"|\*\*(?P<strong>[^*]+)\*\*"
    r"|(?P<image>!?)\[(?P<label>[^\[\]]+)\]"
    # With parentheses in pairs, not nested, as in `https://example.org/Foo_(bar)`
    r"\((?P<url>[^()]*(?:\([^()]*\)[^()]*)*)\)"
)


class Span(NamedTuple):
    """Part of a line of text.

    Attributes:
        text: The text, not escaped.
        kind: What it is.
        url: Target of a link, checked; `None` for other kinds.
    """

    text: str
    kind: Literal["text", "code", "strong", "link"] = "text"
    url: str | None = None


class Block(NamedTuple):
    """Paragraph or list.

    Attributes:
        kind: What it is.
        lines: The items of the list, or the one line of the paragraph.
    """

    kind: Literal["paragraph", "list"]
    lines: list[list[Span]]


def parse_markdown(text: str, name: str = "Text") -> list[Block]:
    """Parse text in a small subset of Markdown.

    Supported are paragraphs (separated by blank lines), bulleted lists (`-`
    or `*`), links (`[label](url)`), bold text (`**text**`) and code (between
    backticks), not nested. Anything else, HTML included, is plain text.

    Args:
        text: The text.
        name: Name of the text in messages, for example, `'service_page.footer'`.

    Returns:
        Blocks of the text.

    Raises:
        ValueError: The target of a link is not a relative reference or an
            `https` or `mailto` URL, or the text has an image.
    """
    blocks: list[Block] = []
    for kind, lines in _split_blocks(text):
        blocks.append(
            Block(kind=kind, lines=[list(_parse_line(line, name)) for line in lines])
        )
    return blocks


def _split_blocks(
    text: str,
) -> Iterator[tuple[Literal["paragraph", "list"], list[str]]]:
    """Split text into paragraphs and lists.

    Args:
        text: The text.

    Yields:
        Kind and lines of each block (cf. :py:class:`Block`), with the line
        breaks of the source replaced with spaces.
    """
    kind: Literal["paragraph", "list"] = "paragraph"
    lines: list[str] = []
    for raw_line in [*text.splitlines(), ""]:
        line = raw_line.strip()
        item = _LIST_ITEM.fullmatch(line)
        if lines and (not line or (item and kind == "paragraph")):
            yield kind, lines
            lines = []
        if item:
            kind = "list"
            lines.append(item["text"])
        elif line and lines:
            lines[-1] = f"{lines[-1]} {line}"
        elif line:
            kind = "paragraph"
            lines.append(line)


def _parse_line(line: str, name: str) -> Iterator[Span]:
    """Parse the code, bold text and links of a line.

    Args:
        line: The line.
        name: Name of the text in messages.

    Yields:
        Parts of the line.

    Raises:
        ValueError: The target of a link is refused, or there is an image.
    """
    end = 0
    for found in _INLINE.finditer(line):
        if found.start() > end:
            yield Span(line[end : found.start()])
        end = found.end()
        if found["code"] is not None:
            yield Span(found["code"], "code")
        elif found["strong"] is not None:
            yield Span(found["strong"], "strong")
        elif found["image"]:
            raise ValueError(f"{name} must not have images.")
        else:
            _check_link(
                found["url"], schemes=CONTACT_SCHEMES, name=f"Link targets in {name}"
            )
            yield Span(found["label"], "link", found["url"])
    if end < len(line):
        yield Span(line[end:])


def format_font_family(families: str) -> str:
    """Check a list of font families and format it for CSS.

    Args:
        families: Names of font families, separated by commas, optionally in
            quotes.

    Returns:
        Value of the CSS property `font-family`, with all names but generic
        families (for example, `sans-serif`) in quotes.

    Raises:
        ValueError: A name is empty or has characters other than ASCII
            letters, digits, spaces, hyphens and underscores.
    """
    formatted = []
    for family in families.split(","):
        name = family.strip()
        if len(name) > 1 and name[0] == name[-1] and name[0] in "\"'":
            name = name[1:-1]
        if not _FONT_NAME.fullmatch(name):
            raise ValueError(
                "Font families must be names of letters, digits, spaces, "
                "hyphens and underscores, separated by commas."
            )
        formatted.append(name if name in GENERIC_FONTS else f'"{name}"')
    return ", ".join(formatted)


def get_contrast(color: str, other: str) -> float:
    """Compute the contrast ratio of two colors, as defined by WCAG 2.

    Args:
        color: Color, as `#rgb` or `#rrggbb`.
        other: Other color.

    Returns:
        Ratio, from 1 (same luminance) to 21 (black on white).
    """
    lighter, darker = sorted((_get_luminance(color), _get_luminance(other)))[::-1]
    return (lighter + 0.05) / (darker + 0.05)


def _get_luminance(color: str) -> float:
    """Compute the relative luminance of a color, as defined by WCAG 2.

    Args:
        color: Color, as `#rgb` or `#rrggbb`.

    Returns:
        Luminance, from 0 (black) to 1 (white).
    """
    digits = color.removeprefix("#")
    if len(digits) == 3:
        digits = "".join(2 * digit for digit in digits)
    channels = [int(digits[index : index + 2], 16) / 255 for index in (0, 2, 4)]
    red, green, blue = (
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in channels
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue
