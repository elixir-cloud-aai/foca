"""Utility functions for logging."""

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from typing import Any

from foca.context import _has_request, current_request, request_id

logger = logging.getLogger(__name__)

# Logged instead of the route of requests that no operation serves, whose path
# is only logged at `DEBUG`
_UNKNOWN_ROUTE = "<unknown route>"

# Fields that `ContextFilter` adds to log records
_CONTEXT_FIELDS = ("request_id", "operation_id", "subject", "client")
# Attributes of log records that aren't fields added via `extra`
_RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {
    "asctime",
    "message",
    *_CONTEXT_FIELDS,
}


def escape_log_value(value: object) -> str:
    """Escape non-printable characters of a value for logging.

    Control characters such as line breaks are replaced with their escape
    sequences (for example, a line feed with backslash and ``n``), so that values
    from requests cannot forge log lines.

    Args:
        value: Value to be logged.

    Returns:
        String representation of `value` with non-printable characters
        escaped.
    """
    return "".join(
        char if char.isprintable() else repr(char)[1:-1] for char in str(value)
    )


def _get_context() -> dict[str, str]:
    """Get the context of the current request, for log records.

    Returns:
        Identifier of the request (or Celery task) and, within requests, of the
        operation, subject and client, with non-printable characters escaped;
        values that aren't available are empty.
    """
    context = dict.fromkeys(_CONTEXT_FIELDS, "")
    context["request_id"] = escape_log_value(request_id())
    if not _has_request():
        return context
    # Import cycles, as these modules log
    from foca.security.access_control.enforcement import (  # noqa: PLC0415
        _get_claims,
        get_current_subject,
    )
    from foca.security.auth import get_token_client  # noqa: PLC0415
    from foca.utils.urls import get_operation_id  # noqa: PLC0415

    # Logging must not fail, e.g., for an app without FOCA's configuration
    try:
        context["operation_id"] = escape_log_value(get_operation_id())
        context["subject"] = escape_log_value(get_current_subject() or "")
        context["client"] = escape_log_value(get_token_client(_get_claims()) or "")
    except Exception:  # noqa: S110
        pass
    return context


def _to_text(value: object) -> str:
    """Get the text of a value for a log record, whatever the value.

    Args:
        value: Value.

    Returns:
        Text of the value, or a placeholder if there is none.
    """
    try:
        return str(value)
    except Exception:
        return "<not printable>"


def _to_json_value(value: object) -> object:
    """Get a value that can be written as JSON.

    Args:
        value: Value.

    Returns:
        The value if it can be written as JSON, otherwise its text.
    """
    try:
        json.dumps(value, default=_to_text, allow_nan=False)
    except Exception:
        return _to_text(value)
    return value


class ContextFilter(logging.Filter):
    """Filter adding the context of the current request to log records.

    It adds the fields `request_id`, `operation_id`, `subject` and `client`,
    for use in formats (e.g., ``{request_id}``). They are empty outside requests,
    except for `request_id`, which is the identifier of the task in Celery tasks.
    It lets all records pass.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Add the context to a log record.

        Args:
            record: Log record.

        Returns:
            `True`, so that the record is logged.
        """
        for name, value in _get_context().items():
            setattr(record, name, value)
        return True


