"""Discovery of backends in service registries, cached per process.

Cf. :py:mod:`foca.plugins.backends`.
"""

import logging
import os
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from foca.plugins.backends.config import API_TYPES, ApiType, RegistryEntry
from foca.utils.http import (
    AddressNotAllowed,
    HostNotResolved,
    HttpError,
    check_public_host,
    fetch_json,
)
from foca.utils.urls import InvalidURL, normalize_url

logger = logging.getLogger(__name__)

RETRY_INTERVAL = 30
"""Maximum seconds until a registry is read again after a failed read."""

MIN_REFRESH_INTERVAL = 10
"""Minimum seconds between reads of a registry requested by
:py:meth:`BackendList.find`."""


class RegistryError(Exception):
    """A registry response is invalid."""


@dataclass
class _Selection:
    """Backends selected from the services of a registry.

    Attributes:
        urls: Base URLs of the discovered backends, by service identifier,
            in the order of the registry.
        rejected: Why verified services of the API were not used.
        unresolved: Services whose backends were kept although their hosts
            could not be resolved.
    """

    urls: dict[str, str] = field(default_factory=dict)
    rejected: list[str] = field(default_factory=list)
    unresolved: set[str] = field(default_factory=set)


def _same(first: object, second: str) -> bool:
    """Compare parts of API types, as the Cloud Registry does.

    Args:
        first: Part of an API type, as listed.
        second: Expected part.

    Returns:
        Whether the first is a string equal to the second, ignoring case and
        surrounding whitespace.
    """
    return isinstance(first, str) and first.strip().casefold() == second.casefold()


def _version(api_type: object) -> object:
    """Get the version of a registry API type.

    Args:
        api_type: `type` of a service or verification.

    Returns:
        Its `version`, if it is an object; else `None`.
    """
    return api_type.get("version") if isinstance(api_type, dict) else None


def _is_api(api_type: object, api: ApiType) -> bool:
    """Check whether a service type is that of the API.

    Args:
        api_type: Type of a service (`type`), as listed.
        api: API type.

    Returns:
        Whether group and artifact match (cf. :py:func:`_same`).
    """
    return (
        isinstance(api_type, Mapping)
        and _same(api_type.get("group"), api.group)
        and _same(api_type.get("artifact"), api.artifact)
    )


def _version_accepted(version: object, versions: Sequence[str]) -> bool:
    """Check whether the API version of a service is accepted.

    Args:
        version: Version of the service's type.
        versions: Accepted versions, as prefixes.

    Returns:
        Whether the version is one of `versions`, or starts with one of them
        and a dot.
    """
    return isinstance(version, str) and any(
        version == accepted or version.startswith(f"{accepted}.")
        for accepted in versions
    )


def _verifications(document: object) -> dict[str, tuple[object, object]]:
    """Get the verifications of a registry, by service identifier.

    Args:
        document: Response of `GET /verifications`.

    Items name their service by `serviceId`, or by `service_id` in Cloud
    Registry versions before 1.0.0rc2. Items that are no objects with
    non-empty string identifiers are skipped (and logged), like invalid
    services: one invalid item must not keep the last good list, with backends
    whose verification was revoked, in use.

    Returns:
        URL and API type of each verified service, as verified.

    Raises:
        RegistryError: The response is not a list.
    """
    if not isinstance(document, list):
        raise RegistryError("Verifications are not a list")
    verified: dict[str, tuple[object, object]] = {}
    skipped = 0
    for item in document:
        service_id = (
            item.get("serviceId", item.get("service_id"))
            if isinstance(item, dict)
            else None
        )
        if not service_id or not isinstance(service_id, str):
            skipped += 1
            continue
        verified[service_id] = (item.get("url"), item.get("type"))
    if skipped:
        logger.warning("Skipped %d verifications without service identifier", skipped)
    return verified


def _base_url(url: object, api: ApiType) -> str:
    """Get the base URL of a backend from the URL of its service.

    Args:
        url: URL of the service.
        api: API type of the backend.

    Returns:
        Normalized URL, without the API's path.

    Raises:
        InvalidURL: The URL is invalid, or not an `https` URL.
    """
    return normalize_url(url, schemes=["https"], name="Service URLs").removesuffix(
        api.path
    )


