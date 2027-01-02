"""FOCA config models."""

import importlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import Enum
from importlib.resources import files
from pathlib import Path
from typing import (
    Any,
    Self,
)
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    PrivateAttr,
    SecretStr,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pymongo import MongoClient, collection, database

from foca.plugins.config import PluginsConfig
from foca.security.access_control.constants import (
    ACCESS_CONTROL_BASE_PATH,
    ADMIN_ROLE,
    DEFAULT_ACCESS_CONTROL_COLLECTION_NAME,
    DEFAULT_ACCESS_CONTROL_DB_NAME,
    DEFAULT_ID_CHARSET,
    DEFAULT_ID_LENGTH,
    DEFAULT_MODEL_FILE,
    GRANTED_RIGHTS_MODEL_FILE,
    MAINTAINER_ROLE,
    MIN_ID_SPACE,
    NAMESPACE_SEPARATOR,
    OWNER_ROLE,
    PACKAGED_MODEL_PREFIX,
    RESOURCE_ROLE_MODEL_FILE,
    SUBJECT_TYPE_PREFIXES,
)
from foca.security.access_control.refused_rules import validate_refused_path
from foca.utils.misc import generate_id
from foca.utils.service_info import (
    import_runtime_function,
    lookup_package_version,
    merge_service_info,
    validate_service_info,
)
from foca.utils.service_page import (
    CONTACT_SCHEMES,
    format_font_family,
    parse_markdown,
)
from foca.utils.urls import HTTP_SCHEMES, _check_link, normalize_url

# Default media type of error responses
DEFAULT_ERROR_MEDIA_TYPE = "application/problem+json"
# JSON media types of error responses: `type/json` or `type/subtype+json`,
# with characters as per RFC 6838, section 4.2; without parameters, as JSON
# defines none (RFC 8259, section 11)
_JSON_MEDIA_TYPE = re.compile(
    r"[a-z0-9][a-z0-9!#$&^_.+-]*/(?:[a-z0-9][a-z0-9!#$&^_.+-]*\+)?json"
)


def _resolve_path(path: str | Path, info: ValidationInfo) -> Path:
    """Resolve a file path of the configuration.

    Args:
        path: File path.
        info: Validation info; relative paths are resolved against the
            directory in its context's `base_dir` (e.g., the directory of the
            base config file), if set, otherwise against the current working
            directory.

    Returns:
        Absolute path.
    """
    path = Path(path)
    if path.is_absolute():
        return path
    base_dir = (info.context or {}).get("base_dir")
    if base_dir is not None:
        path = Path(base_dir) / path
    return path.resolve()


def _validate_log_level_choices(cls: type[BaseModel], level: int) -> int:
    """Ensure that a valid logging level is set.

    Args:
        cls: Model class.
        level: Log level choice to be validated.

    Returns:
        Unmodified `level` value if validation succeeds.

    Raises:
        ValueError: Raised if validation fails.
    """
    CHOICES = [0, 10, 20, 30, 40, 50]
    if level not in CHOICES:
        raise ValueError(f"illegal log level specified: {level}")

    return level


HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
"""Pattern of HTTP header names (tokens, RFC 9110)."""


class ExceptionLoggingEnum(Enum):
    """Enumerator for exception logging config values.

    Attributes:
        minimal: Exception title and message are logged on a single line.
        none: Exception details are not logged.
        oneline: Exception, including traceback, is logged on a single line.
        regular: The exception is logged with the entire traceback stack,
            typically on multiple lines.
    """

    minimal = "minimal"
    none = "none"
    regular = "regular"
    oneline = "oneline"


# Keys of the configuration that FOCA removed, with what replaces them
_REMOVED_KEYS: dict[tuple[str, ...], str] = {
    ("exceptions", "exceptions"): "use 'exceptions.mapping'",
    ("exceptions", "required_members"): "problem details have fixed members",
    ("exceptions", "extension_members"): "use 'exceptions.public_members'",
    ("exceptions", "status_member"): "problem details have fixed members",
    ("exceptions", "private_members"): "use 'exceptions.public_members'",
    (
        "security",
        "access_control",
        "api_controllers",
    ): "controllers are resolved via the 'operationId' of each operation",
    (
        "security",
        "access_control",
        "owner_headers",
    ): "without replacement",
    (
        "security",
        "access_control",
        "user_headers",
    ): "without replacement",
    ("security", "auth", "claim_issuer"): "without replacement",
    ("security", "auth", "required"): "without replacement",
    ("security", "auth", "validation_checks"): "without replacement",
    ("security", "auth", "validation_methods"): "without replacement",
    ("server", "environment"): "without replacement",
    ("server", "use_reloader"): "without replacement",
}


def _find_removed_keys(data: object) -> list[str]:
    """Find keys of a configuration that FOCA removed.

    Args:
        data: Configuration, as given.

    Returns:
        Keys found, with what replaces them.
    """
    found = []
    for path, hint in _REMOVED_KEYS.items():
        # Sections given as models are valid already
        section = data
        for key in path[:-1]:
            section = section.get(key) if isinstance(section, dict) else None
        if isinstance(section, dict) and path[-1] in section:
            found.append(f"'{'.'.join(path)}': {hint}")
    api = data.get("api") if isinstance(data, dict) else None
    specs = api.get("specs") if isinstance(api, dict) else None
    # Named specifications are a mapping
    entries = specs.values() if isinstance(specs, dict) else specs
    if isinstance(entries, Iterable) and any(
        isinstance(spec, dict) and "path_out" in spec for spec in entries
    ):
        found.append(
            "'api.specs[].path_out': without replacement; modified specifications "
            "were never written"
        )
    return found


