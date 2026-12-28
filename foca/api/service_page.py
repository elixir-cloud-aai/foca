"""Serve a static page that describes the service to people.

For apps without a frontend, whose address is otherwise a `404` in the browser.
The page is rendered once, on startup, from config section `service_page` (cf.
:py:class:`foca.models.config.ServicePageConfig`), and served to anyone, so it
only shows what is configured for it or served without authentication anyway:
values of the service info, and links to the specifications and Swagger UIs.

It needs no scripts, and loads nothing but the images that are configured; its
Content Security Policy refuses everything else.
"""

import logging
from base64 import b64encode
from collections.abc import Mapping
from hashlib import sha256
from importlib.resources import files
from typing import Any, NamedTuple
from urllib.parse import quote, urlsplit

from jinja2 import Environment, StrictUndefined

from foca.api.routes import Route, _is_served
from foca.api.service_info import _get_controller_routes, get_service_info
from foca.config.access import _get_app_config
from foca.models.config import (
    ServicePageColorsConfig,
    ServicePageConfig,
    ServicePageThemeConfig,
)
from foca.security.access_control.enforcement import _requires_authentication
from foca.utils.service_page import CONTACT_SCHEMES, get_contrast, parse_markdown
from foca.utils.urls import InvalidURL, _check_link, _get_apis

__all__ = ["register_service_page"]

logger = logging.getLogger(__name__)

# Name of the route of the page
_ENDPOINT = "foca_service_page"

# Modules whose decorators refuse no anonymous requests: validation, rejection of
# invalid tokens, and logging; and the module of the controller itself
_OPEN_MODULES = {
    "foca.api.service_info",
    "foca.api.validation",
    "foca.security.auth",
    "foca.utils.logging",
}

# Minimum contrast of text (WCAG 2, level AA, success criterion 1.4.3)
_MIN_CONTRAST = 4.5


class _Link(NamedTuple):
    """Link of the page.

    Attributes:
        label: Text of the link.
        url: Target of the link, checked.
    """

    label: str
    url: str


class _ApiLinks(NamedTuple):
    """Links to an API's documentation.

    Attributes:
        title: Title of the API.
        links: Links to the Swagger UI and the specification, as served.
    """

    title: str
    links: list[_Link]


def register_service_page(app: Any, config: ServicePageConfig) -> None:
    """Render the service page and add its route to an app.

    Args:
        app: Flask app, with everything else that it serves registered.
        config: Configuration of the page.

    Raises:
        ValueError: The app serves the path of the page already, or the page
            has no title: none is configured, and FOCA doesn't serve service
            info to anyone.
        foca.api.service_info.InvalidServiceInfo: The service info is invalid.
    """
    if _is_served(app, config.path):
        raise ValueError(
            f"'service_page.path' is taken by another route: '{config.path}'; set "
            "another path, or disable the page ('service_page.enabled')"
        )
    _warn_contrasts(config.theme)
    style = _build_style(config.theme)
    page = _render(app, config, style)
    headers = {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": _build_csp(config, style),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        # For browsers without support for `frame-ancestors`
        "X-Frame-Options": "DENY",
    }

    def _serve_page() -> tuple[str, int, dict[str, str]]:
        """Serve the page.

        Returns:
            Page, status code and headers.
        """
        return page, 200, headers

    # Without an own answer to `OPTIONS`, so that it takes no requests from
    # operations whose path templates match the page's path
    app.add_url_rule(
        config.path,
        endpoint=_ENDPOINT,
        view_func=_serve_page,
        methods=["GET"],
        provide_automatic_options=False,
    )
    logger.info("Service page served at '%s'.", config.path)


