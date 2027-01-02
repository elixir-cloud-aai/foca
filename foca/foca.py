"""Class for setting up and initializing a FOCA-based microservice."""

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from celery import Celery
from connexion import App

from foca.api.register_openapi import register_openapi
from foca.api.service_info import check_service_info
from foca.api.service_page import register_service_page
from foca.config.access import _get_app_config, _use_config
from foca.config.config_parser import ConfigParser
from foca.database.register_mongodb import register_mongodb
from foca.errors.exceptions import register_exception_handler
from foca.factories.celery_app import _create_celery_app
from foca.factories.connexion_app import create_connexion_app
from foca.plugins import runtime
from foca.plugins.runtime import GatewayApp
from foca.security.access_control.enforcement import register_opt_in_header
from foca.security.access_control.register_access_control import (
    _register_policy_collection,
    check_access_control_config,
    check_opt_in_roles,
    register_access_control,
)
from foca.security.cors import _enable_cors

# Get logger instance
logger = logging.getLogger(__name__)

_no_startup_writes: ContextVar[bool] = ContextVar(
    "foca_no_startup_writes", default=False
)


@contextmanager
def no_startup_writes() -> Iterator[None]:
    """Keep `Foca` instances created in the context from writing on startup.

    For tools that load the module of an app, which may create the app.

    Yields:
        Nothing.
    """
    token = _no_startup_writes.set(True)
    try:
        yield
    finally:
        _no_startup_writes.reset(token)