class FOCABaseConfig(BaseModel):
    """Base configuration for FOCA models."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)


class IdConfig(FOCABaseConfig):
    """Model for generating identifiers of resources of an app.

    For the custom configuration of apps; use it with
    :py:func:`foca.utils.misc.generate_id`.

    Args:
        charset: The allowed characters (duplicates are ignored).
        length: Length of generated identifiers.

    Attributes:
        charset: The allowed characters.
        length: Length of generated identifiers.

    Raises:
        pydantic.ValidationError: `length` is not positive, or `charset` is
            empty, an expression (such as `string.digits`), which FOCA no
            longer evaluates, contains `/` or consists of dots only, as
            identifiers are URL path segments.

    Examples:
        >>> IdConfig(charset="ABC123", length=6)
        IdConfig(charset='ABC123', length=6)
    """

    charset: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    length: PositiveInt = 6

    @field_validator("charset")
    @classmethod
    def _check_charset(cls, charset: str) -> str:
        """Reject character sets unfit for identifiers.

        Args:
            charset: Character set of identifiers.

        Returns:
            The character set.

        Raises:
            ValueError: Identifiers can't be generated from the character set,
                or would not be URL path segments.
        """
        if "/" in charset:
            raise ValueError("Identifier character sets must not contain '/'")
        if charset and not charset.strip("."):
            raise ValueError("Identifier character sets must not be dots only")
        try:
            generate_id(charset=charset, length=1)
        except TypeError as exc:  # pydantic only reports `ValueError`s
            raise ValueError(str(exc)) from exc
        return charset


# Headers that the middleware of request IDs would replace or not find
_RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "cookie",
        "host",
        "location",
        "set-cookie",
        "transfer-encoding",
        "www-authenticate",
    }
)


class RequestIdConfig(FOCABaseConfig):
    """Model for the identifiers of requests.

    Args:
        header: Name of the request and response header with the identifier.
        trust_incoming: Whether to take the identifier from the request header,
            if it's valid (at most 128 letters, digits and `._:-`); otherwise,
            each request gets a new random one. Only for apps behind a proxy
            that replaces clients' values or rejects them.

    Attributes:
        header: Name of the request and response header with the identifier.
        trust_incoming: Whether to take the identifier from the request header.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, or `header` is not a header name.

    Examples:
        >>> RequestIdConfig().header
        'X-Request-ID'
        >>> RequestIdConfig().trust_incoming
        False
    """

    header: str = Field(default="X-Request-ID", pattern=r"^[A-Za-z0-9-]+$")
    trust_incoming: bool = False

    @field_validator("header")
    @classmethod
    def validate_header(cls, value: str) -> str:
        """Ensure that the header isn't one with another purpose.

        Args:
            value: Name of the header.

        Returns:
            The name of the header.

        Raises:
            ValueError: It's the name of a header that requests or responses
                need, e.g., `Content-Length`.
        """
        if value.lower() in _RESERVED_HEADERS:
            raise ValueError(
                f"'server.request_id.header' must not be a standard header: {value}"
            )
        return value


class ServerConfig(FOCABaseConfig):
    """Model for configuration parameters of a Flask or Connexion app.

    Args:
        host: Host at which the application is exposed.
        port: Port at which the application is exposed.
        debug: Flag to run application in debug mode. If ``True``, the
            application runs in debug mode and an interactive debugger will
            be shown for unhandled exceptions, which allows executing
            arbitrary code. Only use for local development; FOCA logs a
            warning if debug mode is enabled on a host other than a loopback
            address. See Flask documentation for more details.
        testing: Enable/disable testing mode. If ``True``, exceptions are
            propagated rather than handled by the app's error handlers.
        max_content_length: Maximum size of request bodies in bytes, set as
            Flask's `MAX_CONTENT_LENGTH`; larger bodies are rejected with
            `413` before requests are handled, also if their size is not
            declared (for example, chunked bodies, which are read up to one byte
            more than the limit). By default 10 MiB. If ``None``, bodies are
            not limited by the app. As bodies may be read before requests
            are authenticated, keep a limit here or in a reverse proxy or
            ingress.
        max_form_memory_size: Maximum size of form data in memory in bytes,
            set as Flask's `MAX_FORM_MEMORY_SIZE`: of each non-file field of
            multipart bodies (`multipart/form-data`, checked by Werkzeug
            while parsing), and of whole URL-encoded bodies
            (`application/x-www-form-urlencoded`, which Werkzeug parses at
            once without checking it, so they are rejected with `413` before
            requests are handled, like by `max_content_length`). By default
            500 kB, as in Flask. If ``None``, form data is not limited
            beyond `max_content_length`.
        public_url: Absolute `http` or `https` URL of the app as clients see
            it, including any path prefix of a reverse proxy or ingress
            (for example, ``https://api.example.org/my-app/``), but not the root
            path of the app (`SCRIPT_NAME`), which
            :py:func:`foca.utils.urls.get_public_url` appends. Checked
            like by :py:func:`foca.utils.urls.check_url` (no user info) and
            normalized (cf. :py:func:`foca.utils.urls.normalize_url`; for example,
            no trailing slash); must not have a query or fragment. If
            ``None``, the app has no public URL, and
            :py:func:`foca.utils.urls.get_public_url` raises an error.
        request_id: How requests get their identifiers (cf.
            :py:func:`foca.context.request_id`).

    Attributes:
        host: Host at which the application is exposed.
        port: Port at which the application is exposed.
        debug: Flag to run application in debug mode.
        testing: Enable/disable testing mode. If ``True``, exceptions are
            propagated rather than handled by the app's error handlers.
        max_content_length: Maximum size of request bodies in bytes.
        max_form_memory_size: Maximum size of form data in memory in bytes.
        public_url: Public URL of the app, normalized.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> server = ServerConfig(host="127.0.0.1", port=8000)
        >>> server.port
        8000
        >>> server.debug
        False
    """

    host: str = "0.0.0.0"  # noqa: S104 (all interfaces, as in containers)
    port: int = 8080
    debug: bool = False
    testing: bool = False
    max_content_length: PositiveInt | None = 10 * 1024 * 1024
    max_form_memory_size: PositiveInt | None = 500_000
    public_url: str | None = None
    request_id: RequestIdConfig = RequestIdConfig()

    @field_validator("public_url")
    @classmethod
    def _normalize_public_url(cls, url: str | None) -> str | None:
        """Check and normalize the public URL of the app.

        Args:
            url: Public URL, or ``None``.

        Returns:
            Normalized public URL, or ``None``.

        Raises:
            ValueError: The URL is invalid (cf.
                :py:func:`foca.utils.urls.check_url`), not an `http` or
                `https` URL, or has a query or fragment (also an empty one).
        """
        if url is None:
            return None
        name = "'server.public_url'"
        # Checked before the query and fragment, which are split off at the
        # first `?` and `#` only once the URL is known to be valid
        normalized = normalize_url(url, schemes=HTTP_SCHEMES, name=name)
        if "?" in url or "#" in url:
            raise ValueError(f"{name} must not have a query or fragment.")
        return normalized


class ExceptionConfig(FOCABaseConfig):
    """Model for mapping exceptions to JSON problem details.

    Error responses are problem details as per RFC 9457, by default with
    media type `application/problem+json` (cf. `media_type`). By default,
    exceptions with an HTTP error status code (for example, werkzeug and Connexion
    exceptions) are mapped to problem details with that status and its
    standard reason phrase as title (as per RFC 9110 for `413`, `414`, `416`
    and `422` on all Python versions), and all other exceptions to `500
    Internal Server Error`. Use `mapping` to define
    problem details for specific exceptions (cf.
    :py:func:`foca.errors.exceptions.build_problem`).

    Args:
        mapping: Path to a dictionary mapping exception classes to problem
            details, as a dot-separated path to the module, followed by the
            name of the dictionary, for example, ``myapp.errors.problems`` for
            dictionary ``problems`` in module ``myapp.errors`` (must be
            importable). Problem details are dictionaries with members
            `status` (HTTP status code, 400 to 599) and `title`, and any
            other members (for example, `detail` or `type`). Exceptions that are
            not listed are handled like their closest listed base class.
        public_members: Members of problem details that are returned to
            clients. If ``None``, all members are returned. Problem details
            are logged with all members.
        logging: Specifies if and how exceptions and their problem details
            are logged.
        media_type: Media type (`Content-Type`) of all error responses, as
            `type/subtype`, with subtype `json` or suffix `+json`, for example,
            ``application/json`` for APIs whose specifications declare it for
            error responses (as many GA4GH API specifications do). The body
            is the same for all media types.
        validation_details: Whether responses to requests rejected by
            Connexion's validation (`BadRequestProblem` and
            `ExtraParameterProblem`) get request-specific details: the
            invalid fields, and as `detail` their locations and codes or the
            reason of the rejection (cf. `validation_reasons`), instead of
            the problem details mapped to the exception class. Defaults to
            true: the invalid fields, otherwise the mapped `detail` or the
            title, are also logged (at `INFO`, shortened and escaped)
            instead of the exception, with the reason at `DEBUG` only, and
            the request validation messages of
            Connexion's validation logger (`connexion.decorators.validation`)
            are filtered out, as they have the validator's message in full
            and unescaped. If false, responses get the mapped problem
            details, and the exception is logged.
        validation_reasons: Whether the `detail` of responses to requests
            rejected by Connexion's validation (with `validation_details`) is
            the validator's reason, which may quote rejected values of the
            request and parts of the schema. Defaults to false: the
            `detail` names the invalid fields by location and code, for example,
            ``Invalid fields: #/name (too-long)``, without their values (the
            locations are pointers or parameter names, which may include keys
            of the request); if no invalid fields are listed (or `errors` isn't
            public), it is the mapped `detail`, if any, or a fixed message.
            Applies to all request validation exceptions, including
            `RequestValidationProblem` raised by FOCA or the app. The plugin
            gateway also passes on the messages of the JSON parser's own
            errors on clients' pipelines only if it is true (also without
            `validation_details`). Set it to true only if clients depend on
            the reasons.
        max_detail_length: Maximum length of request-specific details in
            responses (cf. `validation_details` and
            :py:func:`foca.errors.exceptions.problem_response`) and log
            messages (cf. :py:func:`foca.errors.exceptions.shorten_detail`);
            longer details are shortened in the middle.

    Attributes:
        mapping: Path to a dictionary mapping exception classes to problem
            details.
        public_members: Members of problem details that are returned to
            clients.
        logging: Specifies if and how exceptions and their problem details
            are logged.
        media_type: Media type of all error responses, in lower case.
        validation_details: Whether responses to requests rejected by
            Connexion's validation get request-specific details.
        validation_reasons: Whether that `detail` is the validator's reason,
            rather than the invalid fields' locations and codes, and whether
            the plugin gateway passes on the JSON parser's own errors.
        max_detail_length: Maximum length of request-specific details in
            responses and log messages.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, the mapping cannot be imported or is invalid, or the
            media type is not a JSON media type.

    Examples:
        >>> exceptions = ExceptionConfig(public_members=["title", "status"])
        >>> exceptions.public_members
        ['title', 'status']
        >>> exceptions.logging
        <ExceptionLoggingEnum.oneline: 'oneline'>
        >>> exceptions.media_type
        'application/problem+json'
        >>> exceptions.validation_details
        True
        >>> exceptions.validation_reasons
        False
        >>> exceptions.max_detail_length
        500
    """

    mapping: str | None = None
    public_members: list[str] | None = None
    logging: ExceptionLoggingEnum = ExceptionLoggingEnum.oneline
    media_type: str = DEFAULT_ERROR_MEDIA_TYPE
    validation_details: bool = True
    validation_reasons: bool = False
    max_detail_length: PositiveInt = 500
    # Problem details by exception class, imported from `mapping`
    _problems: dict[type[BaseException], dict[str, Any]] = PrivateAttr(
        default_factory=dict
    )

    @property
    def problems(self) -> dict[type[BaseException], dict[str, Any]]:
        """Problem details by exception class, imported from `mapping`."""
        return self._problems

    @field_validator("media_type")
    @classmethod
    def validate_media_type(cls, v: str) -> str:
        """Validate the media type of error responses.

        Args:
            v: Media type.

        Returns:
            Media type, in lower case (media types are case-insensitive).

        Raises:
            ValueError: The media type is not of the form `type/subtype`,
                with subtype `json` or suffix `+json`, or has parameters.
        """
        v = v.lower()
        if not _JSON_MEDIA_TYPE.fullmatch(v):
            raise ValueError(
                "'media_type' must be a JSON media type without parameters, "
                "i.e., 'type/json' or 'type/subtype+json' (e.g., "
                "'application/problem+json' or 'application/json'), not "
                f"'{v}'"
            )
        return v

    @model_validator(mode="after")
    def validate_mapping(self) -> Self:
        """Import and validate the mapping of exceptions to problem details.

        Returns:
            Model instance with problem details imported.

        Raises:
            ValueError: The mapping cannot be imported or is not a dictionary
                mapping exception classes to problem details with an integer
                `status` between 400 and 599 and a string `title`.
        """
        if self.mapping is None:
            self._problems = {}
            return self
        module_path, _, name = self.mapping.rpartition(".")
        try:
            problems = getattr(importlib.import_module(module_path), name)
        except (ImportError, ValueError, AttributeError) as exc:
            raise ValueError(
                f"Exception mapping '{self.mapping}' could not be imported."
            ) from exc
        if not isinstance(problems, dict):
            raise ValueError(f"Exception mapping '{self.mapping}' is not a dictionary.")
        for key, problem in problems.items():
            if not (isinstance(key, type) and issubclass(key, BaseException)):
                raise ValueError(
                    f"Key '{key}' of exception mapping is not an exception class."
                )
            if not isinstance(problem, dict):
                raise ValueError(
                    f"Problem details of exception '{key.__name__}' are not a "
                    "dictionary."
                )
            status = problem.get("status")
            if (
                not isinstance(status, int)
                or isinstance(status, bool)
                or not 400 <= status <= 599
            ):
                raise ValueError(
                    f"Problem details of exception '{key.__name__}' do not "
                    "have an integer 'status' between 400 and 599."
                )
            if not isinstance(problem.get("title"), str):
                raise ValueError(
                    f"Problem details of exception '{key.__name__}' do not "
                    "have a string 'title'."
                )
        self._problems = problems
        return self


class ConnexionOptions(BaseModel):
    """Model for options for registering an API specification with Connexion.

    Options are translated to keyword arguments of Connexion's `add_api()` in
    one place (cf. `foca.api.register_openapi._connexion_add_api_kwargs`).
    Other keys are passed through to `add_api()` as they are.

    Args:
        strict_validation: Whether to reject requests with parameters not
            defined in the specification.
        validate_responses: Whether to validate responses against the
            specification.
        swagger_ui: Whether to serve the Swagger UI (Connexion's default:
            `True`). The UI needs the specification, so it is not served if
            `serve_spec` is disabled, and enabling the UI while disabling
            `serve_spec` is rejected.
        serve_spec: Whether to serve the specification (Connexion's default:
            `True`).
        swagger_ui_path: Path of the Swagger UI, relative to the base path
            (Connexion's default: `/ui`); must not be empty or `/`.
        base_path: Base path overriding that of the specification.
        resolver: Resolver of operations to functions.
        options: Further Connexion options; `swagger_ui`, `serve_spec` and
            `swagger_ui_path` (Connexion's `swagger_url`) take precedence.

    Attributes:
        strict_validation: Whether to reject requests with parameters not
            defined in the specification.
        validate_responses: Whether to validate responses against the
            specification.
        swagger_ui: Whether to serve the Swagger UI.
        serve_spec: Whether to serve the specification.
        swagger_ui_path: Path of the Swagger UI, relative to the base path
            (Connexion's default: `/ui`); must not be empty or `/`.
        base_path: Base path overriding that of the specification.
        resolver: Resolver of operations to functions.
        options: Further Connexion options.

    Examples:
        >>> options = ConnexionOptions(swagger_ui=False)
        >>> options.swagger_ui
        False
        >>> options.base_path is None
        True
    """

    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

    strict_validation: bool | None = None
    validate_responses: bool | None = None
    swagger_ui: bool | None = None
    serve_spec: bool | None = None
    # Not empty or `/` only, as Connexion would serve the UI's static files
    # for all paths under the base path
    swagger_ui_path: str | None = Field(default=None, pattern=r"[^/]")
    base_path: str | None = None
    resolver: Any = None
    options: dict[str, Any] | None = None

    def _set_options(self) -> dict[str, Any]:
        """Get the further Connexion options that are set.

        Returns:
            `options` without `None` values, which Connexion ignores.
        """
        return {
            key: value
            for key, value in (self.options or {}).items()
            if value is not None
        }

    def _spec_disabled(self) -> bool:
        """Check whether serving the specification is disabled.

        As Connexion does, `options` may disable it via `serve_spec` or its
        deprecated name `swagger_json`; the field takes precedence.

        Returns:
            Whether serving the specification is set and disabled.
        """
        options = self._set_options()
        serve_spec = self.serve_spec
        if serve_spec is None:
            serve_spec = options.get("serve_spec", options.get("swagger_json"))
        return serve_spec is not None and not serve_spec

    @model_validator(mode="after")
    def validate_swagger_ui(self) -> Self:
        """Ensure that the specification is served if the Swagger UI is.

        Returns:
            Validated options.

        Raises:
            ValueError: The Swagger UI is enabled, but serving the
                specification is disabled.
        """
        swagger_ui = self.swagger_ui
        if swagger_ui is None:
            swagger_ui = self._set_options().get("swagger_ui")
        if swagger_ui and self._spec_disabled():
            raise ValueError(
                "The Swagger UI ('swagger_ui') needs the specification, so "
                "'serve_spec' must not be disabled"
            )
        return self


class SpecConfig(FOCABaseConfig):
    """Model for an OpenAPI 2.x or 3.x specification for a Connexion app.

    Args:
        path: A single path or list of paths to OpenAPI 2.x or 3.x
            specification in YAML format; later files are deep-merged into
            earlier ones.
        merge_null_removes: Whether `null` values in the second and later
            files of `path` remove keys of earlier files (as in patches)
            rather than set them to `null`; as for patches, they must not
            set or remove fields of path items defined via `$ref` then. Off
            by default, so that values such as ``default: null`` keep
            working.
        append: Fields to be added/modified in the root of the specification
            file. For OpenAPI 2.x, see https://swagger.io/specification/v2/.
            For OpenAPI 3.x, see https://swagger.io/specification/.
        add_operation_fields: Fields to be added to the Operation Objects of
            each Path Info Object, unless an operation sets them itself. An
            example use case for this is the addition of the
            ``x-openapi-router-controller`` field, so that operations can
            still be routed to other controllers individually. For OpenAPI
            2.x, see https://swagger.io/specification/v2/#operation-object.
            For OpenAPI 3.x, see
            https://swagger.io/specification/#operation-object.
        add_security_fields: Fields to be added/modified to/in each definition
            or scheme in the ``securityDefintions`` (OpenAPI 2.x) or
            ``securitySchemes`` (OpenAPI 3.x) objects. An example use case for
            this is the addition or replacement of the ``x-tokenInfoFunc`` or
            similar field. Cf.
            https://connexion.readthedocs.io/en/latest/security.html. For
            OpenAPI 2.x, see
            https://swagger.io/specification/v2/#securityDefinitionsObject. For
            OpenAPI 3.x, see
            https://swagger.io/docs/specification/authentication/. Note that
            different security fields for different security
            definitions/schemes are currently not supported.
        disable_auth: Disable JWT validation for endpoints configured to
            require authorization as per the OpenAPI specifications. Has no
            effect if relevant security definitions/schemes are not defined.
            Setting is global. Use the ``security`` property in the OpenAPI
            specification to define this behavior separately for each
            `Operation Object` and/or security definition/scheme. For OpenAPI
            2.x, see
            https://swagger.io/specification/v2/#securityDefinitionsObject. For
            OpenAPI 3.x, see
            https://swagger.io/docs/specification/authentication/.
        connexion: Options for registering the specification with
            Connexion (cf. :py:class:`ConnexionOptions`).
        name: Name of the specification, used in logs. Set from the key if
            `APIConfig.specs` is given as a mapping of named specifications,
            so that config overlays can change single specifications.
            Must be unique.
        patches: Paths to YAML or JSON files (resolved like those of `path`)
            or mappings, deep-merged into the specification in order after
            `path` and `append`, with the same rules as `path`, except that
            `null` values remove keys (JSON Merge Patch, RFC 7396). Meant for
            operators; patches can weaken or remove authentication and
            access control. Cf. the documentation on patching
            specifications.

    Attributes:
        path: A single path or list of paths to OpenAPI 2.x or 3.x
            specification in YAML format.
        merge_null_removes: Whether `null` values in the second and later
            files of `path` remove keys of earlier files.
        append: Fields to be added/modified in the root of the specification
            file. For OpenAPI 2.x, see https://swagger.io/specification/v2/.
            For OpenAPI 3.x, see https://swagger.io/specification/.
        add_operation_fields: Fields to be added to the Operation Objects of
            each Path Info Object, unless an operation sets them itself. An
            example use case for this is the addition of the
            ``x-openapi-router-controller`` field, so that operations can
            still be routed to other controllers individually. For OpenAPI
            2.x, see https://swagger.io/specification/v2/#operation-object.
            For OpenAPI 3.x, see
            https://swagger.io/specification/#operation-object.
        add_security_fields: Fields to be added/modified to/in each definition
            or scheme in the ``securityDefintions`` (OpenAPI 2.x) or
            ``securitySchemes`` (OpenAPI 3.x) objects. An example use case for
            this is the addition or replacement of the ``x-tokenInfoFunc`` or
            similar field. Cf.
            https://connexion.readthedocs.io/en/latest/security.html. For
            OpenAPI 2.x, see
            https://swagger.io/specification/v2/#securityDefinitionsObject. For
            OpenAPI 3.x, see
            https://swagger.io/docs/specification/authentication/. Note that
            different security fields for different security
            definitions/schemes are currently not supported.
        disable_auth: Disable JWT validation for endpoints configured to
            require authorization as per the OpenAPI specifications. Has no
            effect if relevant security definitions/schemes are not defined.
            Setting is global. Use the ``security`` property in the OpenAPI
            specification to define this behavior separately for each
            `Operation Object` and/or security definition/scheme. For OpenAPI
            2.x, see
            https://swagger.io/specification/v2/#securityDefinitionsObject. For
            OpenAPI 3.x, see
            https://swagger.io/docs/specification/authentication/.
        connexion: Options for registering the specification with
            Connexion (cf. :py:class:`ConnexionOptions`).
        name: Name of the specification.
        patches: Patches deep-merged into the specification, given as
            absolute paths or mappings.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> spec = SpecConfig(
        ...     path=["/path/to/specs.yaml", "/path/to/more_specs.yaml"],
        ...     add_operation_fields={
        ...         "x-my-field": "some value",
        ...     },
        ... )
        >>> [path.name for path in spec.path]
        ['specs.yaml', 'more_specs.yaml']
        >>> spec.add_operation_fields
        {'x-my-field': 'some value'}
        >>> spec.disable_auth
        False
    """

    path: Path | list[Path]
    merge_null_removes: bool = False
    append: list[dict[str, Any]] | None = None
    add_operation_fields: dict[str, Any] | None = None
    add_security_fields: dict[str, Any] | None = None
    disable_auth: bool = False
    connexion: ConnexionOptions | None = None
    name: str | None = Field(default=None, min_length=1)
    patches: list[Path | dict[str, Any]] | None = None

    @model_validator(mode="after")
    def make_paths_absolute(self, info: ValidationInfo) -> Self:
        """Make paths absolute.

        Relative paths of `path` and `patches` are resolved against the
        directory of the base config file, if available, otherwise against
        the current working directory.

        Args:
            info: Validation info.

        Returns:
            Model instance with absolute paths.
        """
        paths = self.path if isinstance(self.path, list) else [self.path]
        self.path = [_resolve_path(path, info) for path in paths]
        if self.patches is not None:
            self.patches = [
                _resolve_path(patch, info) if isinstance(patch, Path) else patch
                for patch in self.patches
            ]
        return self


class APIConfig(FOCABaseConfig):
    """Model for OpenAPI 2.x or 3.x specifications for a Connexion app.

    Args:
        specs: List of configuration parameters for OpenAPI 2.x or 3.x
            specifications to be attached to a Connexion app, or a mapping
            of names to such parameters (named specifications), so that
            config overlays can change single specifications (cf.
            :py:class:`foca.config.config_parser.ConfigParser`); `None`
            values remove specifications. Names are set as
            `SpecConfig.name`.

    Attributes:
        specs: List of configuration parameters for OpenAPI 2.x or 3.x
            specifications to be attached to a Connexion app, in order.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> api = APIConfig(specs=[SpecConfig(path="/path/to/specs.yaml")])
        >>> api.specs[0].path[0].name
        'specs.yaml'
        >>> api = APIConfig.model_validate(
        ...     {"specs": {"pets": {"path": "/path/to/specs.yaml"}}}
        ... )
        >>> api.specs[0].name
        'pets'
    """

    specs: list[SpecConfig] = []

    @field_validator("specs", mode="before")
    @classmethod
    def named_specs_to_list(cls, v: Any) -> Any:
        """Convert named specifications to a list.

        Args:
            v: Specifications, as a list or a mapping of names to
                specifications.

        Returns:
            Specifications, with names set from the keys of a mapping, in
            order; specifications set to `None` are dropped. Other values
            are returned as they are, for validation.

        Raises:
            ValueError: A named specification has no `path`, e.g., because an
                overlay changes a specification under a misspelled name, or
                its `name` differs from its key.
        """
        if not isinstance(v, dict):
            return v
        specs: list[Any] = []
        for name, spec in v.items():
            if not isinstance(name, str) or not name:
                raise ValueError(
                    f"Names of API specs must be non-empty strings: {name!r}"
                )
            if spec is None:
                continue
            if isinstance(spec, dict) and "path" not in spec:
                raise ValueError(
                    f"API spec '{name}' has no 'path'; to change a spec of "
                    "the app, use its name in the app's configuration"
                )
            if not isinstance(spec, (dict, SpecConfig)):
                # invalid, rejected on validation
                specs.append(spec)
                continue
            given = spec.get("name") if isinstance(spec, dict) else spec.name
            if given not in (None, name):
                raise ValueError(f"API spec '{name}' must not set a different 'name'")
            specs.append(
                {**spec, "name": name}
                if isinstance(spec, dict)
                else spec.model_copy(update={"name": name})
            )
        return specs

    @field_validator("specs")
    @classmethod
    def validate_unique_names(cls, v: list[SpecConfig]) -> list[SpecConfig]:
        """Ensure that names of specifications are unique.

        Args:
            v: Specifications.

        Returns:
            Specifications.

        Raises:
            ValueError: Several specifications have the same name.
        """
        names = [spec.name for spec in v if spec.name is not None]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(
                f"Names of API specs must be unique: {', '.join(duplicates)}"
            )
        return v


class RefusedRulesConfig(FOCABaseConfig):
    """Model for the policy rules that the permissions API refuses.

    Rules set via `AccessControlConfig.policies`, the resource ownership
    helpers or the database are not affected. Refused rules are rejected with
    `400`, naming the refused field (cf.
    :py:func:`foca.security.access_control.refused_rules.check_refused`).

    Args:
        policy_types: Policy types of which no rules can be written (for example,
            `g2`, for resource-scoped roles).
        roles: Roles that role rules (policy types `g*`) can't grant, also not
            to other roles (for example, `owner`, so that nobody can make themselves
            owner of all resources via `g`), nor subjects or roles that inherit
            them via rules in effect of the same policy type (for example, `team-lead`
            with `[g, team-lead, owner]`).
        paths: Paths for which no rules can be written, as `keyMatch2` patterns
            of full request paths (`*`, only after `/`, matches any
            characters, also `/`;
            `:name` one segment, for example, `/ga4gh/tes/v1/tasks/*`). They may start
            with the placeholder `{base_path}`, which is replaced by the base
            path of each of the app's APIs. Rules are refused if a value that
            is a path (`obj` fields of policy definitions, the resources of
            role definitions with three fields) may apply to a path that one of
            them matches, also via sub-paths or custom methods of resources
            (cf. :py:mod:`foca.security.access_control.refused_rules`).

    Attributes:
        policy_types: Refused policy types.
        roles: Roles that role rules can't grant.
        paths: Paths for which no rules can be written.

    Raises:
        pydantic.ValidationError: A policy type is not `p` or `g`, optionally
            followed by digits, a role is empty, or a path is not an absolute
            `keyMatch2` pattern (cf.
            :py:func:`foca.security.access_control.refused_rules.validate_refused_path`).

    Examples:
        >>> refused = RefusedRulesConfig(
        ...     policy_types=["g2"], paths=["{base_path}/tasks/*"]
        ... )
        >>> refused.policy_types
        ['g2']
    """

    policy_types: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)

    @property
    def has_rules(self) -> bool:
        """Whether any rules are refused."""
        return bool(self.policy_types or self.roles or self.paths)

    @field_validator("policy_types")
    @classmethod
    def validate_policy_types(cls, v: list[str]) -> list[str]:
        """Validate the refused policy types.

        Args:
            v: Policy types.

        Returns:
            The policy types.

        Raises:
            ValueError: A policy type is not `p` or `g`, optionally followed by
                digits.
        """
        for ptype in v:
            if not re.fullmatch(r"[pg]\d*", ptype):
                raise ValueError(
                    "Refused policy types must be 'p' or 'g', optionally "
                    f"followed by digits: {ptype!r}"
                )
        return v

    @field_validator("roles")
    @classmethod
    def validate_roles(cls, v: list[str]) -> list[str]:
        """Validate the refused roles.

        Args:
            v: Roles.

        Returns:
            The roles.

        Raises:
            ValueError: A role is empty.
        """
        if not all(v):
            raise ValueError("Refused roles must not be empty")
        return v

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, v: list[str]) -> list[str]:
        """Validate the refused paths.

        Args:
            v: Paths.

        Returns:
            The paths.
        """
        return [validate_refused_path(path) for path in v]


class AccessControlConfig(FOCABaseConfig):
    """Model for setting access control configuration.

    For exact behaviour cf. https://github.com/casbin/pycasbin.

    Args:
        enabled: Register access control, i.e., the policy collection, the
            Casbin adapter and the permissions API. Required for all other
            options to take effect; requires trusted token issuers
            (`AuthConfig.issuers`).
        api_enabled: Register the permissions API. If `False`, policies are
            still enforced, including stored ones (for example, added via the API
            before), which `policies` doesn't remove.
        api_base_path: Base path of the default specification of the permissions
            API. A custom one (`api_specs`) wins, with a warning.
        api_refused_rules: Policy types, roles and paths of rules that the
            permissions API refuses to create or update (cf.
            :py:class:`RefusedRulesConfig`), for example, so that whoever may manage
            rules can't grant themselves access to the resources of others.
            By default, none.
        api_specs: Path to a custom API specification of the permissions
            API. If None, the default specification is used. Controllers are
            resolved via the `operationId` of each operation.
        api_swagger_ui: Serve the Swagger UI of the permissions API, and
            its specification, which the UI needs (`api_serve_spec` must
            then not be set to `False`).
        api_serve_spec: Serve the API specification of the permissions API.
        me_enabled: Register `GET /me`, telling callers with a valid token who
            they are and whether they are admins.
        me_path: Path of the endpoint.
        me_hook: Dot-separated path to a function without arguments returning
            further fields for the response of the endpoint, for example,
            ``my_app.access.me_fields``. They can't replace those of FOCA.
        db_name: Name of the database of the policy collection. If it is the
            name of one of the app's databases, the policy collection is
            added to that database.
        collection_name: Name of the policy collection.
        model: Path to access control model configuration file. If None,
            the use default specs.
        enforce: Enforce policies on all operations of the app's API specs
            that require authentication, unless an operation sets
            `x-foca-access-control: false`. The permissions API is always
            enforced.
        claim_identity: Claim of the validated JSON Web Token (JWT) used as
            the subject for enforcing policies. If None, use
            `AuthConfig.claim_identity`.
        subject_prefix: Prefix added to the subject in policy rules (for example,
            `user:alice`), so that subjects cannot collide with role names.
            Must not be empty and must not overlap with `group:`, the prefix
            of group claim values.
        claim_groups: Claim of the validated JWT listing groups or
            entitlements of the subject (for example, `eduperson_entitlement`). If
            set, its values are used as additional subjects (roles) when
            enforcing policies, prefixed with `group:` unless
            `group_mapping` is set. Must not have surrounding whitespace, as
            the claim is looked up as written (the app refuses to start,
            `ValueError`). Trusted issuers may have a `claim_groups` of their
            own (`auth.issuers[].claim_groups`), which replaces this one for
            their tokens.
        group_mapping: Mapping of values of `claim_groups` to roles. If set,
            only mapped values are used as roles, unless
            `keep_group_subjects` is set. If it maps any value,
            `claim_groups` must be set (the app refuses to start,
            `ValueError`). Roles must not be roles of
            `resource_roles` (mapped roles apply to every resource) and must
            not start with `subject_prefix`, `group:` or `client:`.
        keep_group_subjects: Whether to also use all values of
            `claim_groups`, prefixed with `group:`, as subjects if
            `group_mapping` is set, i.e., in addition to the roles they are
            mapped to (for example, to grant resource-scoped roles to groups). Has
            no effect without `group_mapping`, as values are then always
            used as such.
        opt_in_roles: Roles (of `group_mapping`) that apply only to requests
            that ask for them in the header `opt_in_header` (for example, `admin`,
            so that admins act as regular users unless they opt in). Like
            mapped roles, they must not be `resource_roles` or start with a
            prefix of subjects. Asking
            for a role grants nothing that the token's groups do not
            entitle to. Roles of service clients (`client_mapping`) always
            apply, and rules must not grant opt-in roles (cf.
            :py:func:`foca.security.access_control.enforcement.grants_opt_in_role`
            and the guide on opt-in roles). Roles that no group is mapped
            to are allowed (for example, in the base config of an app, whose
            deployments set the mapping), but nobody can opt in to them; the
            app warns of them on startup. If empty (default), all mapped
            roles always apply.
        opt_in_header: Request header in which requests ask for opt-in
            roles, as a comma-separated list (for example, `X-Request-Roles:
            admin`). Must be a valid header name without `_` (which servers
            such as Gunicorn drop), other than `auth.on_behalf_of_header`.
        require_enforced: Refuse to start (`ValidationError`) if `enforce` isn't
            set, for apps that must not run without enforcing access control.
        required_roles: Roles that must exist: refuse to start (`ValueError`)
            if one isn't the role of `group_mapping` or `client_mapping`, of
            `resource_roles`, or granted by a rule of `policies`. Roles granted
            via stored policy rules aren't checked.
        require_admin: Refuse to start (`ValueError`) if no group (via
            `group_mapping`, with `claim_groups` set) or service client (via
            `client_mapping`) is mapped to the role `admin` and no rule of
            `policies` that applies grants it, instead of logging a warning.
            Roles granted via stored policy rules (for example, via the permissions
            API) are not checked.
        client_mapping: Mapping of service clients (client IDs of
            `AuthConfig.service_clients`) to roles. Requests with service
            tokens are enforced with the subject `client:<client ID>` and
            the role of the client, if mapped. Clients that are not service
            clients cannot be mapped. Roles are restricted as for
            `group_mapping`.
        resource_roles_cover_custom_methods: Whether resource-scoped roles also
            apply to custom methods of their resources (AIP-136), for example, to
            `/tasks/1:cancel` for a role on `/tasks/1`. Don't use it if
            identifiers of resources may contain `:`, as `/tasks/1:2` would
            then count as a custom method of `/tasks/1`.
        resource_roles_cover_subpaths: Whether resource-scoped roles (role
            definitions with three fields, for example, `g2 = _, _, _`) granted on
            a resource path also apply to its sub-paths (for example, a role on
            `/services/ABC` also applies to `/services/ABC/permissions`, but
            not to `/services/ABCD`). What a role may do on a sub-path is
            still decided by policy rules.
        resource_roles: Roles on resources that the resource ownership
            helpers (cf. :py:mod:`foca.security.access_control.ownership`)
            grant and revoke. Must contain `owner`, the role of the creator
            of a resource. Roles must be valid values of policy rules, must
            not be `admin` and must not start with `subject_prefix`,
            `group:` or `client:`.
        id_charset: Characters of generated policy rule identifiers. Only
            letters, digits, `-`, `.`, `_` and `~` are allowed, as
            identifiers are used in URL paths.
        id_length: Length of generated policy rule identifiers (4 to 64).
            Together with `id_charset`, it must allow for at least one
            million different identifiers.
            Identifiers supplied via `PUT /permissions/{id}` must have the
            same length and characters.
        self_service: Allow any authenticated subject to list and get the
            permissions that apply to them via the permissions API (rules
            whose subject is the prefixed subject, one of its roles from
            group claims, or `*`). Subjects allowed to list and get all
            permissions (for example, admins) still get all of them. Write
            operations are not affected.
        policies: Policy rules the app relies on, each given as its policy
            type followed by its values (for example, `["p", "*", "/pets", "GET"]`).
            Values may contain the placeholder `{base_path}`, replaced on
            startup by the base path of the app's API (with several APIs, a
            rule for each).
            If set, they are validated against the model on startup, and the
            stored rules set via the configuration are made to match them:
            missing rules are added, and rules removed from the
            configuration are removed. Configured rules cannot be changed or
            deleted via the permissions API. Other stored rules are kept. If
            not set, stored configured rules are removed on startup (with a
            warning); the app then refuses to start without the database, as
            with policies set. Given as a list, or as a mapping of names
            to rules (named rules), so that config overlays can add, change
            or remove single rules (cf.
            :py:class:`foca.config.config_parser.ConfigParser`); `None`
            values remove rules.
        policies_revision: Revision of `policies`, a number that grows with each
            release that changes them. If set, app instances with an older
            revision than the stored one, or none, don't change the stored rules
            on startup (with a warning), so that old instances restarting
            during a rolling upgrade don't bring back old rules. Without it,
            and if none is stored, the last instance to start wins.
        policies_force: Change the stored rules also if their revision is newer,
            for rollbacks; `policies_revision` becomes the stored revision.
        sync_policies_on_startup: Replace the stored configured rules with
            `policies` on startup. If `False`, run `foca sync-policies` instead (cf.
            :py:mod:`foca.cli`).
        users_migration: Command of the app's own migration that namespaces
            stored users, for example, `python -m my_app.namespace_users`, for
            apps that store users not only in policy rules. FOCA doesn't run
            it, but names it instead of `foca namespace-subjects` when it warns
            on startup of stored rules naming users of no trusted issuer. To
            be set by the app, not by its deployments.
        log_traffic: Whether requests to the permissions API and their
            responses are logged (cf.
            :py:func:`foca.utils.logging.log_traffic`).

    Attributes:
        enabled: Register access control.
        api_enabled: Whether the permissions API is registered.
        api_base_path: Base path of the default specification of the
            permissions API.
        api_refused_rules: Rules that the permissions API refuses.
        api_specs: Path to a custom API specification of the permissions
            API.
        api_swagger_ui: Serve the Swagger UI of the permissions API.
        api_serve_spec: Serve the API specification of the permissions API.
        db_name: Name of the database of the policy collection.
        collection_name: Name of the policy collection.
        model: Path to access control model configuration file.
        enforce: Enforce policies on all operations of the app's API specs
            that require authentication.
        claim_identity: JWT claim used as the subject for enforcing policies.
        subject_prefix: Prefix added to the subject in policy rules.
        claim_groups: JWT claim listing groups or entitlements of the subject.
        group_mapping: Mapping of values of `claim_groups` to roles.
        keep_group_subjects: Whether to also use values of `claim_groups`
            as subjects if `group_mapping` is set.
        opt_in_roles: Roles (of `group_mapping`) that apply only to
            requests that ask for them.
        opt_in_header: Request header in which requests ask for opt-in
            roles.
        require_enforced: Refuse to start if `enforce` isn't set.
        required_roles: Roles that must exist.
        resource_roles_cover_custom_methods: Whether resource-scoped roles apply
            to custom methods of their resources.
        require_admin: Refuse to start if no group, service client or
            configured policy rule is granted the role `admin`.
        client_mapping: Mapping of service clients to roles.
        resource_roles_cover_subpaths: Whether resource-scoped roles apply to
            sub-paths of the resource path they were granted on.
        resource_roles: Roles on resources managed by the resource ownership
            helpers.
        id_charset: Characters of generated policy rule identifiers.
        id_length: Length of generated policy rule identifiers.
        self_service: Allow subjects to list and get the permissions that
            apply to them.
        policies: Policy rules the app relies on, managed on startup, as a
            list (names of named rules are kept in `named_policies`). If not
            set, stored configured rules are removed on startup.
        policies_revision: Revision of `policies`.
        policies_force: Change the stored rules also if their revision is newer.
        sync_policies_on_startup: Replace the stored configured rules on startup.
        users_migration: Command of the app's own migration that namespaces
            stored users.
        log_traffic: Whether requests to the permissions API and their
            responses are logged.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> access_control = AccessControlConfig(
        ...     enabled=True,
        ...     db_name="access_control_db",
        ...     collection_name="policy_rules",
        ... )
        >>> access_control.enabled
        True
        >>> access_control.collection_name
        'policy_rules'
    """

    enabled: bool = False
    api_enabled: bool = True
    api_base_path: str = "/admin/access-control"
    api_refused_rules: RefusedRulesConfig = Field(default_factory=RefusedRulesConfig)
    api_specs: str | None = None
    api_swagger_ui: bool = False
    api_serve_spec: bool = False
    me_enabled: bool = False
    me_path: str = "/me"
    me_hook: str | None = None
    db_name: str = DEFAULT_ACCESS_CONTROL_DB_NAME
    collection_name: str = DEFAULT_ACCESS_CONTROL_COLLECTION_NAME
    model: str | None = Field(default=None, validate_default=True)
    enforce: bool = False
    claim_identity: str | None = None
    subject_prefix: str = "user:"
    claim_groups: str | None = None
    group_mapping: dict[str, str] | None = None
    keep_group_subjects: bool = False
    opt_in_roles: list[str] = []
    opt_in_header: str = "X-Request-Roles"
    require_enforced: bool = False
    required_roles: list[str] = Field(default_factory=list)
    resource_roles_cover_custom_methods: bool = False
    require_admin: bool = False
    client_mapping: dict[str, str] | None = None
    resource_roles_cover_subpaths: bool = True
    resource_roles: list[str] = Field(
        default_factory=lambda: [OWNER_ROLE, MAINTAINER_ROLE]
    )
    id_charset: str = DEFAULT_ID_CHARSET
    id_length: int = Field(default=DEFAULT_ID_LENGTH, ge=4, le=64)
    self_service: bool = False
    policies: list[list[str]] | None = None
    # In the range of MongoDB's integers; not `true` for 1
    policies_revision: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)
    policies_force: bool = False
    sync_policies_on_startup: bool = True
    users_migration: str | None = Field(default=None, min_length=1)
    log_traffic: bool = True
    # Database and collection names of the policy collection added by FOCA,
    # and whether FOCA also added the database; set on registration
    _registered_collection: tuple[str, str, bool] | None = PrivateAttr(default=None)
    # Named rules, if `policies` was given as named rules
    _named_policies: dict[str, list[str]] | None = PrivateAttr(default=None)

    @property
    def added_database(self) -> str | None:
        """Get the policy database that FOCA added to the app's databases.

        Returns:
            Name of the database (`db_name`), if registering access control
            added it to `db.dbs` because the app has no database of that
            name (e.g., without `db` section); otherwise `None`.
        """
        if self._registered_collection is None:
            return None
        db_name, _, added_db = self._registered_collection
        return db_name if added_db else None

    @model_validator(mode="wrap")
    @classmethod
    def named_policies_to_list(
        cls, data: Any, handler: ValidatorFunctionWrapHandler
    ) -> Any:
        """Convert named policy rules to a list, keeping their names.

        Args:
            data: Input data.
            handler: Validation handler.

        Returns:
            Validated access control configuration; named rules set to
            `None` are dropped.

        Raises:
            ValueError: Names of rules are not non-empty strings, or rules
                are not lists of strings.
        """
        named_policies: dict[str, list[str]] | None = None
        if isinstance(data, dict) and isinstance(data.get("policies"), dict):
            named: dict[str, list[str]] = {}
            for name, rule in data["policies"].items():
                if not isinstance(name, str) or not name:
                    raise ValueError(
                        f"Names of policy rules must be non-empty strings: {name!r}"
                    )
                if rule is None:
                    continue
                if not isinstance(rule, list) or not all(
                    isinstance(value, str) for value in rule
                ):
                    raise ValueError(f"Policy rule '{name}' must be a list of strings")
                named[name] = rule
            data = {**data, "policies": list(named.values())}
            named_policies = named
        model = handler(data)
        if named_policies is not None:
            model._named_policies = {
                name: list(rule) for name, rule in named_policies.items()
            }
        return model

    @property
    def named_policies(self) -> dict[str, list[str]] | None:
        """Named policy rules, if `policies` was given as named rules.

        `None` if the rules were given as a list, or if they were changed
        after validation, so that the names no longer apply.
        """
        named = self._named_policies
        if named is None or list(named.values()) != self.policies:
            return None
        return {name: list(rule) for name, rule in named.items()}

    @field_validator("api_base_path", "me_path")
    @classmethod
    def validate_access_control_path(cls, value: str, info: ValidationInfo) -> str:
        """Ensure that a path of the APIs of access control is usable.

        Args:
            value: Path.
            info: Information on the field.

        Returns:
            The path.

        Raises:
            ValueError: It is not an absolute path of at least one segment,
                without trailing slash or dot segments.
        """
        segments = value.split("/")[1:]
        if (
            not value.startswith("/")
            or not all(re.fullmatch(r"[A-Za-z0-9._~-]+", item) for item in segments)
            or {".", ".."} & set(segments)
        ):
            raise ValueError(
                f"'{info.field_name}' must be an absolute path of unreserved "
                "characters (e.g., '/admin/access-control'), without trailing "
                "slash or dot segments"
            )
        return value

    @field_validator("subject_prefix")
    @classmethod
    def validate_subject_prefix(cls, v: str) -> str:
        """Validate the subject prefix.

        Args:
            v: Subject prefix.

        Returns:
            Subject prefix.

        Raises:
            ValueError: The prefix is empty, so that subjects may collide with
                role names, or it overlaps with the prefix of group claim
                values (`group:`) or service clients (`client:`), so that
                subjects may collide with groups or clients.
        """
        if not v:
            raise ValueError(
                "'subject_prefix' must not be empty, as subjects could "
                "otherwise collide with role names"
            )
        for subject_type, prefix in SUBJECT_TYPE_PREFIXES.items():
            if prefix.startswith(v) or v.startswith(prefix):
                raise ValueError(
                    f"'subject_prefix' must not overlap with '{prefix}', as "
                    f"subjects could otherwise collide with {subject_type}s"
                )
        return v

    @model_validator(mode="after")
    def validate_require_enforced(self) -> Self:
        """Ensure that access control is enforced if that is required.

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: `require_enforced` is set, but `enforce` isn't.
        """
        if self.require_enforced and not self.enforce:
            raise ValueError(
                "'security.access_control.require_enforced' is set, but "
                "'security.access_control.enforce' isn't: this app must not run "
                "without enforcing access control"
            )
        return self

    @model_validator(mode="after")
    def validate_swagger_ui(self) -> Self:
        """Ensure that the specification is served if the Swagger UI is.

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: The permissions API is enabled and `api_swagger_ui`
                too, but `api_serve_spec` is set to `False` (the specification
                is served with the UI unless it is set).
        """
        if (
            self.api_enabled
            and self.api_swagger_ui
            and not self.api_serve_spec
            and "api_serve_spec" in self.model_fields_set
        ):
            raise ValueError(
                "The Swagger UI of the permissions API ('api_swagger_ui') "
                "needs the specification, so 'api_serve_spec' must not be "
                "disabled"
            )
        return self

    @model_validator(mode="after")
    def validate_mapped_roles(self) -> Self:
        """Ensure that mapped and opt-in roles are global roles.

        Also checks the opt-in roles, which may not be mapped yet (cf.
        `validate_opt_in_roles()`), as groups are to be mapped to them.

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: A role of `group_mapping`, `client_mapping` or
                `opt_in_roles` is one of `resource_roles`, so that the mapped
                groups or clients would have that role on every resource (a
                mapped role is a subject of its own, which matches the
                policy rules of the role on all resources), or it starts
                with `subject_prefix`, `group:` or `client:`, so that the
                mapped groups or clients would get the rights of that
                subject (and subjects always apply, also without opt-in).
        """
        prefixes = [self.subject_prefix, *SUBJECT_TYPE_PREFIXES.values()]
        for name, roles in (
            ("group_mapping", list((self.group_mapping or {}).values())),
            ("client_mapping", list((self.client_mapping or {}).values())),
            ("opt_in_roles", self.opt_in_roles),
        ):
            for role in roles:
                if role in self.resource_roles:
                    raise ValueError(
                        f"Roles of '{name}' must not include '{role}', a role "
                        "of 'resource_roles', as mapped subjects would "
                        "otherwise have that role on every resource"
                    )
                for prefix in prefixes:
                    if role.startswith(prefix):
                        raise ValueError(
                            f"Roles of '{name}' must not start with '{prefix}', "
                            "the prefix of subjects, as mapped subjects would "
                            "otherwise get the rights of that subject"
                        )
        return self

    @field_validator("opt_in_header")
    @classmethod
    def validate_opt_in_header(cls, v: str) -> str:
        """Validate the header of opt-in roles.

        Args:
            v: Header name.

        Returns:
            Header name.

        Raises:
            ValueError: The name is no valid header name (an HTTP token), or
                it contains `_`, as servers such as Gunicorn drop such
                headers.
        """
        if not HEADER_NAME.fullmatch(v) or "_" in v:
            raise ValueError(
                f"'opt_in_header' is no valid header name (without '_'): {v!r}"
            )
        return v

    @model_validator(mode="after")
    def validate_opt_in_roles(self) -> Self:
        """Ensure that opt-in roles apply only to requests that ask for them.

        Opt-in roles that no group is mapped to are allowed, for example, in the
        base config of an app whose deployments set `group_mapping`; nobody
        can opt in to them, and `Foca.create_app()` warns of them (cf.
        :py:func:`foca.security.access_control.register_access_control.check_opt_in_roles`).

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: A configured role rule of `policies` (`g`, also
                resource-scoped, for example, `g2`) grants an opt-in role (for example,
                `[g, "user:alice", admin]`), also to another opt-in role, as
                the role would then apply without asking for it.
        """
        # Imported here, as the access control package imports this module
        from foca.security.access_control.enforcement import (  # noqa: PLC0415
            grants_opt_in_role,
        )

        for rule in self.policies or []:
            if (
                len(rule) >= 3
                and rule[0].startswith("g")
                and grants_opt_in_role(rule[1], rule[2], self.opt_in_roles)
            ):
                raise ValueError(
                    f"Configured rules must not grant the opt-in role "
                    f"'{rule[2]}' ('opt_in_roles') to '{rule[1]}', as it would "
                    "then apply without asking for it: map groups to it "
                    "('group_mapping') instead"
                )
        return self

    @model_validator(mode="after")
    def validate_resource_roles(self) -> Self:
        """Validate the roles managed by the resource ownership helpers.

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: `resource_roles` does not contain `owner`, contains
                duplicates, `admin` (so that owners cannot grant admin
                rights on their resources), a role that is not a valid value
                of policy rules, or a role starting with `subject_prefix`,
                `group:` or `client:`, so that subjects granted the role
                would get the rights of that subject.
        """
        # Imported here, as the access control package imports this module
        from foca.security.access_control.foca_casbin_adapter.casbin_rule import (  # noqa: PLC0415
            validate_rule_value,
        )

        if OWNER_ROLE not in self.resource_roles:
            raise ValueError(f"'resource_roles' must contain '{OWNER_ROLE}'")
        if len(set(self.resource_roles)) != len(self.resource_roles):
            raise ValueError("'resource_roles' must not contain duplicates")
        if ADMIN_ROLE in self.resource_roles:
            raise ValueError(f"'resource_roles' must not contain '{ADMIN_ROLE}'")
        prefixes = [self.subject_prefix, *SUBJECT_TYPE_PREFIXES.values()]
        for role in self.resource_roles:
            try:
                validate_rule_value(role)
            except ValueError as exc:
                raise ValueError(f"Invalid role in 'resource_roles': {exc}") from exc
            for prefix in prefixes:
                if role.startswith(prefix):
                    raise ValueError(
                        f"Roles of 'resource_roles' must not start with "
                        f"'{prefix}', the prefix of subjects"
                    )
        return self

    @field_validator("id_charset")
    @classmethod
    def validate_id_charset(cls, v: str) -> str:
        """Validate the characters of policy rule identifiers.

        Args:
            v: Characters of policy rule identifiers.

        Returns:
            Characters of policy rule identifiers.

        Raises:
            ValueError: No characters are given, or characters other than
                letters, digits, `-`, `.`, `_` and `~` are given.
        """
        if not v:
            raise ValueError("'id_charset' must not be empty")
        if not set(v) <= set(f"{DEFAULT_ID_CHARSET}-._~"):
            raise ValueError(
                "'id_charset' may only contain letters, digits, '-', '.', '_' and '~'"
            )
        return v

    @model_validator(mode="after")
    def validate_id_space(self) -> Self:
        """Ensure that enough different identifiers can be generated.

        Returns:
            Validated access control configuration.

        Raises:
            ValueError: `id_charset` and `id_length` allow for fewer than
                `MIN_ID_SPACE` different identifiers, so that generating
                unique identifiers could fail.
        """
        if len(set(self.id_charset)) ** self.id_length < MIN_ID_SPACE:
            raise ValueError(
                "'id_charset' and 'id_length' must allow for at least "
                f"{MIN_ID_SPACE} different identifiers"
            )
        return self

    @field_validator("model", mode="before")
    @classmethod
    def validate_model_path(cls, v: str | None, info: ValidationInfo) -> str:
        """Validate the model path.

        Args:
            v: Model path.
            info: Validation info.

        Returns:
            Absolute model path as string; relative paths are resolved
            against the directory of the base config file, if available,
            otherwise against the current working directory. If no path is
            provided, return default model path. `foca:<file>` is one of the
            models that FOCA ships.

        Raises:
            ValueError: `foca:<file>` names no model that FOCA ships.
        """
        if v is None:
            return str(files(ACCESS_CONTROL_BASE_PATH).joinpath(DEFAULT_MODEL_FILE))
        if isinstance(v, str) and v.startswith(PACKAGED_MODEL_PREFIX):
            name = v.removeprefix(PACKAGED_MODEL_PREFIX)
            packaged = (
                DEFAULT_MODEL_FILE,
                RESOURCE_ROLE_MODEL_FILE,
                GRANTED_RIGHTS_MODEL_FILE,
            )
            if name not in packaged:
                raise ValueError(
                    f"'security.access_control.model': FOCA ships {packaged}, "
                    f"not '{name}'"
                )
            return str(files(ACCESS_CONTROL_BASE_PATH).joinpath(name))
        return str(_resolve_path(v, info))

    @field_validator("api_specs")
    @classmethod
    def validate_api_specs_path(cls, v: str | None, info: ValidationInfo) -> str | None:
        """Validate the path of the permissions API specification.

        Args:
            v: Path of the permissions API specification.
            info: Validation info.

        Returns:
            Absolute path as string, resolved like the model path, or `None`
            if not provided.
        """
        return None if v is None else str(_resolve_path(v, info))


class ServiceClientConfig(FOCABaseConfig):
    """Model for a service client, i.e., a client using its own tokens.

    Services call each other with OAuth 2.0 client-credentials tokens (for example,
    a workflow engine calling a task service), which represent the client,
    not a user, and have no user info. A token is a service token of a
    service client if it was issued by the client's `issuer` (its `iss`
    claim), to the client (its `client_id` claim, or `azp` without
    `client_id`, is `client_id`), and its subject (the claim configured as
    `AuthConfig.claim_identity`) is `subject`. Other tokens issued to the
    client (for example, for users, with their subjects) are user tokens. Check
    which claims your identity provider puts into client-credentials
    tokens, and set `subject` accordingly.

    Args:
        client_id: Client ID of the service client.
        issuer: Issuer of the client's service tokens (`iss` claim), one of
            the trusted `AuthConfig.issuers`, as client IDs are only unique
            per issuer. Required if several issuers are trusted; if `None`,
            the only trusted issuer.
        subject: Subject of the client's service tokens. If `None`, the
            client ID.
        on_behalf_of: Whether the client may name the user it acts for (cf.
            `AuthConfig.on_behalf_of_header` and
            :py:func:`foca.security.access_control.get_on_behalf_of_user`),
            for example, so that the app makes that user the owner of a resource
            the client creates. Such clients can also list the resources
            of any user they name (cf.
            :py:func:`foca.security.access_control.resource_filter`), so
            only allow fully trusted clients.

    Attributes:
        client_id: Client ID of the service client.
        issuer: Issuer of the client's service tokens.
        subject: Subject of the client's service tokens.
        on_behalf_of: Whether the client may name the user it acts for.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, or `client_id`, `issuer` or `subject` is empty.

    Examples:
        >>> client = ServiceClientConfig(client_id="conquest")
        >>> client.issuer is None and client.subject is None
        True
        >>> client.on_behalf_of
        False
    """

    client_id: str = Field(min_length=1)
    issuer: str | None = Field(default=None, min_length=1)
    subject: str | None = Field(default=None, min_length=1)
    on_behalf_of: bool = False


_NAMESPACE_FORBIDDEN = frozenset(f"{NAMESPACE_SEPARATOR},\r\n")

MAX_NAMESPACE_LENGTH = 256
"""Maximum length of namespaces of issuers, so that namespaced subjects fit
into policy rules (1024 characters per value)."""


def _check_userinfo_claims(claims: list[str]) -> list[str]:
    """Ensure that claims identifying clients are not added from user info.

    Args:
        claims: Claims to add from user info.

    Returns:
        Claims to add from user info.

    Raises:
        ValueError: `client_id` or `azp` is to be added, so that user info
            could make tokens appear to be obtained by other clients (e.g.,
            by service clients).
    """
    # Client claims as per `foca.security.auth.CLIENT_CLAIMS` (import cycle)
    client_claims = sorted({"client_id", "azp"} & set(claims))
    if client_claims:
        raise ValueError(
            "Claims identifying the client that obtained a token cannot be "
            f"added from user info: {', '.join(client_claims)}"
        )
    return claims


class IssuerConfig(FOCABaseConfig):
    """Model for configuring a trusted token issuer.

    Plain URLs in `AuthConfig.issuers` stand for issuers with the default
    settings.

    Args:
        issuer: Issuer, i.e., value of the `iss` claim of its tokens.
        namespace: Namespace of the subjects of the issuer's tokens, as
            `<namespace>|<subject>` (cf.
            :py:func:`foca.security.auth.namespace_subject`), so that equal
            subjects of different issuers are different users, also if
            only one issuer is trusted, so that trusting another one later
            changes no stored subject. If `None` (default), the issuer. An
            empty value keeps the issuer's subjects bare, for example, for an app
            whose subjects were stored bare up to FOCA 0.22, so that they
            stay valid without moving data; an explicit opt-out for existing
            deployments, to be reconsidered for FOCA 1.0. At most one issuer
            may keep its subjects bare. Must
            not contain `|`, commas or line breaks, and must have at most
            256 characters (`MAX_NAMESPACE_LENGTH`), so that namespaced
            subjects fit into policy rules; set it if the issuer doesn't
            meet these requirements.
        audience: Accepted audiences of the issuer's tokens (cf.
            `AuthConfig.audience`). If `None` (default),
            `AuthConfig.audience` applies.
        claim_groups: Claim of the issuer's tokens listing groups or
            entitlements of the subject (cf.
            `AccessControlConfig.claim_groups`). If `None` (default),
            `AccessControlConfig.claim_groups` applies. An empty value
            takes no groups from the issuer's tokens, for example, for an issuer
            trusted for login only, whose group claim values could collide
            with those of other issuers.
        userinfo_claims: Claims to add from the issuer's user info if its
            tokens lack them (cf. `AuthConfig.userinfo_claims`). If `None`
            (default), `AuthConfig.userinfo_claims` applies; an empty list
            adds none.

    Attributes:
        issuer: Issuer.
        namespace: Namespace of the subjects of the issuer's tokens.
        audience: Accepted audiences of the issuer's tokens.
        claim_groups: Claim of the issuer's tokens listing groups.
        userinfo_claims: Claims to add from the issuer's user info.

    Raises:
        pydantic.ValidationError: The class was instantiated with an illegal
            data type, `issuer` is empty, `namespace` contains `|`, a comma
            or a line break or is too long, `audience` is empty or has blank
            audiences, `claim_groups` has surrounding whitespace,
            or `userinfo_claims` contain `client_id` or `azp`.

    Examples:
        >>> conf = IssuerConfig(issuer="https://login.example.org/", namespace="ls")
        >>> conf.namespace, conf.audience
        ('ls', None)
    """

    issuer: str = Field(min_length=1)
    namespace: str | None = Field(default=None, max_length=MAX_NAMESPACE_LENGTH)
    audience: list[str] | None = Field(default=None, min_length=1)
    claim_groups: str | None = None
    userinfo_claims: list[str] | None = None

    @field_validator("audience")
    @classmethod
    def validate_audience(cls, v: list[str] | None) -> list[str] | None:
        """Ensure that audiences are not blank.

        Args:
            v: Audiences.

        Returns:
            Audiences.

        Raises:
            ValueError: An audience is blank.
        """
        if v is not None and not all(aud.strip() for aud in v):
            raise ValueError(f"Audiences of issuers must not be blank: {v!r}")
        return v

    @field_validator("claim_groups")
    @classmethod
    def validate_claim_groups(cls, v: str | None) -> str | None:
        """Ensure that the group claim can be looked up as written.

        Args:
            v: Group claim.

        Returns:
            Group claim.

        Raises:
            ValueError: The claim has surrounding whitespace, so that users
                would have no groups.
        """
        if v is not None and v != v.strip():
            raise ValueError(
                f"Group claims of issuers must not have surrounding whitespace: {v!r}"
            )
        return v

    @field_validator("userinfo_claims")
    @classmethod
    def validate_userinfo_claims(cls, v: list[str] | None) -> list[str] | None:
        """Ensure that claims identifying clients are not added from user info.

        Args:
            v: Claims to add from user info.

        Returns:
            Claims to add from user info.

        Raises:
            ValueError: `client_id` or `azp` is to be added (cf.
                `AuthConfig.validate_userinfo_claims`).
        """
        return None if v is None else _check_userinfo_claims(v)

    @field_validator("namespace")
    @classmethod
    def validate_namespace(cls, v: str | None) -> str | None:
        """Ensure that namespaced subjects cannot collide.

        Args:
            v: Namespace.

        Returns:
            Namespace.

        Raises:
            ValueError: The namespace contains `|`, the separator of
                namespaced subjects, a comma or a line break, which policy
                rules do not allow.
        """
        if v is not None and set(v) & _NAMESPACE_FORBIDDEN:
            raise ValueError(
                "Namespaces of issuers must not contain '|', commas or line "
                f"breaks: {v!r}"
            )
        return v


class AuthConfig(FOCABaseConfig):
    """Model for configuring JSON Web Token (JWT)-based authorization.

    Bearer tokens are only accepted if issued by one of the trusted
    `issuers`. They are verified locally with the issuer's public keys,
    obtained via OpenID Connect discovery, and, if `validate_userinfo` is
    set, additionally via the issuer's user info endpoint.

    Which operations require a bearer token is defined by the security
    requirements of the operations in the API specifications (for example, via
    `x-bearerInfoFunc: foca.security.auth.validate_token`).

    Args:
        issuers: Trusted token issuers, i.e., values of the `iss` claim of
            accepted tokens, as URLs or with settings of their own (cf.
            :py:class:`IssuerConfig`). Tokens of other issuers are rejected
            without contacting them. If empty, all tokens are rejected.
            Subjects are namespaced by issuer (cf.
            `IssuerConfig.namespace`), also with a single issuer; issuers
            must have different namespaces, and at most one may keep its
            subjects bare.
        add_key_to_claims: Whether to add the identity provider's public key
            that the token was verified with, in PEM format, to the claims.
        allow_expired: Allow/disallow expired JWTs. If ``False``, a ``401``
            authorization error is raised in response to a request containing
            an expired JWT.
        audience: List of audiences that the app identifies itself with.
            JWTs whose `aud` claim does not contain any of them are rejected.
            Required if `issuers` are set, unless `verify_audience` is
            ``False`` or all issuers have an `audience` of their own (cf.
            :py:class:`IssuerConfig`), which replaces this one for their
            tokens.
        verify_audience: Whether to validate the audience of JWTs. If
            ``False``, tokens that trusted issuers issued for other services
            are accepted, too; only disable it if the issuer does not include
            the app in the audience of its tokens, or if `clients` are
            restricted instead.
        token_types: Accepted values of the `typ` header of JWTs, compared
            case-insensitively. By default, only OAuth 2.0 access tokens as
            per RFC 9068 (`at+jwt` or `application/at+jwt`) are accepted, so
            that other JWTs of trusted issuers, such as ID tokens, cannot be
            used as access tokens. Required unless `verify_token_type` is
            ``False``.
        verify_token_type: Whether to validate the type of JWTs. If
            ``False``, JWTs with any or no `typ` header are accepted; only
            disable it if the issuer does not set the `typ` header of its
            access tokens.
        clients: Accepted clients, i.e., IDs of the clients that obtained
            the tokens, as per the `client_id` claim (RFC 9068) of JWTs or,
            if they have none, the `azp` claim (OpenID Connect), compared
            exactly. If set, JWTs of other clients, and JWTs with neither
            claim, are rejected, for example, so that a service behind a gateway
            accepts only tokens obtained by the gateway. Can be used in
            addition to `audience`, or instead of it with `verify_audience`
            set to ``False``. Client IDs are matched for all trusted
            `issuers`, so with several issuers, make sure that the listed
            IDs cannot be claimed by clients of another issuer. If ``None``,
            clients are not restricted.
        claim_identity: The JWT claim used to identify the sender. Tokens
            without this claim are rejected.
        algorithms: Lists the JWT-signing algorithms supported by the app.
        validate_userinfo: Whether to additionally validate tokens via the
            issuer's user info endpoint, which needs to report the token's
            subject.
        userinfo_claims: Claims to add from the issuer's user info endpoint
            if the token lacks them, for example, `eduperson_entitlement`, for
            access control based on group claims (cf.
            `access_control.claim_groups`) with identity providers that
            only provide them via user info. Claims of the token are never
            replaced. The user info needs to report the token's subject; it
            is cached per token for `userinfo_cache_ttl` seconds (unless
            `validate_userinfo` is set), but not beyond the token's expiry.
            The claims `client_id` and `azp` cannot be added, as they
            identify the client that obtained the token (cf. `clients` and
            `service_clients`). Issuers may have `userinfo_claims` of their
            own (cf. :py:class:`IssuerConfig`), which replace these for their
            tokens.
        timeout: Timeout (in seconds) for requests to identity providers.
        cache_ttl: Time (in seconds) for which identity providers' discovery
            documents and public keys, and user info, are cached.
        userinfo_cache_ttl: Time (in seconds) for which user info is cached.
            If `None`, `cache_ttl`. Each process caches separately, so a
            change of a user's groups can take this long to apply, at
            different times in different processes.
        service_clients: Service clients, whose client-credentials tokens
            (service tokens) represent the client, not a user (cf.
            :py:class:`ServiceClientConfig`). No user info is requested for
            service tokens (neither for `userinfo_claims` nor for
            `validate_userinfo`), and access control enforces policies on
            them with the subject `client:<client ID>` (cf.
            `AccessControlConfig.client_mapping`). Client IDs must be unique.
        on_behalf_of_header: Request header in which service clients allowed
            to (cf. `ServiceClientConfig.on_behalf_of`) name the user they
            act for (for example, `X-On-Behalf-Of`). If `None`, only the app can
            pass a named user (for example, from a request field) to
            :py:func:`foca.security.access_control.get_on_behalf_of_user`.
        reject_invalid_tokens: Whether to reject invalid tokens (`401`, with
            an RFC 6750 challenge) also on operations with optional
            authentication, where they are otherwise handled as anonymous.
            Requests without a token stay anonymous.

    Attributes:
        issuers: Trusted token issuers.
        add_key_to_claims: Whether to add the identity provider's public key
            that the token was verified with, in PEM format, to the claims.
        allow_expired: Allow/disallow expired JWTs.
        audience: List of audiences that the app identifies itself with.
        verify_audience: Whether to validate the audience of JWTs.
        token_types: Accepted values of the `typ` header of JWTs.
        verify_token_type: Whether to validate the type of JWTs.
        clients: Accepted clients, i.e., IDs of the clients that obtained
            the tokens.
        claim_identity: The JWT claim used to identify the sender.
        algorithms: Lists the JWT-signing algorithms supported by the app.
        validate_userinfo: Whether to additionally validate tokens via the
            issuer's user info endpoint.
        userinfo_claims: Claims to add from the issuer's user info endpoint
            if the token lacks them.
        timeout: Timeout (in seconds) for requests to identity providers.
        cache_ttl: Time (in seconds) for which identity providers' discovery
            documents and public keys, and user info, are cached.
        userinfo_cache_ttl: Time (in seconds) for which user info is cached.
        service_clients: Service clients.
        on_behalf_of_header: Request header in which service clients name
            the user they act for.
        reject_invalid_tokens: Whether to reject invalid tokens also on
            operations with optional authentication.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, `issuers` are set without `audience` while
            `verify_audience` is ``True``, `token_types` are empty while
            `verify_token_type` is ``True``, `clients` are set but empty
            (or blank), client IDs of `service_clients` are not unique,
            service clients are not among the accepted `clients`, the
            issuer of a service client is not trusted or, with several
            trusted `issuers`, not set, `userinfo_claims` contain
            `client_id` or `azp`, an issuer is listed with different
            settings, or issuers have the same namespace (also none).

    Examples:
        >>> auth = AuthConfig(
        ...     issuers=["https://login.example.org/oidc/"],
        ...     audience=["my-app"],
        ... )
        >>> auth.audience
        ['my-app']
        >>> auth.algorithms
        ['RS256']
        >>> auth.token_types
        ['at+jwt', 'application/at+jwt']
    """

    issuers: Sequence[str | IssuerConfig] = []
    add_key_to_claims: bool = True
    allow_expired: bool = False
    audience: list[str] | None = None
    verify_audience: bool = True
    token_types: list[str] = ["at+jwt", "application/at+jwt"]
    verify_token_type: bool = True
    clients: list[str] | None = None
    claim_identity: str = "sub"
    algorithms: list[str] = ["RS256"]
    validate_userinfo: bool = False
    userinfo_claims: list[str] = []
    timeout: float = Field(default=10, gt=0)
    cache_ttl: float = Field(default=300, ge=0)
    userinfo_cache_ttl: float | None = Field(default=None, ge=0)
    service_clients: list[ServiceClientConfig] = []
    on_behalf_of_header: str | None = Field(default=None, min_length=1)
    reject_invalid_tokens: bool = False
    # Whether warnings about the settings were logged, i.e., on the first
    # token validation
    _warnings_logged: bool = PrivateAttr(default=False)

    @field_validator("userinfo_claims")
    @classmethod
    def validate_userinfo_claims(cls, v: list[str]) -> list[str]:
        """Ensure that claims identifying clients are not added from user info.

        Args:
            v: Claims to add from user info.

        Returns:
            Claims to add from user info.

        Raises:
            ValueError: `client_id` or `azp` is to be added, so that user
                info could make tokens appear to be obtained by other
                clients (e.g., by service clients).
        """
        return _check_userinfo_claims(v)

    @field_validator("service_clients")
    @classmethod
    def validate_service_clients(
        cls, v: list[ServiceClientConfig]
    ) -> list[ServiceClientConfig]:
        """Ensure that service clients are unique.

        Args:
            v: Service clients.

        Returns:
            Service clients.

        Raises:
            ValueError: Several service clients have the same client ID.
        """
        client_ids = [client.client_id for client in v]
        duplicates = sorted({c for c in client_ids if client_ids.count(c) > 1})
        if duplicates:
            raise ValueError(f"Duplicate service clients: {', '.join(duplicates)}")
        return v

    @model_validator(mode="after")
    def validate_audience(self) -> Self:
        """Require an audience for trusted issuers, unless opted out.

        Returns:
            Model instance.

        Raises:
            ValueError: Trusted issuers are set without audience (or with
                blank audiences), and audience validation is not disabled.
        """
        has_audience = bool(self.audience) and all(
            aud.strip() for aud in self.audience or []
        )
        # Issuers with audiences of their own need no global one
        without_audience = [
            issuer
            for issuer, conf in self.get_issuer_configs().items()
            if conf.audience is None
        ]
        if without_audience and self.verify_audience and not has_audience:
            raise ValueError(
                "Trusted token issuers require an audience "
                f"({', '.join(without_audience)} have none of their own): "
                "set `security.auth.audience` (or `audience` of each of "
                "`security.auth.issuers`) to the (non-blank) audiences that "
                "the issuers put into the `aud` claim of tokens for the app "
                "(e.g., its client ID), or set "
                "`security.auth.verify_audience: false` to accept tokens for "
                "any audience, preferably restricting the clients that "
                "obtained them via `security.auth.clients` instead (accepting "
                "tokens of any client is not recommended)."
            )
        return self

    @model_validator(mode="after")
    def validate_clients(self) -> Self:
        """Require non-blank client IDs if clients are restricted.

        Returns:
            Model instance.

        Raises:
            ValueError: Clients are set but empty, or a client ID is blank.
        """
        if self.clients is not None and not (
            self.clients and all(client.strip() for client in self.clients)
        ):
            raise ValueError(
                "Restricting clients requires client IDs: set "
                "`security.auth.clients` to the (non-blank) IDs of the clients "
                "whose tokens the app accepts (`client_id` claim, or `azp` claim "
                "if there is none), or omit it to accept tokens of any client."
            )
        return self

    @property
    def issuer_urls(self) -> list[str]:
        """Trusted issuers, without duplicates, in the order of `issuers`."""
        return list(
            dict.fromkeys(
                entry if isinstance(entry, str) else entry.issuer
                for entry in self.issuers
            )
        )

    def get_issuer_configs(self) -> dict[str, IssuerConfig]:
        """Get the settings of the trusted issuers.

        Computed from `issuers` on each call (a few entries). Changes of
        `issuers` after validation are not validated.

        Returns:
            Settings of each trusted issuer, in the order of `issuers`; plain
            URLs with the default settings.

        Raises:
            ValueError: An issuer is listed with different settings.
        """
        settings: dict[str, IssuerConfig] = {}
        for entry in self.issuers:
            conf = IssuerConfig(issuer=entry) if isinstance(entry, str) else entry
            if settings.setdefault(conf.issuer, conf) != conf:
                raise ValueError(
                    f"Issuer '{conf.issuer}' is listed with different settings "
                    "(`security.auth.issuers`)"
                )
        return settings

    def get_audience(self, issuer: str) -> list[str] | None:
        """Get the accepted audiences of the tokens of an issuer.

        Args:
            issuer: Issuer.

        Returns:
            The issuer's `audience`, or `AuthConfig.audience` if unset or
            the issuer is not trusted.
        """
        conf = self.get_issuer_configs().get(issuer)
        if conf is None or conf.audience is None:
            return self.audience
        return conf.audience

    def get_userinfo_cache_ttl(self) -> float:
        """Get the time for which user info is cached.

        Returns:
            `userinfo_cache_ttl`, or `cache_ttl` if unset.
        """
        if self.userinfo_cache_ttl is None:
            return self.cache_ttl
        return self.userinfo_cache_ttl

    def get_userinfo_claims(self, issuer: str) -> list[str]:
        """Get the claims to add from the user info of an issuer.

        Args:
            issuer: Issuer.

        Returns:
            The issuer's `userinfo_claims`, or `AuthConfig.userinfo_claims` if unset or
            the issuer is not trusted.
        """
        conf = self.get_issuer_configs().get(issuer)
        if conf is None or conf.userinfo_claims is None:
            return self.userinfo_claims
        return conf.userinfo_claims

    def get_namespaces(self) -> dict[str, str | None]:
        """Get the namespaces of the subjects of the trusted issuers.

        Computed from `issuers` on each call (a few entries). Changes of
        `issuers` after validation are not validated.

        Returns:
            Namespace of each trusted issuer, in the order of `issuers`: its
            `namespace`, by default the issuer; `None` if its subjects are
            bare (an empty namespace).

        Raises:
            ValueError: An issuer is listed with different settings.
        """
        return {
            issuer: issuer if conf.namespace is None else (conf.namespace or None)
            for issuer, conf in self.get_issuer_configs().items()
        }

    @model_validator(mode="after")
    def validate_issuer_namespaces(self) -> Self:
        """Ensure that subjects of different issuers cannot collide.

        Returns:
            Model instance.

        Raises:
            ValueError: An issuer is listed with different settings, an
                issuer whose namespace defaults to the issuer contains `|`,
                a comma or a line break, or is longer than
                `MAX_NAMESPACE_LENGTH`, issuers share a namespace, or more
                than one issuer keeps its subjects bare.
        """
        seen: dict[str | None, str] = {}
        for issuer, namespace in self.get_namespaces().items():
            if namespace == issuer and set(issuer) & _NAMESPACE_FORBIDDEN:
                raise ValueError(
                    f"Issuer '{issuer}' contains '|', a comma or a line break, "
                    "so it cannot be the namespace of its subjects: set "
                    "`security.auth.issuers[].namespace`"
                )
            if namespace == issuer and len(issuer) > MAX_NAMESPACE_LENGTH:
                raise ValueError(
                    f"Issuer '{issuer}' is longer than {MAX_NAMESPACE_LENGTH} "
                    "characters, so it cannot be the namespace of its subjects: "
                    "set a shorter `security.auth.issuers[].namespace`"
                )
            if namespace in seen:
                what = "bare subjects" if namespace is None else "namespace"
                raise ValueError(
                    f"Issuers '{seen[namespace]}' and '{issuer}' have the same "
                    f"{what}, so their subjects could collide: set different "
                    "`security.auth.issuers[].namespace`"
                )
            seen[namespace] = issuer
        return self

    @model_validator(mode="after")
    def validate_service_client_issuers(self) -> Self:
        """Require trusted issuers of service clients.

        Returns:
            Model instance.

        Raises:
            ValueError: The issuer of a service client is not a trusted
                issuer, or several issuers are trusted and the issuer of a
                service client is not set.
        """
        issuers = self.issuer_urls
        several_issuers = len(issuers) > 1
        for client in self.service_clients:
            if client.issuer is None:
                if several_issuers:
                    raise ValueError(
                        f"Service client '{client.client_id}' needs an issuer: "
                        "with several trusted issuers, set "
                        "`security.auth.service_clients[].issuer` to the issuer "
                        "of its service tokens, as client IDs are only unique "
                        "per issuer."
                    )
            elif client.issuer not in issuers:
                raise ValueError(
                    f"Issuer of service client '{client.client_id}' is not "
                    "trusted: set `security.auth.service_clients[].issuer` to "
                    "one of `security.auth.issuers`."
                )
        return self

    @model_validator(mode="after")
    def validate_service_clients_accepted(self) -> Self:
        """Require service clients to be accepted if clients are restricted.

        Returns:
            Model instance.

        Raises:
            ValueError: Clients are restricted, but service clients are not
                among the accepted clients.
        """
        if self.clients is None:
            return self
        missing = [
            client.client_id
            for client in self.service_clients
            if client.client_id not in self.clients
        ]
        if missing:
            raise ValueError(
                "Service clients must be accepted clients: add "
                f"{', '.join(missing)} to `security.auth.clients`, so that "
                "their tokens are accepted."
            )
        return self

    @model_validator(mode="after")
    def validate_token_types(self) -> Self:
        """Require token types for token type validation, unless opted out.

        Returns:
            Model instance.

        Raises:
            ValueError: Token types are empty (or blank) while token type
                validation is not disabled.
        """
        has_token_types = bool(self.token_types) and all(
            typ.strip() for typ in self.token_types
        )
        if self.verify_token_type and not has_token_types:
            raise ValueError(
                "Token type validation requires token types: set "
                "`security.auth.token_types` to the (non-blank) values of the "
                "`typ` header of accepted tokens (default: `at+jwt` and "
                "`application/at+jwt`, i.e., OAuth 2.0 access tokens as per "
                "RFC 9068), or set `security.auth.verify_token_type: false` to "
                "accept tokens of any type (not recommended)."
            )
        return self


class CORSConfig(FOCABaseConfig):
    """Model for Cross Origin Resource Sharing (CORS) configuration.

    Field names follow Starlette's `CORSMiddleware`. By default, requests
    from any origin are allowed, without credentials.

    Args:
        enabled: Enable/disable CORS for the application.
        allow_origins: Origins allowed to make cross-origin requests (for example,
            ``https://example.org``), or ``*`` for any origin.
        allow_methods: HTTP methods allowed in cross-origin requests.
        allow_headers: Request headers allowed in cross-origin requests, or
            ``*`` for any header.
        expose_headers: Response headers exposed to the browser.
        allow_credentials: Whether cross-origin requests may include
            credentials (for example, cookies). Requires explicit `allow_origins`.
        max_age: Time (in seconds) for which browsers may cache preflight
            responses. If ``None``, no `Access-Control-Max-Age` header is
            sent.

    Attributes:
        enabled: Enable/disable CORS for the application.
        allow_origins: Origins allowed to make cross-origin requests.
        allow_methods: HTTP methods allowed in cross-origin requests.
        allow_headers: Request headers allowed in cross-origin requests.
        expose_headers: Response headers exposed to the browser.
        allow_credentials: Whether cross-origin requests may include
            credentials.
        max_age: Time (in seconds) for which browsers may cache preflight
            responses.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, or credentials are allowed for any origin.

    Examples:
        >>> cors = CORSConfig(
        ...     allow_origins=["https://example.org"],
        ...     allow_credentials=True,
        ... )
        >>> cors.allow_origins
        ['https://example.org']
        >>> cors.allow_headers
        ['*']
    """

    enabled: bool = True
    allow_origins: list[str] = ["*"]
    allow_methods: list[str] = [
        "GET",
        "HEAD",
        "POST",
        "OPTIONS",
        "PUT",
        "PATCH",
        "DELETE",
    ]
    allow_headers: list[str] = ["*"]
    expose_headers: list[str] = []
    allow_credentials: bool = False
    max_age: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_credentials(self) -> Self:
        """Ensure that credentials are not allowed for any origin.

        Returns:
            Validated CORS configuration.

        Raises:
            ValueError: Credentials are allowed for any origin (``*``), which
                would let any website make authenticated requests on behalf
                of users.
        """
        if self.allow_credentials and "*" in self.allow_origins:
            raise ValueError(
                "'allow_credentials' requires explicit 'allow_origins' instead of '*'"
            )
        return self


class SecurityConfig(FOCABaseConfig):
    """Model for list the Security configuration.

    Args:
        access_control: Config parameters for Access Control.
        auth: Config parameters for JSON Web Token (JWT) validation.
        cors: Config parameters for CORS.

    Attributes:
        access_control: Config parameters for Access Control.
        auth: Config parameters for JSON Web Token (JWT) validation.
        cors: Config parameters for CORS.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, access control options are set while access control
            is not enabled, or access control is enabled without trusted
            token issuers.

    Examples:
        >>> security = SecurityConfig(cors=CORSConfig(enabled=False))
        >>> security.cors.enabled
        False
        >>> security.access_control.enabled
        False
    """

    access_control: AccessControlConfig = AccessControlConfig()
    auth: AuthConfig = AuthConfig()
    cors: CORSConfig = CORSConfig()

    @model_validator(mode="after")
    def validate_access_control(self) -> Self:
        """Ensure that access control settings are consistent.

        Returns:
            Validated security configuration.

        Raises:
            ValueError: Access control options are set while access control
                is not enabled, in which case they would not take effect
                (e.g., policies would not be enforced), access control is
                enabled without trusted token issuers, in which case all
                requests to the permissions API and to enforced operations
                would be rejected, clients that are not service clients
                are mapped to roles, or the header of opt-in roles is that
                of service clients acting for users.
        """
        access_control = self.access_control
        if not access_control.enabled:
            options = [
                name
                for name, value in [
                    ("enforce", access_control.enforce),
                    ("api_specs", access_control.api_specs),
                    ("self_service", access_control.self_service),
                    ("me_enabled", access_control.me_enabled),
                    ("me_hook", access_control.me_hook),
                    ("me_path", "me_path" in access_control.model_fields_set),
                    ("api_enabled", not access_control.api_enabled),
                    (
                        "api_base_path",
                        access_control.api_base_path
                        != AccessControlConfig.model_fields["api_base_path"].default,
                    ),
                    ("api_refused_rules", access_control.api_refused_rules.has_rules),
                    ("policies", access_control.policies),
                    ("policies_revision", access_control.policies_revision is not None),
                    ("policies_force", access_control.policies_force),
                    ("client_mapping", access_control.client_mapping),
                    ("require_admin", access_control.require_admin),
                    ("require_enforced", access_control.require_enforced),
                    ("required_roles", access_control.required_roles),
                    (
                        "resource_roles_cover_custom_methods",
                        access_control.resource_roles_cover_custom_methods,
                    ),
                ]
                if value
            ]
            if options:
                raise ValueError(
                    "Access control options require "
                    f"'access_control.enabled': {', '.join(options)}"
                )
        elif not self.auth.issuers:
            raise ValueError(
                "'access_control.enabled' requires trusted token issuers "
                "('auth.issuers')"
            )
        on_behalf_of = self.auth.on_behalf_of_header
        if (
            access_control.opt_in_roles
            and on_behalf_of is not None
            and on_behalf_of.lower() == access_control.opt_in_header.lower()
        ):
            raise ValueError(
                "'access_control.opt_in_header' must differ from "
                "'auth.on_behalf_of_header'"
            )
        service_clients = {client.client_id for client in self.auth.service_clients}
        unknown = sorted(set(access_control.client_mapping or {}) - service_clients)
        if unknown:
            raise ValueError(
                "'access_control.client_mapping' maps clients that are not "
                f"service clients ('auth.service_clients'): {', '.join(unknown)}"
            )
        return self


class IndexConfig(FOCABaseConfig):
    """Model for configuring indexes for a MongoDB collection.

    Args:
        keys: A key-direction dictionary indicating the field to be indexed
            and the sort order of that index.
        options: A dictionary of any additional index creation options. cf.:
            https://pymongo.readthedocs.io/en/3.10.1/api/pymongo/collection.html

    Attributes:
        keys: A key-direction dictionary indicating the field to be indexed
            and the sort order of that index.
        options: A dictionary of any additional index creation options. cf.:
            https://pymongo.readthedocs.io/en/3.10.1/api/pymongo/collection.html

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> index = IndexConfig(keys={"name": -1}, options={"unique": True})
        >>> index.keys
        [('name', -1)]
        >>> index.options
        {'unique': True}
    """

    keys: dict[str, Any] | list[tuple[Any, ...]] | None = None
    options: dict[str, Any] = {}

    @field_validator("keys", mode="after")
    @classmethod
    def keys_to_list(
        cls, v: dict[str, Any] | list[tuple[Any, ...]] | None
    ) -> dict[str, Any] | list[tuple[Any, ...]] | None:
        """Convert a dictionary of keys into a list of tuples."""
        if v is not None and isinstance(v, dict):
            v = [(key, val) for key, val in v.items()]
        return v


class CollectionConfig(FOCABaseConfig):
    """Model for configuring a MongoDB collection.

    Args:
        indexes: An index configuration object.
        client: Client connected to collection. Most likely populated through
            the code, not during setup.

    Attributes:
        indexes: An index configuration object.
        client: Client connected to collection. Most likely populated through
            the code, not during setup.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> collection = CollectionConfig(
        ...     indexes=[IndexConfig(keys={"last_name": 1})],
        ... )
        >>> collection.indexes[0].keys
        [('last_name', 1)]
    """

    indexes: list[IndexConfig] | None = None
    # Not in `repr()` and dumps: the repr of clients shows their credentials
    client: collection.Collection[dict[str, Any]] | None = Field(
        default=None, repr=False, exclude=True
    )


class DBConfig(FOCABaseConfig):
    """Model for configuring a MongoDB database.

    Args:
        collections: Mapping of collection names (keys) and configuration
            objects (values).
        client: Client connected to database. Most likely populated through the
            code, not during setup.

    Attributes:
        collections: Mapping of collection names (keys) and configuration
            objects (values).
        client: Client connected to database. Most likely populated through the
            code, not during setup.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> db = DBConfig(
        ...     collections={
        ...         "my_collection": CollectionConfig(
        ...             indexes=[IndexConfig(keys={"last_name": 1})],
        ...         ),
        ...     },
        ... )
        >>> list(db.collections)
        ['my_collection']
    """

    collections: dict[str, CollectionConfig] | None = None
    # Not in `repr()` and dumps: the repr of clients shows their credentials
    client: database.Database[dict[str, Any]] | None = Field(
        default=None, repr=False, exclude=True
    )


# Options of a MongoDB client, as far as they can be set in configuration files
ClientOptions = dict[str, str | int | float | bool | SecretStr]
# Lowercase names of options of MongoDB clients that hold secrets
_SECRET_CLIENT_OPTIONS = frozenset(
    {"authmechanismproperties", "tlscertificatekeyfilepassword"}
)
# Longest name of an app that PyMongo accepts
MAX_MONGO_APPNAME_BYTES = 128


class MongoConfig(FOCABaseConfig):
    """Model for a MongoDB instance attached to a Flask/Connexion app.

    Args:
        host: Host at which the database is exposed.
        port: Port at which the database is exposed.
        dbs: Mapping of database names (keys) and configuration objects
            (values).
        client_options: Options of the MongoDB client (PyMongo's names, for example,
            `maxPoolSize`), passed to `MongoClient`, which fails on unknown
            ones. By default, `serverSelectionTimeoutMS` and `connectTimeoutMS`
            are 5000, and `appname` is the identifier of the service info or
            else the name of its package. Options in `MONGO_URI` win, with a
            warning. Not `host`, `port` and `connect`, which FOCA sets, and not
            `username` and `password`, which belong in `MONGO_USERNAME` and
            `MONGO_PASSWORD` or `MONGO_URI`. String values of `authMechanismProperties`
            and `tlsCertificateKeyFilePassword` become
            :py:class:`pydantic.SecretStr`.
        create_indexes_on_startup: Create the configured indexes on startup. If
            `False`, run `foca create-indexes` instead (cf. :py:mod:`foca.cli`).

    Attributes:
        host: Host at which the database is exposed.
        port: Port at which the database is exposed.
        dbs: Mapping of database names (keys) and configuration objects
            (values).
        client_options: Options of the MongoDB client.
        create_indexes_on_startup: Create the configured indexes on startup.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> mongo = MongoConfig(host="mongodb", port=27017)
        >>> mongo.host
        'mongodb'
        >>> mongo.dbs is None
        True
    """

    host: str = "mongodb"
    port: int = 27017
    dbs: dict[str, DBConfig] | None = None
    client_options: ClientOptions = Field(default_factory=dict)
    create_indexes_on_startup: bool = True
    # MongoDB client shared by all databases; set on registration
    _client: MongoClient[dict[str, Any]] | None = PrivateAttr(default=None)
    # Name of the app in MongoDB's logs by default; set from the service info
    # when `Config` is validated
    _default_appname: str = PrivateAttr(default="foca")

    @field_validator("client_options")
    @classmethod
    def _check_client_options(cls, value: ClientOptions) -> ClientOptions:
        """Reject client options that are set elsewhere.

        Args:
            value: Options of the client.

        Returns:
            The options.

        Raises:
            ValueError: An option is `host`, `port`, `connect`, `username` or
                `password`. The latter would override the connection string
                and put credentials in the configuration. Or an option is set
                twice, as PyMongo's names are not case-sensitive.
        """
        reserved = sorted(
            name
            for name in value
            if name.lower() in {"host", "port", "connect", "username", "password"}
        )
        if reserved:
            raise ValueError(
                f"Options {reserved} can't be set in `db.client_options`: use "
                "`db.host`, `db.port`, `MONGO_URI`, `MONGO_USERNAME` or "
                "`MONGO_PASSWORD`; FOCA decides when clients connect"
            )
        if len({name.lower() for name in value}) < len(value):
            raise ValueError(
                f"Options {sorted(value)} of `db.client_options` set an option "
                "twice: their names are not case-sensitive"
            )
        return {
            name: (
                SecretStr(option)
                if name.lower() in _SECRET_CLIENT_OPTIONS and isinstance(option, str)
                else option
            )
            for name, option in value.items()
        }


class PeriodicCronConfig(FOCABaseConfig):
    """Model for when to run a periodic job, as for `celery.schedules.crontab`.

    Args:
        minute: Minutes.
        hour: Hours.
        day_of_week: Days of the week.
        day_of_month: Days of the month.
        month_of_year: Months of the year.

    Attributes:
        minute: Minutes.
        hour: Hours.
        day_of_week: Days of the week.
        day_of_month: Days of the month.
        month_of_year: Months of the year.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> PeriodicCronConfig(minute="0", hour="3").day_of_week
        '*'
    """

    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)

    minute: str = "*"
    hour: str = "*"
    day_of_week: str = "*"
    day_of_month: str = "*"
    month_of_year: str = "*"


class PeriodicJobConfig(FOCABaseConfig):
    """Model for a job that Celery beat starts periodically.

    Args:
        task: Name of the task, e.g., ``my_app.tasks.clean_up``.
        every: Seconds between runs, at most ten years.
        cron: When to run. Either this or `every` is required.
        args: Positional arguments of the task.
        kwargs: Keyword arguments of the task.
        options: Options of Celery for running the task, e.g., `expires`.

    Attributes:
        task: Name of the task.
        every: Seconds between runs.
        cron: When to run.
        args: Positional arguments of the task.
        kwargs: Keyword arguments of the task.
        options: Options of Celery for running the task.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, or doesn't have exactly one of `every` and `cron`.

    Examples:
        >>> PeriodicJobConfig(task="my_app.tasks.clean_up", every=60).every
        60.0
    """

    task: str = Field(min_length=1)
    every: float | None = Field(default=None, gt=0, le=315360000, strict=True)
    cron: PeriodicCronConfig | None = None
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    options: dict[str, Any] = {}

    @model_validator(mode="after")
    def validate_schedule(self) -> "PeriodicJobConfig":
        """Ensure that the job has one schedule.

        Returns:
            The config.

        Raises:
            ValueError: It has none or both of `every` and `cron`.
        """
        if (self.every is None) == (self.cron is None):
            raise ValueError("Periodic jobs need exactly one of 'every' and 'cron'.")
        return self


class JobsConfig(FOCABaseConfig):
    """Model for configuring RabbitMQ broker and Celery client and tasks.

    The broker, client and tasks are attached to a Flask/Connexion app.

    Args:
        host: Host at which the broker is exposed.
        port: Port at which the broker is exposed.
        backend: Backend used to store background task results; a URL, which may
            hold credentials, so read it with `.get_secret_value()`.
        include: List of modules to import when workers start.
        periodic: Jobs that Celery beat starts periodically, by name.

    Attributes:
        host: Host at which the broker is exposed.
        port: Port at which the broker is exposed.
        backend: Backend used to store background task results.
        include: List of modules to import when workers start.
        periodic: Jobs that Celery beat starts periodically, by name.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> jobs = JobsConfig(host="rabbitmq", include=["myapp.tasks"])
        >>> jobs.include
        ['myapp.tasks']
        >>> jobs.backend.get_secret_value()
        'rpc://'
    """

    host: str = "rabbitmq"
    port: int = 5672
    backend: SecretStr = SecretStr("rpc://")
    include: list[str] | None = None
    periodic: dict[str, PeriodicJobConfig] = {}


class LogFormatterConfig(FOCABaseConfig):
    """Model for formatter for LogConfig.

    Args:
        class: Name of logging formatter class.
        style: Determines how the format string will be merged with its data.
        format: Format string any log messages.
        datefmt: Format string of dates and times in messages.
        defaults: Values of fields of the format string that a record may lack.

    Attributes:
        class: Name of logging formatter class.
        style: Determines how the format string will be merged with its data.
        format: Format string any log messages.
        datefmt: Format string of dates and times in messages.
        defaults: Values of fields of the format string that a record may lack.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> formatter = LogFormatterConfig(format="{levelname}: {message}")
        >>> formatter.format
        '{levelname}: {message}'
        >>> formatter.class_formatter
        'logging.Formatter'
    """

    class_formatter: str = Field(
        "logging.Formatter",
        alias="class",
    )
    style: str = "{"
    format: str = "[{asctime}: {levelname:<8}] {message} [{name}]"
    datefmt: str | None = None
    defaults: dict[str, Any] | None = None


class LogHandlerConfig(FOCABaseConfig):
    """Model for passing logging handler parameters to configuring app logging.

    Args:
        class: Name of logging handler class.
        level: Numeric value of logging level.
        formatter: Name of logging formatter.
        stream: Devide to which log is streamed.
        filters: Names of the filters of the handler. Unless set, in a
            :py:class:`LogConfig`, the built-in filter `context`.

    Attributes:
        class: Name of logging handler class.
        level: Numeric value of logging level.
        formatter: Name of logging formatter.
        stream: Devide to which log is streamed.
        filters: Names of the filters of the handler.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> import logging
        >>> handler = LogHandlerConfig(level=logging.WARNING)
        >>> handler.level
        30
        >>> handler.stream
        'ext://sys.stderr'
    """

    class_handler: str = Field(
        "logging.StreamHandler",
        alias="class",
    )
    level: int = 20
    formatter: str = "standard"
    stream: str = "ext://sys.stderr"
    filters: list[str] | None = None

    _validate_level = field_validator("level")(_validate_log_level_choices)


class LogFilterConfig(FOCABaseConfig):
    """Model for a filter of log records.

    Args:
        factory: Name of the callable creating the filter, given as `()`; further
            fields are passed to it. If not set, the filter is a
            :py:class:`logging.Filter` of the logger `name`.
        name: Name of the logger whose records pass.

    Attributes:
        factory: Name of the callable creating the filter.
        name: Name of the logger whose records pass.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> LogFilterConfig(name="foca").name
        'foca'
        >>> LogFilterConfig.model_validate({"()": "my_app.Filter"}).factory
        'my_app.Filter'
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    factory: str | None = Field(None, alias="()")
    name: str | None = None


class LogLoggerConfig(FOCABaseConfig):
    """Model for the configuration of a logger.

    Args:
        level: Numeric value of logging level.
        handlers: Names of the handlers of the logger.
        propagate: Whether records are passed on to the handlers of parent
            loggers.
        filters: Names of the filters of the logger. They only see the records
            of this very logger, not those of its children.

    Attributes:
        level: Numeric value of logging level.
        handlers: Names of the handlers of the logger.
        propagate: Whether records are passed on to the handlers of parents.
        filters: Names of the filters of the logger.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> LogLoggerConfig(level=30).level
        30
    """

    level: int | None = None
    handlers: list[str] | None = None
    propagate: bool | None = None
    filters: list[str] | None = None

    @field_validator("level")
    @classmethod
    def _validate_level(cls, level: int | None) -> int | None:
        """Ensure that a valid logging level is set, if any.

        Args:
            level: Logging level.

        Returns:
            Unmodified logging level.
        """
        return level if level is None else _validate_log_level_choices(cls, level)


class LogRootConfig(FOCABaseConfig):
    """Model for root log configuration.

    Args:
        level: Numeric value of logging level.
        handlers: List of logging handlers by name.

    Attributes:
        level: Numeric value of logging level.
        handlers: List of logging handlers by name.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> import logging
        >>> root = LogRootConfig(level=logging.INFO, handlers=["console"])
        >>> root.level
        20
        >>> root.handlers
        ['console']
    """

    level: int = 10
    handlers: list[str] | None = ["console"]

    _validate_level = field_validator("level")(_validate_log_level_choices)


class LogConfig(FOCABaseConfig):
    """Model for passing parameters for configuring app logging.

    Args:
        version: Schema version.
        disable_existing_loggers: Whether any existing non-root loggers are to
            be disabled.
        formatters: A dictionary of logging formatters, where keys represent
            formatter names and values represent the corresponding
            configuration parameters.
        handlers: A dictionary of logging handlers, where keys represent
            handler names and values represent the corresponding configuration
            parameters. Handlers without `filters` get the built-in filter
            `context`.
        root: Configuration of the root logger.
        filters: Filters of log records by name, in addition to the built-in
            `context` (cf. :py:class:`foca.utils.logging.ContextFilter`).
        loggers: Configuration of other loggers by name.

    Attributes:
        version: Represents current schema version.
        disable_existing_loggers: Whether any existing non-root loggers are to
            be disabled.
        formatters: A dictionary of logging formatters, where keys represent
            formatter names and values represent the corresponding
            configuration parameters.
        handlers: A dictionary of logging handlers, where keys represent
            handler names and values represent the corresponding configuration
            parameters.
        root: Configuration of the root logger.
        filters: Filters of log records by name.
        loggers: Configuration of other loggers by name.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type, or a logger or handler names a filter or handler that
            isn't configured.

    Examples:
        >>> import logging
        >>> log = LogConfig(root=LogRootConfig(level=logging.WARNING))
        >>> log.root.level
        30
        >>> list(log.handlers)
        ['console']
    """

    version: int = 1
    disable_existing_loggers: bool = False
    formatters: dict[str, LogFormatterConfig] | None = {
        # Validated from data, as the `class` alias is not a constructor
        # argument for type checkers
        "standard": LogFormatterConfig.model_validate({}),
    }
    handlers: dict[str, LogHandlerConfig] | None = {
        "console": LogHandlerConfig.model_validate({}),
    }
    root: LogRootConfig | None = LogRootConfig()
    filters: dict[str, LogFilterConfig] = Field(default_factory=dict)
    loggers: dict[str, LogLoggerConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _add_builtins_and_check_names(self) -> "LogConfig":
        """Add the built-in formatter and filter, and check names of the sections.

        Returns:
            The config.

        Raises:
            ValueError: A logger or handler names a filter or handler that isn't
                configured.
        """
        if self.formatters is not None:
            self.formatters.setdefault(
                "json",
                LogFormatterConfig.model_validate(
                    {"class": "foca.utils.logging.JsonFormatter"}
                ),
            )
        self.filters.setdefault(
            "context",
            LogFilterConfig.model_validate({"()": "foca.utils.logging.ContextFilter"}),
        )
        handlers = self.handlers or {}
        for handler in handlers.values():
            if handler.filters is None:
                handler.filters = ["context"]
        users: list[tuple[str, LogHandlerConfig | LogLoggerConfig]] = [
            *handlers.items(),
            *self.loggers.items(),
        ]
        unknown = sorted(
            {
                f"{user}: {name}"
                for user, conf in users
                for name in conf.filters or []
                if name not in self.filters
            }
            | {
                f"{user}: {name}"
                for user, conf in self.loggers.items()
                for name in conf.handlers or []
                if name not in handlers
            }
            | {
                f"root: {name}"
                for name in (self.root.handlers if self.root else None) or []
                if name not in handlers
            }
        )
        if unknown:
            raise ValueError(f"Unknown filters or handlers in `log`: {unknown}")
        return self


class ServiceInfoConfig(FOCABaseConfig):
    """Model for the GA4GH service info of an app.

    The service info is served by
    :py:func:`foca.api.service_info.getServiceInfo` (`GET /service-info`),
    built from, in order of precedence, `service`,
    the fields returned by `runtime_fields`, and the version of `package`.
    Fields and list items set to ``None`` (for example, in config overlays) are
    removed, also if set at a lower precedence, except for `version`, which
    is then taken from the next source. The service info must be
    valid as per the `Service` schema of the GA4GH service-info
    specification, version 1.0.0.

    Args:
        service: Service info, as per the GA4GH `Service` schema, for example, with
            `id`, `name`, `type`, `organization` and `version` (required) and
            `description`, `contactUrl`, `documentationUrl`, `environment`,
            `createdAt` and `updatedAt` (optional, served only if set). Other
            fields are served as they are.
        package: Name of the app's distribution package (as installed, for example,
            with `pip install`), whose version is served as `version`,
            unless `service` sets `version` (to a value other than ``None``).
            The package must then be installed.
        runtime_fields: Path to a function returning a dictionary of fields
            that are computed at runtime, as a dot-separated path to the
            module, followed by the name of the function, for example,
            ``my_app.service_info.runtime_fields`` (must be importable). It
            is called without arguments, in an app context, on startup and
            for each request. Required fields that it returns may be missing
            from `service`.
        log_traffic: Whether requests for the service info and their
            responses are logged (cf.
            :py:func:`foca.utils.logging.log_traffic`).
        locked_fields: Names of top-level fields that only `runtime_fields`
            may set, for example, as they are computed from the config, so that
            `service` can't override them. The function must return them.

    Attributes:
        service: Service info, as per the GA4GH `Service` schema.
        package: Name of the app's distribution package.
        runtime_fields: Path to a function returning fields that are computed
            at runtime.
        log_traffic: Whether requests for the service info and their
            responses are logged.
        locked_fields: Names of top-level fields that only `runtime_fields`
            may set.
        package_version: Version of `package`, if used for `version` (set on
            validation).
        runtime_function: Function imported from `runtime_fields`, if set
            (set on validation).

    Raises:
        pydantic.ValidationError: The class was instantiated with an illegal
            data type, `package` is not installed although needed, the
            function cannot be imported, or the service info is invalid (when
            `runtime_fields` is set, required fields are only checked on
            startup).

    Examples:
        >>> service_info = ServiceInfoConfig(
        ...     service={
        ...         "id": "org.example.my-service",
        ...         "name": "My service",
        ...         "type": {
        ...             "group": "org.example",
        ...             "artifact": "my-api",
        ...             "version": "1.0.0",
        ...         },
        ...         "organization": {
        ...             "name": "Example",
        ...             "url": "https://example.org",
        ...         },
        ...         "version": "1.0.0",
        ...     },
        ... )
        >>> service_info.service["version"]
        '1.0.0'
        >>> service_info.package is None
        True
    """

    service: dict[str, Any]
    package: str | None = None
    runtime_fields: str | None = None
    log_traffic: bool = True
    locked_fields: list[str] = Field(default_factory=list)
    # Version of `package`, if used; set on validation
    _package_version: str | None = PrivateAttr(default=None)
    # Function imported from `runtime_fields`; set on validation
    _runtime_function: Callable[[], Mapping[str, Any]] | None = PrivateAttr(
        default=None
    )

    @property
    def package_version(self) -> str | None:
        """Version of `package`, if used for `version`."""
        return self._package_version

    @property
    def runtime_function(self) -> Callable[[], Mapping[str, Any]] | None:
        """Function imported from `runtime_fields`, if set."""
        return self._runtime_function

    @model_validator(mode="after")
    def validate_service_info(self) -> Self:
        """Validate the service info.

        Returns:
            Model instance with the package version looked up and the runtime
            fields function imported.

        Raises:
            ValueError: `package` is needed but not installed, the runtime
                fields function cannot be imported or is not callable, the
                service info is invalid, naming the first invalid field, or
                `locked_fields` are set in `service` or without
                `runtime_fields`. Missing required fields are ignored if
                `runtime_fields` is set.
        """
        if self.locked_fields and self.runtime_fields is None:
            raise ValueError(
                "`service_info.locked_fields` need `service_info.runtime_fields`"
            )
        locked = sorted(set(self.locked_fields) & self.service.keys())
        if locked:
            raise ValueError(
                f"Fields {locked} of `service_info.service` are computed by the "
                "app (`service_info.locked_fields`) and can't be set"
            )
        self._runtime_function = (
            None
            if self.runtime_fields is None
            else import_runtime_function(self.runtime_fields)
        )
        # `version: null` (e.g., in a config overlay) is the same as unset
        self._package_version = (
            lookup_package_version(self.package)
            if self.package is not None and self.service.get("version") is None
            else None
        )
        validate_service_info(
            merge_service_info(self.service, self._package_version),
            prefix="service_info.service",
            ignore_missing=self.runtime_fields is not None,
        )
        return self


# Colors of the service page: in hexadecimal notation only, so that nothing else
# gets into the page's style, and contrasts can be computed
_COLOR = r"^#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$"
# Paths of the service page: literal segments, not only of dots, of characters
# that need no percent-encoding and aren't special in rules of routes
_SERVICE_PAGE_PATH = re.compile(r"/|(?:/(?!\.+(?:/|$))[A-Za-z0-9._~-]+)+")
# Hosts of images, as they go into the page's Content Security Policy
_IMAGE_HOST = re.compile(r"[A-Za-z0-9.-]+(?::[0-9]+)?")


class ServicePageColorsConfig(FOCABaseConfig):
    """Model for the colors of the service page in light mode.

    Args:
        background: Background, as `#rgb` or `#rrggbb`.
        text: Text.
        primary: Links and accents.
        muted: Less important text, and lines.

    Attributes:
        background: Background.
        text: Text.
        primary: Links and accents.
        muted: Less important text, and lines.

    Raises:
        pydantic.ValidationError: A color is not in hexadecimal notation.

    Examples:
        >>> ServicePageColorsConfig(primary="#0a5").primary
        '#0a5'
    """

    background: str = Field(default="#ffffff", pattern=_COLOR)
    text: str = Field(default="#1f2328", pattern=_COLOR)
    primary: str = Field(default="#0b57d0", pattern=_COLOR)
    muted: str = Field(default="#59636e", pattern=_COLOR)


class ServicePageDarkColorsConfig(ServicePageColorsConfig):
    """Model for the colors of the service page in dark mode.

    Args:
        background: Background, as `#rgb` or `#rrggbb`.
        text: Text.
        primary: Links and accents.
        muted: Less important text, and lines.

    Attributes:
        background: Background.
        text: Text.
        primary: Links and accents.
        muted: Less important text, and lines.

    Raises:
        pydantic.ValidationError: A color is not in hexadecimal notation.

    Examples:
        >>> ServicePageDarkColorsConfig().background
        '#121417'
    """

    background: str = Field(default="#121417", pattern=_COLOR)
    text: str = Field(default="#e6e8eb", pattern=_COLOR)
    primary: str = Field(default="#8ab4f8", pattern=_COLOR)
    muted: str = Field(default="#a3abb5", pattern=_COLOR)


class ServicePageThemeConfig(FOCABaseConfig):
    """Model for the look of the service page.

    Args:
        light: Colors in light mode.
        dark: Colors in dark mode, which browsers choose as their users
            prefer.
        font_family: Font families, separated by commas. Only fonts installed
            on the reader's device are used; the page loads none.

    Attributes:
        light: Colors in light mode.
        dark: Colors in dark mode.
        font_family: Font families, as in CSS.

    Raises:
        pydantic.ValidationError: A color or font family is invalid.

    Examples:
        >>> ServicePageThemeConfig(font_family="Open Sans, sans-serif").font_family
        '"Open Sans", sans-serif'
    """

    light: ServicePageColorsConfig = ServicePageColorsConfig()
    dark: ServicePageDarkColorsConfig = ServicePageDarkColorsConfig()
    font_family: str = "system-ui, sans-serif"

    @field_validator("font_family")
    @classmethod
    def _format_font_family(cls, families: str) -> str:
        """Check the font families and format them for CSS.

        Args:
            families: Font families.

        Returns:
            Font families, as in CSS (cf.
            :py:func:`foca.utils.service_page.format_font_family`).
        """
        return format_font_family(families)


class ServicePageLinkConfig(FOCABaseConfig):
    """Model for a further link of the service page.

    Args:
        label: Text of the link.
        url: `https` URL or relative reference.

    Attributes:
        label: Text of the link.
        url: Target of the link.

    Raises:
        pydantic.ValidationError: The label is blank or the URL is refused.

    Examples:
        >>> ServicePageLinkConfig(label="Portal", url="https://example.org").label
        'Portal'
    """

    label: str = Field(pattern=r"\S")
    url: str

    @field_validator("url")
    @classmethod
    def _check_url(cls, url: str) -> str:
        """Check the target of the link.

        Args:
            url: Target of the link.

        Returns:
            The target.
        """
        _check_link(url, name="URLs in 'service_page.extra_links'")
        return url


class ServicePageConfig(FOCABaseConfig):
    """Model for the static page that describes the service to people.

    The page is served by FOCA itself (cf. :py:mod:`foca.api.service_page`), to
    anyone, without authentication. URLs are `https` URLs or references
    relative to the page (for example, `/privacy`), unless noted otherwise. All values
    are shown as text, i.e., HTML in them isn't interpreted.

    Args:
        enabled: Whether to serve the page.
        path: Path of the page, without the root path of the app.
        title: Name of the service. By default, `name` of the service info, if
            FOCA serves that without authentication.
        description: What the service is, in a sentence or two. By default,
            `description` of the service info, as for `title`.
        operation: How this deployment is used, for example, how to get access, in
            the subset of Markdown of
            :py:func:`foca.utils.service_page.parse_markdown`.
        source_code_url: URL of the source code.
        documentation_url: URL of the documentation. By default,
            `documentationUrl` of the service info, as for `title`.
        contact_url: URL of a contact, also `mailto`. By default, `contactUrl`
            of the service info, as for `title`.
        extra_links: Further links, in order.
        privacy_policy_url: URL of the privacy policy.
        terms_url: URL of the terms of use.
        imprint_url: URL of the imprint (legal notice).
        accessibility_url: URL of the accessibility statement.
        logo_url: URL of the logo.
        logo_url_dark: URL of the logo in dark mode; needs `logo_url`.
        favicon_url: URL of the icon of the page.
        theme: Colors and font.
        footer: Text at the end of the page, in the same subset of Markdown as
            `operation`.

    Attributes:
        enabled: Whether to serve the page.
        path: Path of the page.
        title: Name of the service.
        description: What the service is.
        operation: How this deployment is used.
        source_code_url: URL of the source code.
        documentation_url: URL of the documentation.
        contact_url: URL of a contact.
        extra_links: Further links.
        privacy_policy_url: URL of the privacy policy.
        terms_url: URL of the terms of use.
        imprint_url: URL of the imprint.
        accessibility_url: URL of the accessibility statement.
        logo_url: URL of the logo.
        logo_url_dark: URL of the logo in dark mode.
        favicon_url: URL of the icon of the page.
        theme: Colors and font.
        footer: Text at the end of the page.

    Raises:
        pydantic.ValidationError: The class was instantiated with an illegal
            data type, or a path, URL, color, font or Markdown text is
            refused.

    Examples:
        >>> page = ServicePageConfig(enabled=True, title="My service")
        >>> page.path
        '/'
    """

    enabled: bool = False
    path: str = "/"
    title: str | None = Field(default=None, pattern=r"\S")
    description: str | None = None
    operation: str | None = None
    source_code_url: str | None = None
    documentation_url: str | None = None
    contact_url: str | None = None
    extra_links: list[ServicePageLinkConfig] = Field(default_factory=list)
    privacy_policy_url: str | None = None
    terms_url: str | None = None
    imprint_url: str | None = None
    accessibility_url: str | None = None
    logo_url: str | None = None
    logo_url_dark: str | None = None
    favicon_url: str | None = None
    theme: ServicePageThemeConfig = ServicePageThemeConfig()
    footer: str | None = None

    @field_validator("path")
    @classmethod
    def _check_path(cls, path: str) -> str:
        """Check the path of the page.

        Args:
            path: Path.

        Returns:
            The path.

        Raises:
            ValueError: The path does not start with a slash, ends with one
                (other than `/`), or has empty or dot segments or characters
                other than letters, digits and `._~-`.
        """
        if not _SERVICE_PAGE_PATH.fullmatch(path):
            raise ValueError(
                "'service_page.path' must be '/' or a path such as '/about', "
                "with segments of letters, digits and '._~-' and without a "
                "trailing slash."
            )
        return path

    @field_validator("operation", "footer")
    @classmethod
    def _check_markdown(cls, text: str | None, info: ValidationInfo) -> str | None:
        """Check the links of a text in Markdown.

        Args:
            text: Text.
            info: Validation info, with the name of the field.

        Returns:
            The text.
        """
        if text is not None:
            parse_markdown(text, name=f"'service_page.{info.field_name}'")
        return text

    @field_validator(
        "source_code_url",
        "documentation_url",
        "contact_url",
        "privacy_policy_url",
        "terms_url",
        "imprint_url",
        "accessibility_url",
    )
    @classmethod
    def _check_url(cls, url: str | None, info: ValidationInfo) -> str | None:
        """Check the target of a link.

        Args:
            url: Target of the link.
            info: Validation info, with the name of the field.

        Returns:
            The target.
        """
        if url is not None:
            _check_link(
                url,
                schemes=(
                    CONTACT_SCHEMES if info.field_name == "contact_url" else {"https"}
                ),
                name=f"URLs in 'service_page.{info.field_name}'",
            )
        return url

    @field_validator("logo_url", "logo_url_dark", "favicon_url")
    @classmethod
    def _check_image_url(cls, url: str | None, info: ValidationInfo) -> str | None:
        """Check the URL of an image, which browsers load.

        Args:
            url: URL of the image.
            info: Validation info, with the name of the field.

        Returns:
            The URL.

        Raises:
            ValueError: The URL is refused, or its host can't be in a Content
                Security Policy.
        """
        if url is None:
            return None
        name = f"URLs in 'service_page.{info.field_name}'"
        _check_link(url, name=name)
        host = urlsplit(url).netloc
        if host and not _IMAGE_HOST.fullmatch(host):
            raise ValueError(
                f"{name} need a host of ASCII letters, digits, dots and hyphens "
                "(international host names in their 'xn--' form)."
            )
        return url

    @model_validator(mode="after")
    def _check_logos(self) -> Self:
        """Ensure that a logo for dark mode has a counterpart.

        Returns:
            Validated configuration.

        Raises:
            ValueError: Only the logo for dark mode is set.
        """
        if self.logo_url_dark is not None and self.logo_url is None:
            raise ValueError(
                "'service_page.logo_url_dark' needs 'service_page.logo_url'"
            )
        return self


class Config(FOCABaseConfig):
    """Model for all app configuration parameters.

    Args:
        server: Server config parameters.
        exceptions: Exception handling parameters.
        api: OpenAPI specification config parameters.
        security: Security config parameters.
        db: Database config parameters.
        jobs: Background job config parameters.
        log: Logger config parameters.
        service_info: GA4GH service info parameters.
        service_page: Parameters of the static page describing the service.
        plugins: Gateway plugin parameters (cf. :py:mod:`foca.plugins`).

    Attributes:
        server: Server config parameters.
        exceptions: Exception handling parameters.
        api: OpenAPI specification config parameters.
        security: Security config parameters.
        db: Database config parameters.
        jobs: Background job config parameters.
        log: Logger config parameters.
        service_info: GA4GH service info parameters.
        service_page: Parameters of the static page describing the service.
        plugins: Gateway plugin parameters, if configured.

    Raises:
        pydantic.ValidationError: The class was instantianted with an illegal
            data type.

    Examples:
        >>> config = Config(server=ServerConfig(port=8000))
        >>> config.server.port
        8000
        >>> config.security.auth.issuers
        []
        >>> config.db is None
        True
    """

    server: ServerConfig = ServerConfig()
    exceptions: ExceptionConfig = ExceptionConfig()
    api: APIConfig = APIConfig()
    security: SecurityConfig = SecurityConfig()
    db: MongoConfig | None = None
    jobs: JobsConfig | None = None
    log: LogConfig = LogConfig()
    service_info: ServiceInfoConfig | None = None
    service_page: ServicePageConfig = ServicePageConfig()
    plugins: PluginsConfig | None = None
    # Messages of validation errors don't show the input, which may contain
    # secrets (e.g., `plugins.defaults.store.key_secret`) that are masked
    # only once validated; the outermost model's setting applies
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _refuse_removed_keys(cls, data: Any) -> Any:
        """Refuse keys that FOCA removed, saying what replaces them.

        Args:
            data: Configuration, as given.

        Returns:
            The configuration.

        Raises:
            ValueError: It has keys that FOCA removed.
        """
        found = _find_removed_keys(data)
        if found:
            raise ValueError(
                "Configuration has keys that FOCA removed: " + "; ".join(found)
            )
        return data

    def _name_mongo_clients(self, mongo_config: MongoConfig) -> None:
        """Name the app in MongoDB's logs after its service info.

        Args:
            mongo_config: Database configuration whose clients to name.
        """
        if self.service_info is None:
            return
        service_id = self.service_info.service.get("id")
        name = service_id or self.service_info.package
        # A default mustn't stop the app: PyMongo rejects longer names
        if (
            isinstance(name, str)
            and name
            and len(name.encode()) <= MAX_MONGO_APPNAME_BYTES
        ):
            mongo_config._default_appname = name

    @model_validator(mode="after")
    def _set_mongo_appname(self) -> "Config":
        """Name the app in MongoDB's logs, if it has a database configuration.

        Returns:
            The config.
        """
        if self.db is not None:
            self._name_mongo_clients(self.db)
        return self