def _still_verified(
    base: str,
    verification: tuple[object, object],
    entry: RegistryEntry,
    api: ApiType,
) -> bool:
    """Check a backend of an earlier read against its verification.

    Without the services of the registry, only what the verifications list can
    be compared: the URL and the API type (cf. :py:func:`_select`).

    Args:
        base: Base URL of the backend, as discovered.
        verification: URL and API type of its service, as verified.
        entry: Registry entry.
        api: API type of the backends.

    Returns:
        Whether the service is verified with the same URL, for the API and an
        accepted version.
    """
    url, api_type = verification
    try:
        same_url = _base_url(url, api) == base
    except InvalidURL:
        return False
    return (
        same_url
        and _is_api(api_type, api)
        and _version_accepted(_version(api_type), entry.versions)
    )


def select_services(
    services: object,
    verifications: object,
    entry: RegistryEntry,
    api: ApiType,
    previous: Mapping[str, str] | None = None,
) -> _Selection:
    """Select the backends to use from the services of a registry.

    Args:
        services: Response of `GET /services`.
        verifications: Response of `GET /verifications`.
        entry: Registry entry.
        api: API type of the backends.
        previous: Base URLs discovered before, by service identifier, which
            are kept for this read if their hosts cannot be resolved.

    Returns:
        Selected backends, unique by URL, and why verified services of the
        API were rejected.

    Raises:
        RegistryError: A response is not a list.
    """
    return _select(services, _verifications(verifications), entry, api, previous)


def _select(
    services: object,
    verified: Mapping[str, tuple[object, object]],
    entry: RegistryEntry,
    api: ApiType,
    previous: Mapping[str, str] | None = None,
) -> _Selection:
    """Select the backends to use from the services of a registry.

    Args:
        services: Response of `GET /services`.
        verified: URL and API type of each verified service, as verified.
        entry: Registry entry.
        api: API type of the backends.
        previous: Cf. :py:func:`select_services`.

    Returns:
        Selected backends, cf. :py:func:`select_services`.

    Raises:
        RegistryError: The services are not a list.
    """
    if not isinstance(services, list):
        raise RegistryError("Services are not a list")
    previous = previous or {}
    selection = _Selection()
    for service in services:
        if not isinstance(service, dict):
            continue
        api_type = service.get("type")
        if (
            not _is_api(api_type, api)
            or not _version_accepted(api_type.get("version"), entry.versions)  # type: ignore[union-attr]
            or (
                entry.environments
                and service.get("environment") not in entry.environments
            )
        ):
            continue
        service_id = service.get("id")
        if not isinstance(service_id, str) or service_id not in verified:
            logger.debug("Registry service %r is not verified", service_id)
            continue
        url = service.get("url")
        verified_url, verified_type = verified[service_id]
        if (
            not isinstance(url, str)
            or url != verified_url
            or not _is_api(verified_type, api)
            # the versions listed agree; the Cloud Registry lists a service's
            # current version in both, as updating it usually keeps the
            # verification (not if that makes the service pending)
            or _version(verified_type) != _version(api_type)
        ):
            selection.rejected.append(
                f"{service_id!r}: URL or API type differ from the verified ones"
            )
            continue
        try:
            base = _base_url(url, api)
            if not entry.allow_private_addresses:
                _check_host(service_id, base, previous, selection)
        except (InvalidURL, AddressNotAllowed, HostNotResolved) as exc:
            selection.rejected.append(f"{service_id!r}: {exc}")
            continue
        if base not in selection.urls.values():
            selection.urls[service_id] = base
    return selection


def _check_host(
    service_id: str, url: str, previous: Mapping[str, str], selection: _Selection
) -> None:
    """Check that the host of a discovered backend has public addresses only.

    Args:
        service_id: Identifier of the service.
        url: Base URL of the backend.
        previous: Base URLs discovered before, by service identifier.
        selection: Selection, whose `unresolved` services are updated.

    Raises:
        AddressNotAllowed: The host has an address that is not public.
        HostNotResolved: The host cannot be resolved, and the backend was
            not discovered with the same URL before.
    """
    try:
        check_public_host(url)
    except HostNotResolved:
        if previous.get(service_id) != url:
            raise
        # requests to the backend check its address themselves
        logger.warning("Host of backend %s not resolved; keeping it for this read", url)
        selection.unresolved.add(service_id)


