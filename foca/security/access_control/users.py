"""Users named in policy rules, and whether they apply to anybody."""

import os
import re
import stat
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from foca.security.access_control.constants import (
    ACCESS_CONTROL_BASE_PATH,
    DEFAULT_MODEL_FILE,
    GRANTED_RIGHTS_MODEL_FILE,
    RESOURCE_ROLE_MODEL_FILE,
)
from foca.security.access_control.foca_casbin_adapter.adapter import (
    unknown_user_pattern,
)

if TYPE_CHECKING:  # the config models import access control
    from foca.models.config import AccessControlConfig, AuthConfig


def _model_tokens(text: str) -> list[str]:
    """Get the tokens of a Casbin model, without whitespace and comments.

    Args:
        text: Text of the model; comments start with `#` and run to the end
            of the line.

    Returns:
        Tokens of the definitions, split at whitespace.
    """
    return [
        token for line in text.splitlines() for token in line.split("#", 1)[0].split()
    ]


@lru_cache(maxsize=1)
def _packaged_model_tokens() -> tuple[tuple[str, ...], ...]:
    """Get the tokens of the models that FOCA ships (cf. :py:func:`_model_tokens`).

    Returns:
        Tokens of each model.
    """
    packaged = files(ACCESS_CONTROL_BASE_PATH)
    return tuple(
        tuple(_model_tokens(packaged.joinpath(name).read_text(encoding="utf-8")))
        for name in (
            DEFAULT_MODEL_FILE,
            RESOURCE_ROLE_MODEL_FILE,
            GRANTED_RIGHTS_MODEL_FILE,
        )
    )


def _is_packaged_model(model: str | None) -> bool:
    """Check whether a model is one that FOCA ships, or a copy of one.

    Copies count, too (e.g., of apps that copied a model before
    `foca:<file>` existed), as they match subjects in the same way. Files
    are compared ignoring whitespace and comments (cf.
    :py:func:`_model_tokens`).

    Args:
        model: Path of the model (`access_control.model`, resolved); `None`
            for the default model.

    Returns:
        Whether `model` is the default model, or a file with the definitions
        of a model that FOCA ships; files are read once, and again only when
        they change or are replaced (cf. :py:func:`_is_packaged_file`), as
        this is checked on every write of rules and roles.
    """
    if model is None:
        return True
    try:
        status = os.stat(model)
    except OSError:
        return False
    if not stat.S_ISREG(status.st_mode):
        return False
    return _is_packaged_file(
        model,
        (
            status.st_dev,
            status.st_ino,
            status.st_size,
            status.st_mtime_ns,
            status.st_ctime_ns,
        ),
    )


@lru_cache(maxsize=8)
def _is_packaged_file(path: str, version: tuple[int, ...]) -> bool:
    """Check whether a file holds a model that FOCA ships.

    Args:
        path: Path of the file.
        version: Device, inode, size, and times of the last modification
            and status change of the file, in nanoseconds, so that a changed
            or replaced file is read again: writing a file changes its
            status change time, which, unlike the modification time, can't
            be set back.

    Returns:
        Whether the file has the definitions of a model that FOCA ships,
        ignoring whitespace and comments.
    """
    tokens = tuple(_model_tokens(Path(path).read_text(encoding="utf-8")))
    return tokens in _packaged_model_tokens()


def unknown_user_matcher(
    access_control_config: "AccessControlConfig", auth_config: "AuthConfig"
) -> re.Pattern[str] | None:
    """Get a pattern of rule values naming users that apply to nobody.

    Users are named in rules as `<subject_prefix><namespace>|<subject>`, or
    without namespace for an issuer that keeps its subjects bare (cf.
    :py:func:`foca.security.auth.namespace_subject`). Under the models that
    FOCA ships, rules naming other users (for example, bare users of an app that
    stored them up to FOCA 0.22) apply to nobody; custom models may match
    users in other ways (for example, `user:*` with `keyMatch`).

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for the namespaces of the
            trusted issuers.

    Returns:
        Pattern matching the rule values (cf.
        :py:func:`foca.security.access_control.foca_casbin_adapter.adapter.unknown_user_pattern`)
        that name users of no trusted issuer, or `None` if any user may apply:
        no issuer namespaces its subjects (for example, none is trusted), or the
        model is not one that FOCA ships.
    """
    if not _is_packaged_model(access_control_config.model):
        return None
    return _unknown_user_regex(access_control_config, auth_config)


def _unknown_user_regex(
    access_control_config: "AccessControlConfig", auth_config: "AuthConfig"
) -> re.Pattern[str] | None:
    """Get a pattern of rule values naming users of no trusted issuer.

    Unlike :py:func:`unknown_user_matcher`, whatever the model.

    Args:
        access_control_config: Access control configuration.
        auth_config: Authentication configuration, for the namespaces of the
            trusted issuers.

    Returns:
        Pattern matching rule values that name users of no trusted issuer,
        or `None` if no issuer namespaces its subjects (e.g., none is
        trusted), so that any user may apply.
    """
    namespaces = list(auth_config.get_namespaces().values())
    if not any(namespaces):
        return None
    return re.compile(
        unknown_user_pattern(access_control_config.subject_prefix, namespaces)
    )
