# `service_page`

A static page that tells people what the service is, for apps without a
frontend: by default, FOCA apps answer with `404` at `/`, so people who open the
address of an API in a browser learn nothing about it. Once enabled, FOCA serves
the page itself, from the configuration, without code of your own. It is **off by
default**; leave it off for apps that have a frontend at the same address.

If your app has a `service_page` section of its own, rename it (see [Migrating to
0.26.0](../migration-0.26.md)).

## Enabling the page

If your app [serves its service info](service-info.md#serving-the-service-info)
with FOCA's controller and without authentication, one setting is enough:

```yaml
service_page:
  enabled: true
```

`GET /` then returns a page with:

- the name and description of the service, its operator, and links to its
  documentation and contact, from the [service info](service-info.md);
- links to the Swagger UI and the specification of each API in
  [`api.specs`](api.md) for which the app serves them.

To enable the page for your deployment:

1. Set `enabled: true` in the configuration of the deployment, for example in a
   [config overlay](index.md#environment-specific-configuration) or in the
   values of its [Helm chart](#helm-charts).
2. Describe in `operation` how people get access and use the service.
3. Add the links that apply to you, such as those to your privacy policy and
   terms of use.
4. Run [`foca check-config`](../cli.md), or start the app: invalid settings stop
   it, naming the setting.
5. Open the address of the app in a browser.

## Example

```yaml
service_page:
  enabled: true
  title: Task service
  description: Runs containerized tasks on the cluster of Example Institute.
  operation: |
    Use this service through the [portal](https://portal.example.org/), or
    send requests to its API with an **access token**.

    - Request access at the [help desk](mailto:help@example.org).
    - Send your token in the header `Authorization: Bearer <token>`.
  source_code_url: https://code.example.org/task-service
  documentation_url: https://docs.example.org/
  contact_url: mailto:support@example.org
  extra_links:
    - label: Service status
      url: https://status.example.org/
  privacy_policy_url: https://example.org/privacy
  terms_url: https://example.org/terms
  imprint_url: https://example.org/imprint
  accessibility_url: https://example.org/accessibility
  logo_url: https://example.org/logo.svg
  logo_url_dark: https://example.org/logo-dark.svg
  favicon_url: https://example.org/favicon.png
  theme:
    light:
      background: "#ffffff"
      text: "#1f2328"
      primary: "#0b57d0"
      muted: "#59636e"
    dark:
      background: "#121417"
      text: "#e6e8eb"
      primary: "#8ab4f8"
      muted: "#a3abb5"
    font_family: Open Sans, sans-serif
  footer: Funded by [Example Agency](https://agency.example/).
```

## Settings

All settings are optional:

| Setting | Description |
| --- | --- |
| `enabled` | Whether to serve the page; `false` by default. |
| `path` | Path of the page; `/` by default. Another path (for example, `/about`) consists of segments of letters, digits and `._~-`, without a trailing slash. |
| `title` | Name of the service; by default, `name` of the [service info](#values-from-the-service-info). |
| `description` | What the service is, as plain text; by default, `description` of the service info. |
| `operation` | How this deployment is used, in [Markdown](#markdown), for example, how to get access. |
| `source_code_url` | Link to the source code. |
| `documentation_url` | Link to the documentation; by default, `documentationUrl` of the service info. |
| `contact_url` | Link to a contact, also a `mailto:` one; by default, `contactUrl` of the service info. |
| `extra_links` | List of further links, each with a `label` and a `url`. |
| `privacy_policy_url`, `terms_url`, `imprint_url`, `accessibility_url` | Links to legal texts; each is shown if set. |
| `logo_url`, `logo_url_dark` | Images shown at the top; `logo_url_dark` replaces `logo_url` in dark mode. They are decorative, as the title follows, so they have no text alternative. |
| `favicon_url` | Icon of the page. |
| `theme.light`, `theme.dark` | Colors in light and dark mode: `background`, `text`, `primary` (links) and `muted` (less important text), each as `#rgb` or `#rrggbb`. |
| `theme.font_family` | Names of font families, separated by commas; `system-ui, sans-serif` by default. Only fonts on the reader's device are used, as the page loads none. |
| `footer` | Text at the end of the page, in [Markdown](#markdown). |

The page has the language English; `operation`, `footer` and other values can't
change that.

### URLs

URLs must be `https` URLs or relative references, such as `/privacy`; links to
people (`contact_url`, and links in `operation` and `footer`) can also be
`mailto:` URLs. Any other URL, such as an `http:` or `javascript:` one, or one
starting with `//`, stops the app on startup. Relative references are resolved by
browsers against the address of the page.

### Markdown

`operation` and `footer` support a small subset of Markdown:

- paragraphs, separated by blank lines;
- bulleted lists, with items starting with `- ` or `* `;
- links: `[label](https://example.org)`; parentheses in the address must come in
  pairs and not be nested, so write others as `%28` and `%29`;
- bold text: `**text**`;
- code: text between backticks.

They can't be nested, for example, a link can't be bold. Anything else, such as
headings or HTML, is shown as it is written. Images are refused.

### Colors

Set the same `theme` and logo for all services of a deployment to give them one
look, for example, that of your portal. Colors that you don't set keep the default
of their mode, so set those of both modes. FOCA logs a warning on startup for
colors whose contrast to the background is below 4.5:1, which many people can't
read (level AA of
[WCAG 2](https://www.w3.org/TR/WCAG22/#contrast-minimum)).

### Values from the service info

`title`, `description`, `documentation_url`, `contact_url` and the operator
(`organization`) come from the [service info](service-info.md) only if the app
serves that with FOCA's controller and without authentication, and if no decorator
of yours is around the controller, as that could refuse requests. Otherwise, the
page could publish what the API protects, so FOCA leaves them out, and refuses to
start if `title` isn't set. The operator can't be set in `service_page`; name it in
`footer` in that case. FOCA can't see restrictions elsewhere, such as in a reverse
proxy or a `before_request` function of your app: if one of them protects the
service info, don't enable the page, or serve it where they apply, too.

URLs of the service info that the page can't link to (for example, `http:` URLs)
are left out, with a warning in the logs; set `documentation_url` or `contact_url`
instead.

The page is rendered once, on startup. [Fields computed at
runtime](service-info.md#fields-computed-at-runtime) have the values of that time.

## Behavior

- FOCA refuses to start if the app serves another route at `path`, for example, if
  one of its APIs has the operation `GET /`. Set another `path` in that case.
  Routes that your code adds after `Foca.create_app()` aren't checked.
- The page answers `GET` and `HEAD` requests. The APIs of the app, their
  specifications and Swagger UIs, and all other paths work as before.
- Links to the APIs are relative, so they also work if a reverse proxy serves the
  app below a path prefix. With the default `path`, the address of the page must
  then end with a slash (for example, `https://api.example.org/my-app/`), so
  configure the proxy to redirect to it. The address with any other `path` must not
  end with one.
- If the Swagger UI or the specification of an API is turned off (see
  [`connexion`](api.md)), the page doesn't link to it. If both are, it doesn't name
  the API either. The API for managing permissions is never linked.

## Security

- **The page is public.** It needs no token, also with [access
  control](access-control.md) enforced. Put nothing into `service_page` that isn't
  meant for everyone, such as internal addresses. FOCA adds only what the
  app itself serves to everyone anyway (see
  [above](#values-from-the-service-info)).
- **No value is interpreted as HTML.** All values are escaped, and the supported
  Markdown is turned into elements by FOCA's own template, so there is no HTML to
  sanitize.
- **The page runs no scripts** and has no forms. Its `Content-Security-Policy`
  refuses everything but its own style sheet, by its hash, and images from the
  hosts of `logo_url`, `logo_url_dark` and `favicon_url`. Other sites can't show it in
  a frame.
- **Nothing is loaded from other hosts by default.** With an image on another
  host, that host sees the IP addresses of your readers; host images yourself, and
  name the host in your privacy policy if you don't.
- A reverse proxy that sets a `Content-Security-Policy` of its own must not replace
  that of the page with a weaker one.

## Helm charts

Charts built with the [library chart](../helm-chart.md) pass the section to the app
with the rest of `config`, so they need no changes:

```yaml title="values.yaml"
config:
  service_page:
    enabled: true
    operation: |
      Request access at the [help desk](mailto:help@example.org).
    privacy_policy_url: https://example.org/privacy
```

Keep values that several apps share, such as `theme`, `logo_url` and the links to
legal texts, in one values file, and pass it to each release with a further `-f`.

::: foca.models.config.ServicePageConfig
    options:
      members: false

::: foca.models.config.ServicePageLinkConfig
    options:
      members: false

::: foca.models.config.ServicePageThemeConfig
    options:
      members: false

::: foca.models.config.ServicePageColorsConfig
    options:
      members: false

::: foca.models.config.ServicePageDarkColorsConfig
    options:
      members: false