class Foca:
    """Create Connexion and Celery apps from a FOCA configuration."""

    def __init__(
        self,
        config_file: Path | str | Sequence[Path | str] | None = None,
        custom_config_model: str | None = None,
        gateway: GatewayApp | None = None,
    ) -> None:
        """Instantiate FOCA class.

        Args:
            config_file: Path to application configuration file in YAML
                format, or sequence of paths to configuration files that are
                merged in order. Files listed in environment variable
                `FOCA_CONFIG_OVERLAY` are merged afterwards. Relative file
                paths in the configuration are resolved against the directory
                of the first file. Cf. :py:class:`foca.models.config.Config`
                for required file structure.
            custom_config_model: Path to model to be used for custom config
                parameter validation, supplied in "dot notation", for example,
                ``myapp.config.models.CustomConfig`, where ``CustomConfig``
                is the actual importable name of a `pydantic` model for
                your custom configuration, deriving from ``BaseModel``.
                FOCA will attempt to instantiate the model with the values
                passed to the ``custom`` section in the application's
                configuration, if present. Wherever possible, make sure
                that default values are supplied for each config
                parameters, so as to make it easier for others to
                write/modify their app configuration.
            gateway: Settings of a gateway app (for example, proTES) for its plugin
                host (cf. :py:mod:`foca.plugins.runtime`); configurations
                with keys of earlier middleware stacks are then refused.
                A process serves one gateway app: all instances with
                settings must pass the same ones, instances without them
                leave them alone (cf.
                :py:func:`foca.plugins.runtime.configure`).

        Raises:
            RuntimeError: Other gateway settings are configured in the
                process (cf. :py:func:`foca.plugins.runtime.configure`).

        Attributes:
            config_file: Path(s) to application configuration file(s), as
                passed.
            config_files: Paths to all merged configuration files, including
                overlays from `FOCA_CONFIG_OVERLAY`.
            config_dir: Directory that relative file paths in the
                configuration are resolved against, i.e., the directory of
                the first configuration file, or the current working
                directory if no file was passed. Apps can use it to resolve
                paths in their custom configuration the same way.
            custom_config_model: Path to model to be used for custom config
                parameter validation, supplied in "dot notation", for example,
                ``myapp.config.models.CustomConfig`, where ``CustomConfig``
                is the actual importable name of a `pydantic` model for
                your custom configuration, deriving from ``BaseModel``.
                FOCA will attempt to instantiate the model with the values
                passed to the ``custom`` section in the application's
                configuration, if present. Wherever possible, make sure
                that default values are supplied for each config
                parameters, so as to make it easier for others to
                write/modify their app configuration.
            conf: App configuration. Instance of
                :py:class:`foca.models.config.Config`.
            gateway: Settings of a gateway app, if any.
        """
        self.config_file = config_file
        self.custom_config_model: str | None = custom_config_model
        parser = ConfigParser(
            config_file=self.config_file,
            custom_config_model=self.custom_config_model,
            format_logs=True,
            gateway=gateway is not None,
        )
        self.conf = parser.config
        self.config_files: list[Path] = parser.config_files
        self.config_dir: Path = parser.config_dir
        self.gateway = gateway
        self._startup_writes = True
        if gateway is not None:
            runtime.configure(gateway, self.conf)
        logger.info("Log formatting configured.")
        if not self.config_files:
            logger.info("Default app configuration used.")
        if _no_startup_writes.get():
            self.disable_startup_writes()

    def _create_base_app(self) -> App:
        """Create Connexion app with error handler and databases.

        Returns:
            Connexion application instance.
        """
        # Create Connexion app
        cnx_app = create_connexion_app(self.conf)
        logger.info("Connexion app created.")

        # Register error handlers
        cnx_app = register_exception_handler(cnx_app, self.conf.exceptions)
        logger.info("Error handler registered.")

        # Register MongoDB
        if self.conf.db:
            _get_app_config(cnx_app.app).db = register_mongodb(self.conf.db)
            logger.info("Database registered.")
        else:
            logger.info("No database support configured.")

        return cnx_app

    def create_app(self) -> App:
        """Set up and initialize FOCA-based Connexion app.

        Returns:
            Connexion application instance.

        Raises:
            foca.api.service_info.InvalidServiceInfo: The service info,
                including fields computed at runtime, is invalid, or the API
                specifications route operations to
                `foca.api.service_info.getServiceInfo`, but no service info is
                configured.
            ValueError: Gateway plugins cannot be loaded (cf.
                :py:class:`foca.plugins.PluginHost`), or operations routed to
                the controllers of
                :py:mod:`foca.security.access_control.ownership_server` do not
                enforce access control policies, group settings keep all
                group mappings from applying, or no admin is configured and
                `security.access_control.require_admin` is set (cf.
                :py:func:`foca.security.access_control.register_access_control.register_access_control`),
                or the service page cannot be served (cf.
                :py:func:`foca.api.service_page.register_service_page`).
            RuntimeError: Other gateway settings, or the gateway settings
                of another FOCA app, are configured in the process (cf.
                :py:func:`foca.plugins.runtime.configure`).
        """
        # Serve only the gateway app whose configuration hosts are built from
        if self.gateway is not None:
            runtime.configure(self.gateway, self.conf, serve=True)

        cnx_app = self._create_base_app()

        # Enable cross-origin resource sharing
        if self.conf.security.cors.enabled is True:
            _enable_cors(cnx_app.app, self.conf.security.cors)
            logger.info("CORS enabled.")
        else:
            logger.info("CORS not enabled.")

        # Opt-in roles: responses depend on the header asking for them
        access_control = self.conf.security.access_control
        if access_control.opt_in_roles:
            register_opt_in_header(cnx_app.app, access_control.opt_in_header)
            check_opt_in_roles(access_control, self.conf.security.cors)

        # Register OpenAPI specs
        if self.conf.api.specs:
            cnx_app = register_openapi(
                app=cnx_app,
                specs=self.conf.api.specs,
                enforce_access_control=(self.conf.security.access_control.enforce),
            )
        else:
            logger.info("No OpenAPI specifications provided.")

        # Register permission management and casbin enforcer
        if self.conf.security.access_control.enabled:
            cnx_app = register_access_control(
                cnx_app=cnx_app,
                mongo_config=self.conf.db,
                access_control_config=self.conf.security.access_control,
            )
            logger.info("Access control registered.")
        else:
            logger.info("Access control not enabled.")

        # Check service info, including fields computed at runtime, and that
        # it is configured if served
        check_service_info(cnx_app.app)

        # Serve the page describing the service, once all other routes are
        # registered, as it must not take the path of one
        if self.conf.service_page.enabled:
            register_service_page(cnx_app.app, self.conf.service_page)

        # Load the plugins once, so that problems stop the app on startup;
        # each process creates its own host on first use (after forks), so
        # plugins are instantiated (`setup()`) once more there
        if self.gateway is not None:
            create_indexes = self._startup_writes and (
                self.conf.db is None or self.conf.db.create_indexes_on_startup
            )
            host = runtime.create_host()
            if host.gateway_id is None:
                logger.warning(
                    "Routing loops are not detected, as this gateway has no name "
                    "for 'Via' headers: set 'server.public_url' or "
                    "'plugins.gateway_id'."
                )
            try:
                # the plugins' store: its indexes (writes to the store
                # create them too, so the app may start without them) and
                # expiry capped at the current max_ttl; errors are logged
                if create_indexes:
                    host.setup_store()
                else:
                    host.warn_store_settings()
            finally:
                host.close()
            if self.gateway.backends is not None:
                # validates the backend list only; requests build their own
                runtime.get_backend_list()
            logger.info("Gateway plugins checked.")
        elif self.conf.plugins is not None:
            logger.warning(
                "Section 'plugins' is configured, but the app is no gateway"
                " (cf. 'Foca(gateway=...)'); plugins are not loaded."
            )

        return cnx_app

    def create_indexes(self) -> None:
        """Create the configured indexes, and set up the store of gateway plugins.

        This is what `Foca.create_app()` does on startup, unless
        `db.create_indexes_on_startup` is unset.

        Raises:
            foca.database.register_mongodb.IndexConflictError: A configured index
                conflicts with an existing one, or stored documents violate it.
            pymongo.errors.PyMongoError: Indexes can't be created for another reason.
            ValueError: No databases are configured.
        """
        if self.conf.db is None or not self.conf.db.dbs:
            raise ValueError("No databases configured ('db.dbs')")
        register_mongodb(self.conf.db, create_indexes=True)
        if self.gateway is not None:
            runtime.configure(self.gateway, self.conf, serve=True)
            host = runtime.create_host()
            try:
                host.setup_store(strict=True)
            finally:
                host.close()

    def disable_startup_writes(self) -> None:
        """Turn off the steps of startup that write to the database."""
        # Not only via `db`: gateway apps without that section have a plugin store
        self._startup_writes = False
        if self.conf.db is not None:
            self.conf.db.create_indexes_on_startup = False
        self.conf.security.access_control.sync_policies_on_startup = False

    def use_config(self) -> None:
        """Use the configuration without creating an app, for example, in scripts.

        Outside app contexts, :py:func:`foca.get_config` then returns this
        configuration, and :py:func:`foca.get_collection` its collections,
        including that of the stored policy rules if access control is
        enabled; neither an app nor an app context is needed. The databases
        are registered without creating indexes, and nothing else of the
        startup of apps runs (for example, no policies are synced), so nothing is
        written to the database. What only apps register (for example, the enforcer
        of access control) isn't available: scripts that need it create the
        app, with :py:meth:`foca.Foca.disable_startup_writes` if they must not
        write.

        The most recent of this call and the creation of an app (of any
        `Foca` instance) decides which configuration is used outside app
        contexts; in an app context, it is that of the app. Calling it again,
        or creating an app of this instance afterwards, reuses the registered
        databases.

        Raises:
            ValueError: Access control is enabled, and the collection of the
                stored policy rules is configured as one of the app's (cf.
                `security.access_control.collection_name`).
        """
        if self.conf.db is not None:
            # registers in place: `register_mongodb()` returns `conf.db`
            register_mongodb(self.conf.db, create_indexes=False)
        access_control = self.conf.security.access_control
        if access_control.enabled:
            self.conf.db = _register_policy_collection(
                config=self.conf,
                mongo_config=self.conf.db,
                access_control_config=access_control,
                create_indexes=False,
            )
        _use_config(self.conf)

    def _check_worker_config(self) -> None:
        """Run the checks of the configuration that apps run on startup.

        Those of what a worker doesn't register or serve aren't run, e.g., of
        API specifications, and of fields of the service info computed at
        runtime, whose functions may need what the app registers.
        """
        access_control = self.conf.security.access_control
        if access_control.enabled:
            check_access_control_config(access_control, self.conf.security.auth)
        if access_control.opt_in_roles:
            check_opt_in_roles(access_control, self.conf.security.cors)

    def create_celery_app(self) -> Celery:
        """Set up and initialize FOCA-based Celery app.

        Returns:
            Celery application instance.

        Raises:
            ValueError: Background tasks aren't configured, or the configuration
                of access control fails the checks of apps (cf.
                :py:func:`foca.security.access_control.register_access_control.check_access_control_config`),
                or a periodic job has an invalid schedule.
        """
        cnx_app = self._create_base_app()

        # Create Celery app
        if self.conf.jobs:
            self._check_worker_config()
            celery_app = _create_celery_app(cnx_app.app)
            logger.info("Support for background tasks set up.")
        else:
            raise ValueError(
                "No support for background tasks configured. Please use the "
                "'jobs' keyword section in your configuration file."
            )

        return celery_app
