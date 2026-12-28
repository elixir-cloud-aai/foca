"""Tests for the texts, links and colors of the service page."""

import pytest

from foca.utils.service_page import (
    Block,
    Span,
    format_font_family,
    get_contrast,
    parse_markdown,
)

LINK = "https://example.org/a?b=1&c#d"


@pytest.mark.parametrize(
    ("text", "blocks"),
    [
        ("", []),
        (" \n\n", []),
        ("One\nline", [Block("paragraph", [[Span("One line")]])]),
        (
            "First\n\nSecond",
            [
                Block("paragraph", [[Span("First")]]),
                Block("paragraph", [[Span("Second")]]),
            ],
        ),
        (
            "Intro:\n- one\n  more\n* two\n\nEnd",
            [
                Block("paragraph", [[Span("Intro:")]]),
                Block("list", [[Span("one more")], [Span("two")]]),
                Block("paragraph", [[Span("End")]]),
            ],
        ),
        (
            f"a **b** `c **d**`[e]({LINK})",
            [
                Block(
                    "paragraph",
                    [
                        [
                            Span("a "),
                            Span("b", "strong"),
                            Span(" "),
                            Span("c **d**", "code"),
                            Span("e", "link", LINK),
                        ]
                    ],
                )
            ],
        ),
        # Anything else is text
        (
            "# <b>*x*</b> [y] (z) **",
            [Block("paragraph", [[Span("# <b>*x*</b> [y] (z) **")]])],
        ),
    ],
)
def test_parse_markdown(text: str, blocks: list[Block]) -> None:
    """The supported subset is parsed; anything else is kept as text."""
    assert parse_markdown(text) == blocks


@pytest.mark.parametrize(
    "url",
    [
        "mailto:help@example.org",
        "/help",
        "#top",
        "a/b",
        "https://example.org/Foo_(bar)",
        "/(a)/b(c)d",
    ],
)
def test_parse_markdown_links(url: str) -> None:
    """Links may be relative or to email addresses."""
    assert parse_markdown(f"[x]({url})")[0].lines == [[Span("x", "link", url)]]


@pytest.mark.parametrize(
    "link",
    [
        "[x](javascript:alert(1))",
        "[x](JavaScript:alert)",
        "[x]( javascript:alert)",
        "[x](java\tscript:alert)",
        "[x](data:text/html,x)",
        "[x](http://example.org)",
        "[x](//example.org)",
        '[x](https://example.org "title")',
        "[x]()",
    ],
)
def test_parse_markdown_invalid_link(link: str) -> None:
    """Other targets of links are refused, naming the text."""
    with pytest.raises(ValueError, match="Link targets in 'my_text'"):
        parse_markdown(link, name="'my_text'")


def test_parse_markdown_link_in_parentheses() -> None:
    """A link in parentheses ends before the closing one."""
    assert parse_markdown("([x](/a))")[0].lines == [
        [Span("("), Span("x", "link", "/a"), Span(")")]
    ]


def test_parse_markdown_image() -> None:
    """Images are refused, as they would be loaded from other hosts."""
    with pytest.raises(ValueError, match="'my_text' must not have images"):
        parse_markdown("![x](https://example.org/x.png)", name="'my_text'")


@pytest.mark.parametrize(
    ("families", "formatted"),
    [
        ("system-ui, sans-serif", "system-ui, sans-serif"),
        ("Source Sans 3,serif", '"Source Sans 3", serif'),
        ("'Open Sans', \"Lato\"", '"Open Sans", "Lato"'),
    ],
)
def test_format_font_family(families: str, formatted: str) -> None:
    """Names are quoted, generic families aren't."""
    assert format_font_family(families) == formatted


@pytest.mark.parametrize(
    "families",
    [
        "",
        "Lato,",
        "'Lato",
        '"',
        "Lato; } body { color: red",
        "</style>",
        "url(https://example.org)",
        "La\\to",
        "La\nto",
    ],
)
def test_format_font_family_invalid(families: str) -> None:
    """Names that could end the declaration or the style are refused."""
    with pytest.raises(ValueError, match="Font families must be names"):
        format_font_family(families)


@pytest.mark.parametrize(
    ("color", "other", "contrast"),
    [
        ("#000", "#ffffff", 21),
        ("#FFF", "#000000", 21),
        ("#abc", "#aabbcc", 1),
        # Known values of WCAG contrast checkers
        ("#777777", "#ffffff", 4.48),
        ("#767676", "#ffffff", 4.54),
    ],
)
def test_get_contrast(color: str, other: str, contrast: float) -> None:
    """Contrasts are those of WCAG 2, in any order."""
    assert get_contrast(color, other) == pytest.approx(contrast, abs=0.005)
