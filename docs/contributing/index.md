# Contributing

The general rules for contributing to FOCA (getting started, issues, branches
and pull requests, commit messages and pull request titles with their types,
pull requests prepared with AI agents) are in the [contributing guide of
ELIXIR On-Cloud](https://github.com/elixir-cloud-aai/.github/blob/main/CONTRIBUTING.md).
This page covers what is specific to FOCA, the framework that apps such as
[Cloud Registry](https://github.com/elixir-cloud-aai/cloud-registry) are built
with.

## Commit messages and pull request titles

CI checks the title of a pull request (job `PR title`) and rechecks it when
you edit it.

Use `feat`, `fix`, `perf`, `refactor` and `style` only for changes of what is
released: the package (`foca/`), its Docker image (`docker/`) and the Helm
library chart (`charts/foca-common/`, outside its tests).

## Development

FOCA supports Python 3.11 (`requires-python` in `pyproject.toml`) to 3.15
(the classifiers).
To set up a development environment (for example, in a virtual environment) and run
the checks that CI runs:

```bash
pip install -e ".[dev]"  # the package, with the dev dependencies
pre-commit install  # run the hooks on every commit
pre-commit run --all-files  # ruff, semgrep, ast-grep, YAML, TOML, whitespace
mypy  # type checks of the package and the tests
coverage run -m pytest
coverage report -m
```

The tests marked `mongodb` need a MongoDB server on `localhost:12345`, for example:

```bash
docker run -d --rm --name mongodb-test -p 127.0.0.1:12345:27017 mongo:7.0
coverage run -m pytest
docker stop mongodb-test
```

To skip them instead, run `pytest -m "not mongodb"`; coverage is then below
100%.

CI (`.github/workflows/ci.yml`) runs the unit tests with Python 3.11,
3.12, 3.13, 3.14 and 3.15 against MongoDB 7.0, and with Python 3.13 and 3.15
against MongoDB 8.0; once more with the lowest versions of the direct
dependencies that `pyproject.toml` allows (Python 3.11 and 3.15), so that
their lower bounds stay honest; and integration tests against the [petstore
example](https://github.com/elixir-cloud-aai/foca/tree/dev/examples/petstore),
built from the FOCA images of the repository for Python 3.13 and 3.15. To
run the integration tests locally:

```bash
cd examples/petstore
docker compose build foca-petstore-root  # FOCA image
docker compose up -d --build
cd ../..
# Wait until the app accepts requests
until curl -s -o /dev/null http://localhost:8080/; do sleep 2; done
pytest tests/integration_tests.py
```

The petstore has no plugins, so CI also tests the plugin path of gateway apps
in real containers, with the [gateway
example](https://github.com/elixir-cloud-aai/foca/tree/dev/examples/gateway):
a plugin installed as a distribution runs in the app and in a Celery worker,
with MongoDB, RabbitMQ and the plugin store's key secret. It also checks request
identifiers through Gunicorn, with a second app that doesn't trust those of clients.
Locally:

```bash
cd examples/gateway
docker compose build foca-gateway-root  # FOCA image
docker compose up -d --build
cd ../..
# Wait until the app accepts requests and the worker is ready
until curl -sf -o /dev/null http://localhost:8081/openapi.json; do sleep 2; done
until curl -sf -o /dev/null http://localhost:8082/openapi.json; do sleep 2; done
until docker compose -f examples/gateway/docker-compose.yaml logs worker | grep -q ' ready\.$'; do sleep 2; done
pytest tests/integration_gateway_tests.py
```

The tests of the Helm library chart need [Helm](https://helm.sh/) and run
separately (`pytest charts/foca-common/tests`); CI (the `chart` and
`chart-install` jobs of `.github/workflows/ci.yml`) also installs the
petstore and gateway examples with their charts on a kind cluster and checks
that changes of the library chart raise its version (see [Developing the library
chart](../helm-chart.md#developing-the-library-chart)).

Run `pre-commit` in the environment with the dev dependencies: the ast-grep
hooks use the installed package. The first run sets up the other hooks, which
takes a few minutes.

The lint job also builds the documentation (see [Documentation](#documentation))
and the distributions, and checks that the ruff and semgrep versions of the
pre-commit hooks match the ones pinned in `requirements/lint.txt` and
`requirements/semgrep.txt` (update both together). semgrep is pinned in a
file of its own, as its dependencies conflict with FOCA's: install it in a
separate environment to run it outside pre-commit.

### Image scan

CI (`ci.yml`) builds the Docker images of all Python versions for every pull
request and push and scans them with [Trivy](https://trivy.dev/)
(the shared action
[`scan-image`](https://github.com/elixir-cloud-aai/.github/tree/main/actions/scan-image)
of the organisation, pinned to the commit of a release), and a weekly workflow (`scan.yml`)
scans the images of the latest release. For pushes to `dev` (in forks only if they set
`DOCKERHUB_ORG`, see below) and for releases (`release.yml`, before anything
is published), the workflows push each image by digest, untagged, scan exactly
that digest in a job without credentials or signing permissions, and only if
the scan passes attest, sign and tag it, so that the published images are the
scanned ones; a digest that fails the scan stays untagged and unsigned. The
scans fail on critical and high vulnerabilities that have a fix, and upload
the findings that have a fix (all severities) to code scanning (Security tab;
not in forks, nor for pull requests from forks, nor in the release workflow);
findings without a fix appear there once a fix is released. The weekly scan
also uploads a full report, findings without a fix included, as the workflow
artifact `trivy-report-release-image-pyV` of each run (`trivy-report.json` and
`trivy-report.txt`, a table; Actions tab, "Scan"); it is not uploaded to code
scanning. Accepted findings are left out of all results. All workflows take
the Docker Hub organization from the repository variable `DOCKERHUB_ORG` (by
default `elixircloud`), which forks set to the organization they publish to
(with the secrets `DOCKERHUB_LOGIN` and `DOCKERHUB_TOKEN`). Forks without it
publish nothing: their CI builds and scans the images locally, as for pull
requests, and passes without the secrets. In all forks, Codecov upload errors
don't fail CI. If a scan fails:

1. Fix the vulnerability if FOCA can: raise the lower bound of the dependency
   in `pyproject.toml` or update the base image (Dependabot's PRs do both).
   The stage `base` of `docker/Dockerfile` installs the Debian updates
   available at build time (`apt-get upgrade`), so a fix of a system package
   that Debian has released reaches the images with their next uncached
   build (CI and release builds are; for example, re-run CI), before the base images
   have it; locally, build with `--pull --no-cache`, as Docker otherwise
   reuses the layer with the old packages. The build fails if a package index
   can't be fetched, if updates are still kept back (for example, as they would
   remove packages; it lists them), instead of leaving them out silently
   (then decide how to install them in the stage `base`), or if the check
   for kept-back updates fails itself.
   The image has no pip, so scans don't report packages vendored by pip;
   CI fails if pip is back (`scripts/check-no-pip.sh`).
2. Otherwise (for example, no fixed version yet, or a vulnerability that does not
   affect FOCA), accept it in `.trivyignore.yaml` with the affected package
   versions (`purls`), the reason (`statement`) and an expiry date
   (`expired_at`), after which the scans fail again, so that the decision is
   reviewed. Trivy also scans for secrets (critical and high ones fail the
   scans too); accept those under `secrets:` in the same file.
3. For a released image, release a patch version once the fix is on `dev`.

The petstore example's image installs the packages of
`examples/petstore/requirements.txt` with uv. Dependabot updates their
versions and hashes, and the uv image (tag and digest) in the example's
`Dockerfile`; to update the requirements by hand, regenerate the hashes,
for example, with `uv pip compile --no-deps --generate-hashes`.

The weekly scan uses the `.trivyignore.yaml` of `dev`, so that accepting a
finding on `dev` also applies to the released images. Dependabot updates the
actions, including the pins of the shared actions (`@<commit> # vX.Y.Z`), to
new releases of `elixir-cloud-aai/.github`; the Trivy version is the
default of the shared action's `trivy-version` input. The setup is the
same as in [cloud-registry](https://github.com/elixir-cloud-aai/cloud-registry).

### Updating dependencies of the image

The builder stage of `docker/Dockerfile` installs FOCA's dependencies and its
build tools with their hashes (`--require-hashes`), from
`docker/requirements/py<version>.txt` and `build.txt`. They are compiled from
`pyproject.toml` with `scripts/compile-image-requirements.sh`, which needs uv:

- After changing dependencies in `pyproject.toml`, run the script, which keeps all
  pins that still fit. The job `Image constraints` fails if you forgot to.
- `scripts/compile-image-requirements.sh --upgrade` updates all pins. Dependabot
  updates them, too, one version and its hashes at a time. It may choose versions that
  don't fit the oldest Python version, so that `Image constraints` fails: run the script
  on its changes then, which replaces only the pins that don't fit.

The base images are given by digest, one stage per Python version, which Dependabot
updates, but it doesn't change the Python versions. Their system packages are
upgraded at build time (see [Image scan](#image-scan)), so rebuilds of the same
commit may get newer system packages. A new Python version needs a new
stage in the `Dockerfile`, an entry in `PYTHON_VERSIONS` of the script, and its file
(`tests/test_image_requirements.py` checks that they match the workflows).

Dependencies without wheels for a Python version are built in the builder stage, in
an environment of their own, whose build tools are not pinned.

## Citation metadata

FOCA is cited with the metadata in
[`CITATION.cff`](https://github.com/elixir-cloud-aai/foca/blob/dev/CITATION.cff)
([Citation File Format](https://citation-file-format.github.io/)), which
GitHub ("Cite this repository") and Zenodo use. Its `doi` is the Zenodo
concept DOI, which stays the same for all versions (see
[Citation](../index.md#citation)). Its authors follow the [citation metadata rule of the contributing
guide](https://github.com/elixir-cloud-aai/.github/blob/main/CONTRIBUTING.md#citation-metadata)
(not counting vendored files and the reformatting commits in
.git-blame-ignore-revs). CI validates the file
(`cffconvert --validate`). Before each release, `python scripts/citation.py
set X.Y.Z` sets its `version` and `date-released`, and the release workflow
fails if they don't match the release (`python scripts/citation.py check
X.Y.Z`; see [Versioning and releases](#versioning-and-releases)).

## Versioning and releases

The project adopts [semantic versioning](https://semver.org/). While the
major version is 0, minor releases may contain breaking changes. The version
is derived from git tags (via
[setuptools-scm](https://setuptools-scm.readthedocs.io/)) and available as
`foca.__version__`; builds between releases get development versions (for example,
`0.14.1.dev3+g1a2b3c4`).

The current release version is taken from one source, so that a release
doesn't need to bump it in many places: the release tag and, on `dev`, the
`version` in `CITATION.cff` (set before tagging, see below; from then on, the
latest docs show the upcoming version). The docs write it as a placeholder,
`version` in double curly braces with a space inside each pair (`VARIABLE`
in `docs/hooks.py`; this page can't show it, as it would be replaced), also
in commands and links. The docs hooks (`docs/hooks.py`) replace it with the
version of `CITATION.cff`; other double curly braces (for example, of Helm
templates) are left as they are. Files read on GitHub (for example, `README.md`)
can't use it, nor can sections of `README.md` included as snippets.
Comments, templates and tests use placeholders (for example, `1.2.3` or "this
release") and refer to sections by anchor. `tests/test_version_mentions.py`
fails if the current release version is mentioned as a release of FOCA (as
a tag, image or package, or as "release" or "version" in prose; not, for example,
as the version of a dependency) anywhere else than in `CITATION.cff`, the
changelog, the migration guides (`docs/migration-*.md`), the curated
release notes (`docs/releases/*.md`), the tests of the release tooling,
links to the notes and assets of a release, "Migrating to X" links and
headings, and statements like "From FOCA X on", which are about
that release itself; versions of tools (the `rev` of pre-commit hooks and
the comments of pinned actions) are not checked.

The version of the [Helm library chart](../helm-chart.md#releases) is
independent of FOCA's and has one source too: the `version` of
`charts/foca-common/Chart.yaml`. The docs write it like the release version,
but with `chart_version` inside the braces (`CHART_VARIABLE` in
`docs/hooks.py`). The same test fails if it is mentioned as the chart's
version (for example, `foca-common:X.Y.Z`, `--version X.Y.Z`, the tag
`chart-vX.Y.Z`, or the `version` of a dependency on the chart) anywhere
else than in `Chart.yaml`, the example apps' charts
(`examples/petstore/chart/`, `examples/gateway/chart/`), the changelog, the migration guides and
statements of what applies before, since, from or up to (until) a chart
release. As the chart's version is raised with its first change after a
release, the docs of `dev` may show a chart version that is not released
yet.

Features and fixes are merged into `dev`. Branch `main` only ever moves
forward to commits on `dev` that are released. First, shortly before the
release, set its version and date in the citation metadata, which Zenodo
archives with each release, add its curated [release notes](#release-notes)
(`docs/releases/X.Y.Z.md`, also to the `nav` of `mkdocs.yml` and to the
[changelog](../changelog.md)), and merge the change into `dev`; each version,
also each pre-release (for example, `X.Y.Zrc1`), needs its own such change:

```bash
python scripts/citation.py set X.Y.Z  # date: today (UTC), or --date YYYY-MM-DD
python scripts/release_notes.py check docs/releases/X.Y.Z.md
```

Then, to release version `X.Y.Z` from commit `<sha>` on `dev` (with that
change), after CI passed for it, in a new worktree (so that your checkout,
which may have changes of its own, stays as it is), stopping at the first
error and removing the worktree in any case:

```bash
git fetch origin &&
git worktree add --detach ../foca-release <sha> &&
(
  cd ../foca-release &&
  python scripts/citation.py check X.Y.Z &&  # as the release workflow does
  git push origin <sha>:main &&  # fails unless it is a fast-forward
  git tag -s vX.Y.Z <sha> -m "vX.Y.Z" &&
  git push origin vX.Y.Z
)
git worktree remove ../foca-release
```

If only the push of the tag failed, push it again (`git push origin vX.Y.Z`)
instead of repeating the steps: `git tag -s` refuses to replace the existing
tag (check that it is on the release commit with `git rev-parse
'vX.Y.Z^{commit}'`).

The release workflow requires a signature that GitHub verified: sign with a
GPG or SSH key that is registered as a *signing* key with your GitHub
account (an SSH authentication key is not enough), and check that the tag
shows "Verified" on GitHub. A run for an unsigned or unverified tag fails
before anything is built; the tag can't be replaced (see below), so release
the next patch version with a signed tag.

Pushing the tag triggers the [release
workflow](https://github.com/elixir-cloud-aai/foca/blob/dev/.github/workflows/release.yml),
which checks that the tag is annotated and has a signature that GitHub
verified, that the tagged commit is on `main`, that the version is neither
on PyPI nor has an image tag (`X.Y.Z` or `X.Y.Z-pyV`) on Docker Hub yet (if
one of these lookups fails, for example, while a registry is down, re-run the job),
that CI passed for the commit (a successful run of `ci.yml` for a push of
the commit to `dev`, which is why
`main` moves by fast-forward only; the job fails while CI is still running or
if there is no such run, and says to re-run the workflow once CI passed), that
its `CITATION.cff` has the release version and a date that is not in the
future (UTC) and that its curated release notes are complete, and builds the distributions
(job `prepare`, "Prepare release"; the image paths of the README, for example, the
logo, are rewritten to absolute URLs pinned to the release tag first, as PyPI
can't resolve relative ones, see `scripts/readme_images.py`), pushes
the Docker images by digest (untagged; `push`, "Push release image"; built
anew, so their OS packages are the Debian updates of that time and may be
newer than in the images that CI tested for the commit) and
scans them for vulnerabilities (`scan`, "Scan release image"; in jobs
without the Docker Hub credentials and signing identity), releases
the distributions to PyPI (`pypi`, "Release package"), attests and signs
exactly the scanned images and only then tags them `X.Y.Z-pyV` (each
Python version), `X.Y.Z` (the default Python version) and, for the highest
stable release on `main`, `latest`
(`release-image`, "Release image"), and creates a GitHub release
(`publish`, "Publish release") with the
curated notes followed by GitHub's generated ones (see [Image
scan](#image-scan) and [Release notes](#release-notes)). Tags of alpha,
beta and release candidate versions (for example, `vX.Y.Zrc1`) do not update
`latest`. These and, until 1.0.0, all other releases are GitHub pre-releases
(never marked as the latest release).

The jobs that push the images, release the package and release the images
run in the `release` environment (required reviewer), so a release needs three
approvals, in this order: pushing the images (nothing is pushed before it),
releasing the package to PyPI (after the scan) and releasing the images;
each approval covers all matrix jobs waiting for it. The CI jobs that push and publish the images of `dev`
(`ci.yml`) run in the `dev-images` environment, which allows only the branch
`dev` (CI runs only for pushes and pull requests to `dev`, so a tag trigger
in `ci.yml` would be blocked). Both environments must exist with these rules
before the workflows first use them (GitHub creates a missing environment
without any rules); `release` also allows only the tags `v*` and `chart-v*`.
The environments gate the jobs (approval, branch), not the Docker Hub
secrets (`DOCKERHUB_LOGIN`, `DOCKERHUB_TOKEN`), which are organization
secrets. Forks get `dev-images` on their first push to `dev` if they set
`DOCKERHUB_ORG`, and `release` on their first release run, both without
rules.

A tag ruleset allows only admins to create `v*` and `chart-v*` tags and
blocks updates and deletions of these tags for everyone, and GitHub releases
are immutable: once published, their assets can't be added, replaced or
deleted. The release workflow therefore creates the GitHub release as a
draft, uploads the distributions and publishes it last; a re-run finishes a
draft left by an earlier attempt and replaces its notes (they are not added
twice). If the release is already published (for example, by hand), a re-run
uploads nothing, leaves its notes as they are, and fails unless the release
has exactly the distributions that the run built
(`scripts/release_assets.py`); the error says what to do. If a release
fails, re-run only its failed jobs ("Re-run failed jobs"), never all of them
("Re-run all jobs"); re-runs of jobs in the `release` environment need a new
approval. Builds are not
reproducible, so the build jobs would build new distributions and images:
the assets of the GitHub release would then differ from the files on PyPI,
and the image tags would move to new images. The workflow therefore fails a
re-run of all jobs once the package or an image tag of the version is
published (`prepare`), and `release-image` fails before it attests, signs or
tags anything if `X.Y.Z-pyV` or `X.Y.Z` already points to another digest
(`latest` is meant to move). If the tagged commit itself is
wrong, release a new version.

### Release notes

Release notes follow the format agreed for all repositories of ELIXIR
On-Cloud:

1. An intro paragraph saying what the release brings, with a link to the
   migration guide (`docs/migration-X.Y.md`) if there is one.
2. Grouped sections, with empty ones left out, in this order:
   `## Breaking changes`, `## Features`, `## Security`, `## Fixes`,
   `## Documentation`, `## Maintenance`. They hold bullets only, and each
   bullet ends with its issue and pull request numbers, for example, `(#12, #34)`
   (several pairs separated by semicolons, as in `(#12, #34; #56, #78)`),
   without a period after them.
3. `## Commits`: GitHub's generated notes, verbatim (including "New
   Contributors"), without their `## What's Changed` header, as they credit
   the authors.
4. Last, GitHub's generated `**Full Changelog**: ...` line (no compare link
   of our own).

The curated notes in `docs/releases/X.Y.Z.md` (for pre-releases, for example,
`X.Y.Zrc1.md`) hold parts 1 and 2, without a title (the release's title is
its tag); add them in the pull request that sets the citation metadata of
the release, to the `nav` of `mkdocs.yml` (under "Changelog"; the docs build
fails otherwise) and to the list in the [changelog](../changelog.md). The
release workflow adds parts 3 and 4 from GitHub's
[generate-notes](https://docs.github.com/en/rest/releases/releases#generate-release-notes-content-for-a-release)
API, as `gh release create --generate-notes` would, but always since the
previous `v*` tag (never a tag of the library chart; for a final release,
the previous final release, so that its list covers all changes since
then, as its curated notes do; for a pre-release, the previous release of
either kind; tags without a published GitHub release, for example, of a failed
release, are skipped), and without the pull requests that only changed
the library chart, which has its own releases (see
[Releases](../helm-chart.md#releases) of the chart; `scripts/release_notes.py generated`), and publishes the
result as the release's notes, so they need no editing on GitHub
afterwards. Generated notes in an unexpected format (without the
`**Full Changelog**` line) are kept as they are, with a warning, as the
distributions are published by then; so are pull requests whose files
can't be listed.

Curated notes are required once any other release has notes (in this
repository, for every release now, pre-releases included): the
release workflow and the CI job "Release readiness" fail without them
(`scripts/release_notes.py require`; only a repository without any notes in
`docs/releases/` gets GitHub's generated notes alone). Curated notes are
published as written, so the release workflow fails before anything is
published if they contain `TODO` or are not in the agreed format
(`scripts/release_notes.py check`): an intro paragraph, then only the
sections above, bullets ending with their numbers, none of the parts that
the workflow adds, and no links to versions that move (the root of the
docs, `/en/latest/` or `/en/stable/`, or branches such as `dev` and `main`), as the
release's notes never change: link to the release's docs and files instead
(for example, `https://foca.readthedocs.io/en/vX.Y.Z/migration-X.Y/` or
`blob/vX.Y.Z/`). Relative links (for example, to pages of the docs) are rejected
too, as they don't resolve in GitHub releases. The CI job "Release
readiness" runs the same checks for the version in `CITATION.cff` while it is
not tagged: on pull requests as warnings (so that a pull request that sets
the citation metadata without notes still passes, but shows them) and in
forks (which often lack the upstream repository's later tags), on pushes to
`dev` as errors. Check the notes locally with `python
scripts/release_notes.py check docs/releases/X.Y.Z.md`; the script is tested
in `tests/test_release_notes.py`.

The Helm library chart `foca-common` (`charts/foca-common`) is versioned and
released separately, from signed tags `chart-vX.Y.Z`, and published after
approval in the `release` environment; see [releases of the library
chart](../helm-chart.md#releases).

## Python guidelines

Most of the following is checked by pre-commit and CI; the rest is checked in
reviews.

- **Packaging:** the package, its dependencies and the configuration of the
  tools are in `pyproject.toml`; runtime dependencies in
  `project.dependencies`, with lower bounds that the lowest-dependencies job
  tests, and those for development and the documentation in the extras `dev`
  and `docs`. The versions of the lint and release tools are pinned in
  `requirements/`. Don't add `setup.py`.
- **Compatibility:** FOCA is a library: code must work with all supported
  Python versions (ruff's `target-version` and mypy's `python_version` are
  the lowest) and dependency versions. Changes that break apps need a `!` in
  the title and an entry in the migration notes of the next release.
- **Formatting and linting:** [ruff](https://docs.astral.sh/ruff/) formats
  the code (`ruff format`, compatible with Black, 88 characters per line) and
  lints it (`ruff check`) with the rule set shared by FOCA and FOCA apps:
  pycodestyle, Pyflakes, isort, flake8-bugbear, flake8-comprehensions,
  flake8-simplify, Pylint, Ruff's own rules, pyupgrade, bandit (security),
  logging format and pydocstyle (`pyproject.toml`, where each ignored rule
  says why). Prefer explicit checks to suppressions (`# noqa`,
  `# type: ignore`); justify the rare exceptions in a comment on the line.
- **Further checks:** [semgrep](https://semgrep.dev/) checks for security
  issues that ruff doesn't cover (rules in `.semgrep/`, for example, JWTs decoded
  without verification) and [ast-grep](https://ast-grep.github.io/) for
  anti-patterns (rules in `.ast-grep/`, for example, the root logger or `print()` in
  the package), each rule with tests (`.semgrep/foca.py` and
  `.semgrep/foca.test.yaml`, `.ast-grep/rule-tests/`). Rules shared with FOCA
  apps (proTES, proWES, trs-filer, Cloud Registry) are kept identical there,
  with their tests, except for the files they apply to (and, for
  `flask-import`, the severity, see below). Suppress a false positive with
  `# nosemgrep: <rule-id>` or `# ast-grep-ignore: <rule-id>` on the line
  before, with the reason in a comment.
- **No new Flask internals:** FOCA is moving to Connexion 3 on ASGI, without
  Flask. The ast-grep rule `no-new-flask-internals` (severity `error`) fails on
  imports of Flask and its extensions, Werkzeug, Connexion's Flask modules, and
  Connexion's `request` and `context`, in `foca/`, except in the modules that
  still need them in 0.22, listed in the rule; remove a module from that list
  once it no longer needs Flask. The rule `flask-import`, shared with FOCA
  apps, reports the same imports in the examples, as `warning` from FOCA 0.22
  and as `error` from the ASGI release, when apps update their copies (see
  [Finding Flask imports](../migration-0.22.md#finding-flask-imports)). In
  FOCA's CI and pre-commit hook, it is an `error` already
  (`ast-grep scan --error=flask-import`): the examples use FOCA's own helpers
  (`foca.context`, `foca.errors`) and plain return values, as the guides for controllers
  recommend.
- **Docstrings:** Google-style docstrings at all levels: packages, modules,
  classes, methods and functions, also private ones and tests, with a
  one-line summary and, where applicable, the sections `Args`, `Returns` (or
  `Yields`), `Raises` and, for classes, `Attributes`; consider `Examples` and
  `Note`. Ruff's pydocstyle rules (Google convention) check those of public
  objects and their `Args`; reviews check the others. The [API
  reference](../reference.md) is generated from them.
- **Type hints:** complete type hints for all functions and methods (also of
  the tests), including `*args` and `**kwargs`, and generic types with their
  parameters (for example, `dict[str, Any]`, not `dict`); add hints to module-level
  variables and to local variables whose type isn't obvious.
  [mypy](https://mypy.readthedocs.io/) checks the hints, and that functions
  and generic types have them (`disallow_untyped_defs`,
  `disallow_any_generics`); reviews check those of variables. The package is
  typed (`py.typed`), so apps rely on its hints.
- **Tests:** [pytest](https://docs.pytest.org/), with coverage measured by
  [coverage](https://coverage.readthedocs.io/): keep it at 100% of `foca`,
  which is enforced: `coverage report` (and CI) fails below 100%
  (`fail_under` in `pyproject.toml`), and so do Codecov's checks of the whole
  code and of the changes of a pull request (`codecov.yml`). Add tests that
  fail without your change.

## Documentation

Update the documentation with every change that affects it: the pages in
`docs/`, the README and the docstrings. Describe user-visible changes in the
pull request; breaking changes also in the migration notes of the next
release (`docs/migration-<version>.md`).

This documentation is built with [MkDocs](https://www.mkdocs.org/) and
[Material for MkDocs](https://squidfunk.github.io/mkdocs-material/), from
`docs/` and `mkdocs.yml`, by Read the Docs and in CI; warnings, for example, of
broken links, fail the build. The [API reference](../reference.md) is generated
from the docstrings with [mkdocstrings](https://mkdocstrings.github.io/). To
build it locally, or serve it with live reloading:

```bash
pip install -e ".[docs]"
mkdocs build --strict  # into `site/`, ignored by Git
mkdocs serve
```
