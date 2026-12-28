[![ELIXIR On-Cloud](images/logo_elixir_on_cloud.png)](https://elixir-on.cloud/)

# FOCA

--8<-- "README.md:synopsis"

## Why FOCA

--8<-- "README.md:why"

## Apps built with FOCA

--8<-- "README.md:apps"

## Contents

- [Getting started](getting-started.md): install FOCA, write a minimal app,
  the example apps and the Docker image.
- [Configuration](configuration/index.md): the configuration file, overlays
  and each of its sections.
- [Authentication](authentication.md): bearer token validation for trusted
  OpenID Connect providers.
- [Access control](access-control.md): policies, roles, resource ownership
  and the permissions API.
- [Deployment](deployment.md): running in production, Kubernetes and Helm,
  Docker Compose and verifying images and charts.
- [Helm library chart](helm-chart.md): the `foca-common` chart for the Helm
  charts of apps.
- [Utilities](utilities.md): helpers for common tasks.
- Migrating to [0.26.0](migration-0.26.md),
  [0.24.0](migration-0.24.md), [0.23.0](migration-0.23.md),
  [0.22.0](migration-0.22.md), [0.21.0](migration-0.21.md),
  [0.20.0](migration-0.20.md), [0.18.0](migration-0.18.md),
  [0.17.0](migration-0.17.md), [0.16.0](migration-0.16.md),
  [0.15.0](migration-0.15.md) and [0.14.0](migration-0.14.md): breaking
  changes and how to upgrade apps.
- [Preparing for the ASGI release](preparing-for-asgi.md): what the ASGI
  release removes, with Flask, and what to use instead from FOCA 0.22 on.
- [Contributing](contributing/index.md): how to contribute, the development setup,
  versioning and releases, and the Python guidelines.
- [API reference](reference.md): the code, generated from its docstrings.
- [Changelog](changelog.md): release notes.

The project adopts [semantic versioning](https://semver.org/); while the major
version is 0, minor releases may contain breaking changes, which are listed in
the [changelog](changelog.md) and the migration notes.

## Citation

--8<-- "README.md:citation"

## License

This project is covered by the [Apache License
2.0](https://www.apache.org/licenses/LICENSE-2.0) also [shipped with this
repository](https://github.com/elixir-cloud-aai/foca/blob/dev/LICENSE).

## Contact

The project is a collaborative effort under the umbrella of [ELIXIR
On-Cloud](https://elixir-on.cloud/). Follow the link to get in touch with us
via chat or email. Please mention the name of this project for any inquiry,
proposal, question etc.
