# Migrating to 0.24.0

FOCA 0.24.0 has one breaking change: the permissions API and the role
helpers and endpoints refuse users that no trusted issuer has (see [Users of
no trusted issuer are refused](#users-of-no-trusted-issuer-are-refused)).
Apps and deployments need no action, unless an app grants roles to such
users itself; clients that still name users without the namespace of their
issuer need to name them as `<namespace>|<subject>`. Apps with plugins of
foca-plugins need a release of foca-plugins that allows FOCA 0.24 (see
[Plugins of foca-plugins](#plugins-of-foca-plugins)).

## Users of no trusted issuer are refused

Since 0.23.0, users are named in rules as `user:<namespace>|<subject>`, also
with a single trusted issuer (see [Subjects are always namespaced by
issuer](migration-0.23.md#subjects-are-always-namespaced-by-issuer)). Rules
and roles of users without such a namespace apply to nobody, but up to
0.23.0, the APIs still stored them, so that clients written for 0.22 granted
roles that never applied.

With the access control models that FOCA ships and an issuer that
namespaces its subjects (`namespace: ""` keeps the subjects of an issuer
bare, and bare users valid), FOCA 0.24.0 refuses such users where they
would get rules or roles:

- The permissions API (`POST` and `PUT`) answers `400` with the code
  `unknown-user` at the value's pointer (for example, `#/rule/v0`; see [invalid
  requests](problems/invalid-request.md#codes-of-the-permissions-api)).
- The endpoints for managing roles answer `400` with the code
  `unknown-user` at the subject's path parameter (for example, `userId`), and
  `grant_role()` and `add_owner()` raise `UnknownUser`, a `ValueError`
  (importable from `foca.security.access_control`), also when the user has
  the role already.

Stored rules and roles of such users can still be deleted or revoked, and
stored owners still count as owners: the last owner can't be revoked or
downgraded, nor can an owner whose role applies while only such users would
be left as owners. Custom models, which may match users in other ways, are
not checked.

To adapt clients, name users as `<namespace>|<subject>`, where the
namespace is the issuer unless set in `security.auth.issuers[].namespace`
(for example, `https://login.example.org/oidc/|bob`). To keep subjects bare, set
`namespace: ""` for the trusted issuer.

## Plugins of foca-plugins

The packages of foca-plugins cap the version of FOCA, and at the time of
this release none allows 0.24: foca-plugins 0.4.0 requires `foca<0.24`.
Apps with these plugins (for example, proTES) can't install FOCA 0.24 until
foca-plugins 0.5.0, which is to raise the cap to `foca<0.25`
([foca-plugins#137](https://github.com/elixir-cloud-aai/foca-plugins/pull/137)),
as dependency resolution or `uv pip check` fails. So the order is the FOCA
tag, then foca-plugins 0.5.0, tested against 0.24, then the apps.