class RegistryCache:
    """Backends of a registry entry, cached in this process.

    Thread-safe. The registry is read by one thread at a time; meanwhile,
    other threads get the cached backends if there are usable ones (a good
    read within `entry.max_stale` seconds), else they wait for the read
    (for example, the first one, or the first after an idle gap). Backends of a
    good read are used for `entry.max_stale` seconds at most while the
    registry cannot be read, and only as long as its verifications, whenever
    they can be read, still list them.

    Attributes:
        entry: Registry entry.
        api: API type of the backends.
        read_at: RFC 3339 UTC time of the last good read, if any.
    """

    @property
    def read_at(self) -> str | None:
        """Get the time of the last good read.

        Returns:
            RFC 3339 UTC time, if any.
        """
        return self._good[1]

    @property
    def _urls(self) -> dict[str, str]:
        """Get the base URLs of the last good read, by service identifier.

        Returns:
            Base URLs.
        """
        return self._good[0]

    def __init__(self, entry: RegistryEntry, api: ApiType) -> None:
        """Create an empty cache.

        Args:
            entry: Registry entry.
            api: API type of the backends.
        """
        self.entry = entry
        self.api = api
        self._lock = threading.Lock()
        # base URLs by service and time of the last good read, set together
        self._good: tuple[dict[str, str], str | None] = ({}, None)
        self._read = False
        self._read_good = 0.0
        self._last_read = 0.0
        self._next_read = 0.0
        self._rejected: set[str] = set()
        self._unresolved: set[str] = set()

    def reset_lock(self) -> None:
        """Replace the lock, for example, in a forked process."""
        self._lock = threading.Lock()

    def urls(self, refresh: bool = False) -> list[str]:
        """Get the base URLs of the backends, reading the registry when due.

        Args:
            refresh: Whether to read the registry now, unless it was read in
                the last `MIN_REFRESH_INTERVAL` seconds.

        Returns:
            Base URLs, in the order of the registry; none before the first
            good read, and none once it is older than `entry.max_stale`
            seconds.
        """
        return self.snapshot(refresh)[0]

    def snapshot(self, refresh: bool = False) -> tuple[list[str], str | None]:
        """Get the base URLs and the time of the read they come from.

        Args:
            refresh: Cf. :py:meth:`urls`.

        Returns:
            Base URLs (cf. :py:meth:`urls`), and the RFC 3339 UTC time of
            the good read that they come from (`None` before the first).
        """
        usable = self._usable()
        if usable and not self._due(refresh):
            return self._current()
        # without usable backends, wait for a read that runs meanwhile
        if not self._lock.acquire(blocking=not usable):
            if self._usable():
                return self._current()
            self._lock.acquire()  # expired meanwhile: wait for the read
        try:
            if self._due(refresh):
                self._refresh()
            return self._current()
        finally:
            self._lock.release()

    def _usable(self) -> bool:
        """Check whether a good read is within `entry.max_stale` seconds.

        Returns:
            Whether the cached backends may be used.
        """
        return self._read and time.monotonic() - self._read_good <= self.entry.max_stale

    def _current(self) -> tuple[list[str], str | None]:
        """Get the base URLs of the last good read, unless it is too old.

        Returns:
            Base URLs (none if the last good read is older than
            `entry.max_stale` seconds), and the time of the read.
        """
        urls, read_at = self._good
        if time.monotonic() - self._read_good > self.entry.max_stale:
            return [], read_at
        return list(urls.values()), read_at

    def _due(self, refresh: bool) -> bool:
        """Check whether the registry is to be read.

        Args:
            refresh: Whether a read is requested.

        Returns:
            Whether the next read is due, or a read is requested and the last
            one is at least `MIN_REFRESH_INTERVAL` seconds ago.
        """
        now = time.monotonic()
        return now >= self._next_read or (
            refresh and now - self._last_read >= MIN_REFRESH_INTERVAL
        )

    def _refresh(self) -> None:
        """Read the registry, keeping the last good backends on errors.

        Verifications that are read apply at once, also if the services then
        can't be read, or while they are being read. That is not a good read:
        its time and `entry.max_stale` still count from the last one.

        Errors of any kind are logged, so that registry responses never fail
        the requests that read the registry.
        """
        entry = self.entry
        self._last_read = time.monotonic()
        self._next_read = self._last_read + min(entry.refresh_interval, RETRY_INTERVAL)
        try:
            verified = _verifications(self._fetch("verifications"))
            self._drop_unverified(verified)
            services = self._fetch("services")
            selection = _select(
                services,
                verified,
                entry,
                self.api,
                # backends kept once already are not kept again
                previous={
                    service_id: url
                    for service_id, url in self._urls.items()
                    if service_id not in self._unresolved
                },
            )
        except Exception as exc:
            # times count from the end of the read
            now = time.monotonic()
            self._next_read = now + min(entry.refresh_interval, RETRY_INTERVAL)
            # `HttpError` and `RegistryError` for failed reads; others are bugs
            expected = isinstance(exc, HttpError | RegistryError)
            log = logger.warning if expected else logger.exception
            if self._read and now - self._read_good > entry.max_stale:
                kept = "using none, as the last good read is older than max_stale"
            else:
                kept = f"keeping {len(self._urls)} backends discovered earlier"
            log("Backends not discovered at registry %s (%s); %s", entry.url, exc, kept)
            return
        now = time.monotonic()
        self._next_read = now + entry.refresh_interval
        for reason in selection.rejected:
            if reason not in self._rejected:
                logger.warning("Registry service not used: %s", reason)
        self._rejected = set(selection.rejected)
        self._unresolved = selection.unresolved
        if not self._read or list(selection.urls.values()) != list(self._urls.values()):
            logger.info(
                "Backends discovered at registry %s: %s",
                entry.url,
                ", ".join(selection.urls.values()) or "none",
            )
        read_at = (
            datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
        self._good = (selection.urls, read_at)
        self._read = True
        self._read_good = now

    def _fetch(self, resource: str) -> object:
        """Read a resource of the registry, with the entry's options.

        Args:
            resource: Path of the resource, relative to the registry's URL
                (e.g., `services`).

        Returns:
            JSON document.
        """
        entry = self.entry
        return fetch_json(
            f"{entry.url}/{resource}",
            entry.timeout,
            allow_private_addresses=entry.registry_allow_private_addresses,
            allow_http="http" in entry.url_schemes,
            ca_bundle=entry.registry_ca_bundle,
        )

    def _drop_unverified(self, verified: Mapping[str, tuple[object, object]]) -> None:
        """Stop using cached backends that are no longer verified.

        Args:
            verified: URL and API type of each verified service, as verified.
        """
        urls, read_at = self._good
        kept = {
            service_id: base
            for service_id, base in urls.items()
            if service_id in verified
            and _still_verified(base, verified[service_id], self.entry, self.api)
        }
        if len(kept) == len(urls):
            return
        self._good = (kept, read_at)
        logger.warning(
            "Backends no longer verified at registry %s, not used any more: %s",
            self.entry.url,
            ", ".join(url for url in urls.values() if url not in kept.values()),
        )


# Caches of this process, by API and registry entry
_caches: dict[tuple[str, str], RegistryCache] = {}
_caches_lock = threading.Lock()


def _reset_after_fork() -> None:
    """Replace the locks in a forked process."""
    global _caches_lock  # noqa: PLW0603
    _caches_lock = threading.Lock()
    for cache in _caches.values():
        cache.reset_lock()


os.register_at_fork(after_in_child=_reset_after_fork)


def get_cache(entry: RegistryEntry, api: str) -> RegistryCache:
    """Get the cache of a registry entry in this process.

    Args:
        entry: Registry entry.
        api: API of the backends, e.g., `tes`.

    Returns:
        Cache; a new one if the entry's configuration changed.
    """
    key = (api, entry.model_dump_json())
    with _caches_lock:
        cache = _caches.get(key)
        if cache is None:
            cache = _caches[key] = RegistryCache(entry, API_TYPES[api])
        return cache


def clear_caches() -> None:
    """Forget the backends of all registries, for example, in tests."""
    with _caches_lock:
        _caches.clear()
