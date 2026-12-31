# Migrating to 0.26.0

FOCA 0.26.0 has one breaking change: `service_page` is a section of FOCA's
configuration. Apps without a section of that name need no changes. Upgrading
from 0.23 or earlier? Start with [Migrating to 0.24.0](migration-0.24.md).

FOCA now requires `urllib3>=2.8.1` (fixes CVE-2026-141413 and CVE-2026-141414,
with which a server can exhaust the memory of an app that fetches from it). Apps
that pin an older version need to update it.

## `service_page` is a FOCA section

FOCA can serve [a static page that describes the
service](configuration/service-page.md), configured in `service_page`. The page is
off by default, so apps answer at `/` as before.

Up to 0.25, a `service_page` section was left to apps, without validation. If
your app has one, rename it, or move it to [`custom`](configuration/custom.md).
Otherwise, FOCA refuses to start because of settings it doesn't know, or, if it
knows them all, takes them as its own: with `enabled: true`, it would then publish
the page.

=== "0.25"

    ```yaml
    service_page:
      my_param: my value
    ```

=== "0.26"

    ```yaml
    custom:
      my_page:
        my_param: my value
    ```

Read it in your code from the new place, for example, with
`foca.get_config().custom`.