class JsonFormatter(logging.Formatter):
    """Formatter writing log records as one JSON object per line.

    The objects have the keys `timestamp`, `level`, `logger`, `message`,
    `request_id`, `operation_id`, `subject` and `client`, as well as `exc_info`
    and `stack_info`, if the record has them, and those given via `extra`, unless
    they are named as any of these. The format string and format of dates aren't
    used. Messages are written as they are, so what was escaped for text logs
    (cf. :py:func:`escape_log_value`) reads the same.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record.

        Args:
            record: Log record.

        Returns:
            JSON object of the record, in one line.
        """
        extra = {
            key: value
            for key, value in vars(record).items()
            if key not in _RECORD_ATTRIBUTES and not str(key).startswith("_")
        }
        # Records of handlers without `ContextFilter`
        context = (
            {name: getattr(record, name) for name in _CONTEXT_FIELDS}
            if all(hasattr(record, name) for name in _CONTEXT_FIELDS)
            else _get_context()
        )
        data = {
            **extra,
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **context,
        }
        if record.exc_info:
            data["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            data["stack_info"] = self.formatStack(record.stack_info)
        try:
            return json.dumps(data, default=_to_text, allow_nan=False)
        except Exception:
            # E.g., keys that aren't strings, circular references, deep nesting
            # or values that JSON doesn't have, such as NaN
            return json.dumps(
                {str(key): _to_json_value(value) for key, value in data.items()},
                default=_to_text,
            )


def _describe_request() -> tuple[str, str]:
    """Describe the current request for logging.

    Returns:
        Method, route and protocol of the current request and the address of
        the client, for example, ``"GET /pets/{id} HTTP/1.1" from 127.0.0.1``, and
        the path of the request, for example, ``/pets/1``, with non-printable
        characters escaped. The route is the path template of the operation
        serving the request, or ``<unknown route>`` if there is none; unlike
        the path, it holds no values of the request (for example, path parameters).
    """
    request = current_request()
    route = _UNKNOWN_ROUTE if request.route is None else request.route
    description = escape_log_value(
        f'"{request.method} {route} {request.protocol}" from {request.client_address}'
    )
    return description, escape_log_value(request.path)


def _get_status(response: object) -> object:
    """Get the status code of a controller's return value.

    Args:
        response: Return value of a controller, e.g., a body, a tuple of
            body, status (code or string, e.g., ``201 CREATED``) and/or
            headers, or a response object.

    Returns:
        Status code, as sent by Flask (default: 200).
    """
    if isinstance(response, tuple):
        status = response[1] if len(response) > 1 else 200
        if isinstance(status, str):
            code = status.split(maxsplit=1)[0] if status.strip() else ""
            return int(code) if code.isdigit() else status
        # Second element may be headers, as in `(body, headers)`
        return status if isinstance(status, int) else 200
    return getattr(response, "status_code", 200)


def _get_body(response: object) -> object:
    """Get the body of a controller's return value, without headers.

    Args:
        response: Return value of a controller.

    Returns:
        Body of the return value; the data of response objects, unless
        streamed.
    """
    if isinstance(response, tuple):
        return response[0] if response else None
    if hasattr(response, "get_data"):
        if getattr(response, "is_streamed", False):
            return "<streamed>"
        return response.get_data(as_text=True)
    return response


def _describe_response(response: object) -> str:
    """Describe a controller's return value for logging, without its body.

    Args:
        response: Return value of a controller, e.g., a body, a tuple of
            body, status and/or headers, or a response object.

    Returns:
        Type of the body (or response object) and status code, e.g.,
        ``dict, status 200``.
    """
    body = response[0] if isinstance(response, tuple) and response else response
    return f"{type(body).__name__}, status {_get_status(response)}"


def log_traffic(
    _fn: Callable[..., Any] | None = None,
    log_request: bool = True,
    log_response: bool = True,
    log_response_body: bool = False,
    log_level: int = logging.INFO,
) -> Callable[..., Any]:
    """Decorator for logging service requests and responses.

    Request method, route (the path template of the operation, for example,
    `/pets/{id}`), protocol and client address are logged with non-printable
    characters escaped. The path of the request, which holds values of the
    request (for example, path parameters), is logged at `DEBUG` only, once per
    request. Responses are logged with their type and status code only, as
    bodies may contain sensitive data.

    Args:
        log_request: Whether or not the request should be logged.
        log_response: Whether or not the response should be logged.
        log_response_body: Whether to also log the response body (escaped).
            Only use if the bodies of the decorated controllers never
            contain secrets or personal data.
        log_level: Logging level, cf.
            https://docs.python.org/3/library/logging.html#logging-levels

    Returns:
        The decorated function.
    """

    def _decorator_log_traffic(fn: Callable[..., Any]) -> Callable[..., Any]:
        """Logging decorator. Used to facilitate optional decorator arguments.

        Args:
            fn: The function to be decorated.

        Returns:
            The response returned from the input function.
        """

        @wraps(fn)
        def _wrapper(*args: Any, **kwargs: Any) -> Any:
            """Wrapper for logging decorator.

            Args:
                args: positional arguments passed through from `log_traffic`.
                kwargs: keyword arguments passed through from `log_traffic`.

            Returns:
                Wrapper function.
            """
            req, path = _describe_request()
            if log_request or log_response:
                logger.debug("Path of request %s: %s", req, path)
            if log_request:
                logger.log(log_level, "Incoming request: %s", req)

            response = fn(*args, **kwargs)
            if log_response:
                msg = f"Response to request {req}: {_describe_response(response)}"
                if log_response_body:
                    msg += f": {escape_log_value(_get_body(response))}"
                logger.log(level=log_level, msg=msg)
            return response

        return _wrapper

    if _fn is None:
        return _decorator_log_traffic
    else:
        return _decorator_log_traffic(_fn)


def log_traffic_if(
    enabled: Callable[[], bool],
    log_request: bool = True,
    log_response: bool = True,
    log_response_body: bool = False,
    log_level: int = logging.INFO,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator for logging service requests and responses if enabled.

    Like :py:func:`log_traffic`, but whether traffic is logged is decided on
    each request, for example, from the configuration of the current app. Outside
    of request contexts (for example, when called in an app context by a CLI
    command), the decorated function is called without logging. The
    decorated function is available as `__wrapped__` of the returned
    function.

    Args:
        enabled: Function returning whether traffic should be logged; called
            without arguments on each request, in the request context (so
            that, for example, :py:func:`foca.config.access.get_config` works).
        log_request: Whether or not the request should be logged.
        log_response: Whether or not the response should be logged.
        log_response_body: Whether to also log the response body (escaped).
            Only use if the bodies of the decorated controllers never
            contain secrets or personal data.
        log_level: Logging level, cf.
            https://docs.python.org/3/library/logging.html#logging-levels

    Returns:
        Decorator for logging the traffic of the decorated function if
        enabled.
    """

    def _decorator_log_traffic_if(fn: Callable[..., Any]) -> Callable[..., Any]:
        """Decorate a function for logging its traffic if enabled.

        Args:
            fn: The function to be decorated.

        Returns:
            The decorated function.
        """
        logged = log_traffic(
            fn,
            log_request=log_request,
            log_response=log_response,
            log_response_body=log_response_body,
            log_level=log_level,
        )

        @wraps(fn)
        def _wrapper(*args: Any, **kwargs: Any) -> Any:
            """Call the function, logging its traffic if enabled.

            Args:
                args: Positional arguments passed to the function.
                kwargs: Keyword arguments passed to the function.

            Returns:
                Return value of the function.
            """
            if _has_request() and enabled():
                return logged(*args, **kwargs)
            return fn(*args, **kwargs)

        return _wrapper

    return _decorator_log_traffic_if
