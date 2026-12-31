"""Routes of an app, from the operations of its API specifications.

The table holds what FOCA and apps need to know about the routes of an app,
without asking the web framework: it is filled while specifications are
registered, so it is complete before the first request, whenever the framework
builds its own routes.

Paths have one meaning throughout: path templates include the base path of the
API and exclude the root path of the app (`SCRIPT_NAME` or ASGI's `root_path`),
and paths to match are request paths, i.e., with the same parts and not
percent-encoded. It is what access control policies and the ownership of
resources are keyed by, cf. :py:func:`foca.utils.urls.get_resource_path`.

Connexion 2 is only known to :py:func:`_install_route_table`.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, NamedTuple, cast
from weakref import ref

from connexion.apis.flask_api import FlaskApi
from connexion.apis.flask_utils import flaskify_path
from connexion.apps.flask_app import FlaskApp, IntegerConverter, NumberConverter
from connexion.utils import get_function_from_name
from flask import current_app
from werkzeug.exceptions import HTTPException
from werkzeug.routing import Map, Rule
from werkzeug.routing.exceptions import RoutingException

# Key of the app's extensions holding its routes
_ROUTES_EXTENSION = "foca_routes"

_EXTENSION_PREFIX = "x-foca-"


@dataclass(frozen=True, eq=False)
class Route:
    """Route to an operation of an API specification.

    Attributes:
        method: HTTP method, in upper case.
        path: Path template, as in the specification, with the base path of
            the API, for example, `/ga4gh/tes/v1/tasks/{id}`.
        rule: Path template as routed, for example, `/ga4gh/tes/v1/tasks/<id>`.
        operation_id: Identifier of the operation, as in the specification
            (`operationId`), or as resolved if the specification has none
            (for example, with Connexion's `RestyResolver`).
        security: Effective security requirements of the operation.
        extensions: Fields of the operation starting with `x-foca-`.
        function: Function that the operation's resolver returned, with the
            wrappers of FOCA's resolvers, for example, for enforcing access control;
            use `inspect.unwrap()` for the controller.
        base_path: Base path of the API that the operation belongs to,
            without trailing slash; empty for an API at the root.
        security_schemes: Security schemes of the API specification, by
            name, as named in `security` (`components.securitySchemes` of
            OpenAPI 3, `securityDefinitions` of Swagger 2).
        bearer_info_functions: Functions validating the bearer tokens of
            the security schemes named in `security`, by name of the scheme,
            for the schemes that name one (`x-bearerInfoFunc`): resolved when
            the operation was added, as Connexion resolves them, so that they
            are the ones Connexion calls, also if the named function was
            replaced while the API was added (for example, in tests).
        endpoint: Name of the framework's route to the operation (Flask's
            endpoint, with Connexion 2), to tell whether a request reaches
            the operation rather than another route with the same rule; for
            FOCA only. `None` if unknown, for example, for routes built in tests.
    """

    method: str
    path: str
    rule: str
    operation_id: str | None
    security: list[dict[str, Any]] | None
    extensions: Mapping[str, Any]
    function: Callable[..., Any]
    base_path: str = ""
    security_schemes: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    bearer_info_functions: Mapping[str, Callable[..., Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    endpoint: str | None = None


class RouteMatch(NamedTuple):
    """Route found for a path and method.

    Attributes:
        route: The route.
        params: Values of its path parameters, as passed to controllers, i.e.,
            decoded and converted to the parameters' types, under the names
            of the route's `rule`.
    """

    route: Route
    params: dict[str, Any]


@dataclass
class _RouteTable:
    """Routes of an app.

    Attributes:
        routes: Routes, in the order of registration.
        rules: Rules of the routes, matching paths like those of the framework.
    """

    routes: list[Route] = field(default_factory=list)
    rules: Map = field(
        default_factory=lambda: Map(
            converters={"float": NumberConverter, "int": IntegerConverter}
        )
    )

    def add(self, route: Route) -> None:
        """Add a route.

        Args:
            route: The route. Like Flask's, its rule also answers `OPTIONS` by
                itself, unless the operation is one, so that the order of the
                rules for a path counts in the same way.
        """
        self.routes.append(route)
        self.rules.add(
            Rule(
                route.rule,
                endpoint=route,
                methods={route.method, "OPTIONS"},
            )
        )


def _add_route(app: Any, route: Route) -> None:
    """Add a route to the table of an app.

    Args:
        app: Flask app.
        route: The route.
    """
    app.extensions.setdefault(_ROUTES_EXTENSION, _RouteTable()).add(route)


def _resolve_bearer_info_functions(
    security: list[dict[str, Any]] | None,
    schemes: Mapping[str, Any],
) -> Mapping[str, Callable[..., Any]]:
    """Resolve the functions validating bearer tokens of security schemes.

    Args:
        security: Security requirements of an operation; only the schemes
            they name are resolved, as by Connexion.
        schemes: Security schemes, by name.

    Returns:
        Functions named in `x-bearerInfoFunc`, by name of the scheme, as
        Connexion resolves them; schemes whose function can't be resolved
        are left out, as Connexion refuses them when the API is added.
    """
    functions: dict[str, Callable[..., Any]] = {}
    names = {name for alternative in security or [] for name in alternative}
    for name in sorted(names):
        scheme = schemes.get(name)
        function = scheme.get("x-bearerInfoFunc") if isinstance(scheme, dict) else None
        if not isinstance(function, str):
            continue
        try:
            functions[name] = get_function_from_name(function)
        except (ImportError, AttributeError, ValueError):
            continue
    return MappingProxyType(functions)


class _RecordingMarker:
    """Marks the API classes that record their operations."""


def _install_route_table(cnx_app: Any) -> None:
    """Make a Connexion 2 app record the operations of its APIs as routes.

    Args:
        cnx_app: Connexion app; this covers all calls of its `add_api()`, also
            by apps. Nothing is done if it is installed already, or for other
            objects, e.g., stand-ins in tests.
    """
    if not isinstance(cnx_app, FlaskApp) or issubclass(
        cnx_app.api_cls, _RecordingMarker
    ):
        return
    # Weakly, as the class lives as long as any API of the app, e.g., in log
    # records, and must not keep the app alive
    flask_app_ref = ref(cnx_app.app)

    class _RecordingApi(cnx_app.api_cls, _RecordingMarker):
        """API recording its operations in the route table of the app."""

        def _add_operation_internal(
            self, method: str, path: str, operation: Any
        ) -> None:
            """Add an operation to the API and the route table.

            Args:
                method: HTTP method.
                path: Path template, relative to the base path of the API.
                operation: Connexion operation.
            """
            # Connexion's name of the operation's Flask route, as it adds it
            endpoints: list[str] = []
            add_url_rule = self.blueprint.add_url_rule

            def _add_url_rule(
                rule: str, endpoint: str, *args: Any, **kwargs: Any
            ) -> Any:
                """Add a rule to the blueprint, recording its endpoint.

                Args:
                    rule: Rule.
                    endpoint: Endpoint, without the name of the blueprint.
                    *args: Further arguments of `add_url_rule()`.
                    **kwargs: Further keyword arguments of `add_url_rule()`.

                Returns:
                    What `add_url_rule()` returns.
                """
                endpoints.append(f"{self.blueprint.name}.{endpoint}")
                return add_url_rule(rule, endpoint, *args, **kwargs)

            self.blueprint.add_url_rule = _add_url_rule
            try:
                super()._add_operation_internal(method, path, operation)
            finally:
                del self.blueprint.add_url_rule
            prefix = (self.base_path or "").rstrip("/")
            rule = flaskify_path(path, operation.get_path_parameter_types())
            fields = self.specification.get_operation(path, method) or {}
            # As in the specification, e.g., without the router controller;
            # as resolved without one (e.g., by Connexion's `RestyResolver`)
            operation_id = fields.get("operationId") or operation.operation_id
            # Operations that failed to resolve have a function answering so
            resolution = getattr(operation, "_resolution", None)
            flask_app: Any = flask_app_ref()
            # Gone only if replaced (`cnx_app.app`), whose table nothing reads
            if flask_app is None:
                return
            # As apps may have changed them, which Flask's rules follow
            table = flask_app.extensions.setdefault(_ROUTES_EXTENSION, _RouteTable())
            table.rules.strict_slashes = flask_app.url_map.strict_slashes
            table.rules.merge_slashes = flask_app.url_map.merge_slashes
            _add_route(
                flask_app,
                Route(
                    method=method.upper(),
                    base_path=prefix,
                    path=f"{prefix}/{path.lstrip('/')}",
                    rule=f"{prefix}/{rule.lstrip('/')}",
                    operation_id=operation_id,
                    security=operation.security,
                    security_schemes=MappingProxyType(
                        dict(operation.security_schemes or {})
                    ),
                    bearer_info_functions=_resolve_bearer_info_functions(
                        operation.security, operation.security_schemes or {}
                    ),
                    endpoint=endpoints[0] if len(endpoints) == 1 else None,
                    extensions=MappingProxyType(
                        {
                            key: value
                            for key, value in fields.items()
                            if key.startswith(_EXTENSION_PREFIX)
                        }
                    ),
                    function=(
                        operation.function
                        if resolution is None
                        else resolution.function
                    ),
                ),
            )

    cnx_app.api_cls = cast("type[FlaskApi]", _RecordingApi)


def get_routes(app: Any = None) -> list[Route]:
    """Get the routes to the operations of an app.

    Args:
        app: Flask app; by default, the current one.

    Returns:
        Routes, in the order of registration. Others that an app or Connexion
        adds (for example, the Swagger UI) have no operation, and aren't included, so
        checks on this table don't cover them.
    """
    table = _get_table(app)
    return [] if table is None else list(table.routes)


def match(path: str, method: str, app: Any = None) -> RouteMatch | None:
    """Find the route to the operation serving a path and method.

    It finds what a request would be routed to, for example, for `HEAD` the route of
    a `GET` operation. Routes that aren't operations are unknown to it, so it
    also doesn't see one taking precedence, for example, the served specification over
    `/{any}` in an API at `/`.

    Args:
        path: Request path: with the base path of the API, without the root
            path of the app, not percent-encoded.
        method: HTTP method.
        app: Flask app; by default, the current one.

    Returns:
        The route and its path parameters, or `None` if no operation serves
        the path and method directly, for example, if it would redirect, or for the
        `OPTIONS` requests that answer by themselves.
    """
    found = _match_rule(path, method, app)
    if found is None or found[1]:
        return None
    return found[0]


def _match_rule(
    path: str, method: str, app: Any = None
) -> tuple[RouteMatch, bool] | None:
    """Find the rule serving a path and method.

    Args:
        path: Request path (cf. :py:func:`match`).
        method: HTTP method.
        app: Flask app; by default, the current one.

    Returns:
        The route with its path parameters, and whether the request gets an
        automatic answer to `OPTIONS` rather than reaching the operation, or
        `None` if no rule serves the path and method directly.
    """
    table = _get_table(app)
    method = method.upper()
    # Werkzeug would normalize these, unlike requests
    if table is None or not method or not path.startswith("/") or path.startswith("//"):
        return None
    try:
        endpoint, params = table.rules.bind("localhost").match(path, method=method)
    except (HTTPException, RoutingException):
        return None
    route = cast("Route", endpoint)
    return RouteMatch(
        route, dict(params)
    ), method == "OPTIONS" and route.method != "OPTIONS"


def _is_served(app: Any, path: str) -> bool:
    """Check whether an app serves `GET` or `HEAD` requests for a path.

    Unlike :py:func:`match`, it covers all routes of the framework, also those
    that aren't operations, e.g., the Swagger UI.

    Args:
        app: Flask app.
        path: Request path (cf. :py:func:`match`).

    Returns:
        Whether a route serves the path, or redirects it.
    """
    adapter = app.url_map.bind("localhost")
    for method in ("GET", "HEAD"):
        try:
            adapter.match(path, method=method)
        except RoutingException:  # redirects, which are HTTP exceptions, too
            return True
        except HTTPException:
            continue
        return True
    return False


def _get_table(app: Any = None) -> _RouteTable | None:
    """Get the route table of an app.

    Args:
        app: Flask app; by default, the current one.

    Returns:
        The table, if it has one.
    """
    extensions = (current_app if app is None else app).extensions
    return cast("_RouteTable | None", extensions.get(_ROUTES_EXTENSION))