def _render(app: Any, config: ServicePageConfig, style: str) -> str:
    """Render the page.

    Args:
        app: Flask app.
        config: Configuration of the page.
        style: Style sheet.

    Returns:
        HTML document.

    Raises:
        ValueError: The page has no title.
    """
    info = _get_public_service_info(app)
    title = config.title or info.get("name")
    if title is None:
        raise ValueError(
            "The service page needs a title: set 'service_page.title' (the name "
            "in 'service_info' is only used if the app serves the service info "
            "with FOCA's controller, undecorated and without authentication)"
        )
    links = {
        "Documentation": config.documentation_url
        or _get_info_url(info, "documentationUrl"),
        "Source code": config.source_code_url,
        "Contact": config.contact_url or _get_info_url(info, "contactUrl"),
    }
    legal = {
        "Privacy policy": config.privacy_policy_url,
        "Terms of use": config.terms_url,
        "Imprint": config.imprint_url,
        "Accessibility": config.accessibility_url,
    }
    organization = info.get("organization", {})
    package = files("foca.api")
    template = Environment(
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    ).from_string(package.joinpath("service_page.html").read_text(encoding="utf-8"))
    return template.render(
        style=style,
        title=title,
        description=config.description or info.get("description"),
        operation=parse_markdown(config.operation or ""),
        links=[
            *_get_links(links),
            *(_Link(link.label, link.url) for link in config.extra_links),
        ],
        apis=_get_api_links(app, config.path),
        organization=organization.get("name"),
        organization_url=_get_info_url(organization, "url", "organization.url"),
        legal=_get_links(legal),
        footer=parse_markdown(config.footer or ""),
        logo_url=config.logo_url,
        logo_url_dark=config.logo_url_dark,
        favicon_url=config.favicon_url,
    )


def _get_links(urls: Mapping[str, str | None]) -> list[_Link]:
    """Get the links that are set.

    Args:
        urls: Targets by label.

    Returns:
        Links whose target isn't `None`.
    """
    return [_Link(label, url) for label, url in urls.items() if url is not None]


def _get_public_service_info(app: Any) -> dict[str, Any]:
    """Get the service info of an app, if anyone can get it from the app.

    Args:
        app: Flask app.

    Returns:
        Service info; empty if the app doesn't serve it with
        :py:func:`foca.api.service_info.getServiceInfo`, or may refuse
        anonymous callers, as the page would then publish it.

    Raises:
        foca.api.service_info.InvalidServiceInfo: The service info is invalid.
    """
    if any(_is_public(route) for route in _get_controller_routes(app)):
        with app.app_context():
            return get_service_info()
    if _get_app_config(app).service_info is not None:
        logger.info(
            "The service page doesn't use the service info, as the app doesn't "
            "serve that with FOCA's controller, undecorated and without "
            "authentication."
        )
    return {}


def _is_public(route: Route) -> bool:
    """Check whether a route surely serves anonymous callers.

    Args:
        route: Route of the app.

    Returns:
        Whether the operation needs no authentication, and its function has no
        decorators but those of FOCA that refuse no anonymous requests. Any
        other one could refuse them, e.g.,
        :py:func:`foca.security.access_control.enforcement.enforce_access_control`
        or one of the app.
    """
    function: Any = route.function
    while function is not None:
        # Not `__module__`, which `functools.wraps()` copies
        module = getattr(function, "__globals__", {}).get("__name__")
        if module not in _OPEN_MODULES:
            return False
        function = getattr(function, "__wrapped__", None)
    return not _requires_authentication(route.security)


def _get_info_url(
    info: Mapping[str, Any], field: str, name: str | None = None
) -> str | None:
    """Get a URL of the service info for a link.

    Args:
        info: Service info, or an object in it.
        field: Name of the field with the URL.
        name: Name of the field in messages, if it differs.

    Returns:
        The URL; `None` if there is none, or if it is not one that the page
        may link to: the service info allows any URI, also, e.g., `http` and
        `javascript` ones, which a warning is logged for.
    """
    url = info.get(field)
    if url is None:
        return None
    name = name or field
    try:
        _check_link(url, schemes=CONTACT_SCHEMES, name=f"URLs in '{name}'")
    except InvalidURL as exc:
        logger.warning(
            "The service page doesn't link to '%s' of the service info: %s", name, exc
        )
        return None
    return str(url)


def _get_api_links(app: Any, page_path: str) -> list[_ApiLinks]:
    """Get the links to the Swagger UIs and specifications that an app serves.

    Only those of the app's own specifications (`api.specs`), not of the API
    for managing permissions, which is for admins.

    Args:
        app: Flask app.
        page_path: Path of the page.

    Returns:
        Links of each API that has any.
    """
    apis = []
    for api in _get_apis(app):
        links = _get_links(
            {
                label: None if path is None else _get_relative_url(page_path, path)
                for label, path in (
                    ("Swagger UI", api.ui_path),
                    ("OpenAPI specification", api.spec_path),
                )
            }
        )
        if api.is_app_api and links:
            apis.append(_ApiLinks(api.specification["info"]["title"], links))
    return apis


def _get_relative_url(page_path: str, path: str) -> str:
    """Get the URL of a path of the app, relative to the page.

    Relative, so that it holds under any path prefix, also one that a proxy
    removes, which the app doesn't know.

    Args:
        page_path: Path of the page.
        path: Path, not percent-encoded.

    Returns:
        Relative reference, starting with `./` or `../`.
    """
    depth = page_path.count("/") - 1
    return ("../" * depth or "./") + quote(path.lstrip("/"))


def _build_style(theme: ServicePageThemeConfig) -> str:
    """Build the style sheet of the page.

    Args:
        theme: Colors and font, whose validation allows no characters with a
            meaning in HTML, or that end a declaration in CSS.

    Returns:
        Style sheet.
    """
    static = files("foca.api").joinpath("service_page.css").read_text(encoding="utf-8")
    return (
        f":root {{ {_build_colors(theme.light)} --font: {theme.font_family}; }}\n"
        "@media (prefers-color-scheme: dark) "
        f"{{ :root {{ {_build_colors(theme.dark)} }} }}\n"
        f"{static}"
    )


def _build_colors(colors: ServicePageColorsConfig) -> str:
    """Build the CSS custom properties of the colors of a mode.

    Args:
        colors: Colors.

    Returns:
        Declarations.
    """
    return " ".join(
        f"--{name}: {value};" for name, value in colors.model_dump().items()
    )


def _build_csp(config: ServicePageConfig, style: str) -> str:
    """Build the Content Security Policy of the page.

    Args:
        config: Configuration of the page.
        style: Style sheet, exactly as in the page.

    Returns:
        Policy that allows the style sheet, by its hash, and images from the
        hosts of the configured ones only.
    """
    digest = b64encode(sha256(style.encode()).digest()).decode()
    directives = [
        "default-src 'none'",
        f"style-src 'sha256-{digest}'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    sources = set()
    for url in (config.logo_url, config.logo_url_dark, config.favicon_url):
        if url is not None:
            host = urlsplit(url).netloc
            sources.add(f"https://{host}" if host else "'self'")
    if sources:
        directives.append(f"img-src {' '.join(sorted(sources))}")
    return "; ".join(directives)


def _warn_contrasts(theme: ServicePageThemeConfig) -> None:
    """Warn of colors that are hard to read on the background.

    Args:
        theme: Theme of the page.
    """
    for mode, colors in (("light", theme.light), ("dark", theme.dark)):
        for name in ("text", "primary", "muted"):
            contrast = get_contrast(getattr(colors, name), colors.background)
            if contrast < _MIN_CONTRAST:
                logger.warning(
                    "'service_page.theme.%s.%s' has a contrast of %.1f:1 to the "
                    "background, less than the %s:1 that text needs to be "
                    "readable (WCAG 2, level AA).",
                    mode,
                    name,
                    contrast,
                    _MIN_CONTRAST,
                )
