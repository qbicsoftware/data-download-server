# Migration documentation

This directory holds the operator-facing migration documentation for the Data
Download Server. It follows the same layout as
[`qbicsoftware/data-manager-app/docs/migrations`](https://github.com/qbicsoftware/data-manager-app/tree/main/docs/migrations),
adapted to a service that owns no database schema.

| Tier | Location | Audience | Purpose |
|---|---|---|---|
| **1. Operator guide per release** | [`NEXT.md`](NEXT.md) (draft) or `released/v<version>.md` (frozen) | Operators | One file per release listing every change an existing deployment has to act on |
| **2. Index** | this file | Everyone | Explains the structure and points at the right guide |

There is no runnable-DDL tier here, unlike in `data-manager-app`. The Data
Download Server reads the QBiC measurement, access-management and openBIS data
but never creates, alters or drops the tables — `spring.jpa.generate-ddl=false`
and `spring.jpa.hibernate.ddl-auto=none` in the packaged configuration. Schema
changes ship with the services that own those schemas and are documented in
their repositories.

What remains for this repository are the changes that make an **existing
deployment** stop working or behave differently: renamed or removed property
keys and environment variables, changed defaults, new required configuration,
datasource or driver upgrades, and runtime requirements.

---

## I'm an operator deploying a release

Open the migration guide for the version you are deploying to:

- **Unreleased / on a branch:** [`NEXT.md`](NEXT.md) — the active guide for the
  next release. It is edited as changes land and is **not** authoritative for
  production until the release is published.
- **Released:** `released/v<version>.md` — immutable once published.

Each guide has a summary table of every change in the release plus a per-change
section covering:

- **What it does** — the change and the PR/issue that drives it
- **Who is affected** — which deployments, and how to tell whether you are one
- **Pre-flight** — checks to run before the upgrade
- **Apply** — the exact configuration or commands
- **Verify** — how to confirm the upgrade took effect
- **Rollback** — how to get back to the previous release
- **Operator notes** — caveats, security implications, service interruptions

### Upgrading across multiple releases

If you are upgrading from version `vA` to `vB` and releases exist in between,
apply each release's guide in version order. Configuration changes accumulate:
a key renamed in one release is still renamed in the next.

---

## I'm a developer introducing a deployment-affecting change

When your change can break a running deployment without the operator touching
it, document it:

1. **Append an entry to [`NEXT.md`](NEXT.md).** Use the template section at the
   bottom of that file. Number the entry sequentially within the release; the
   number determines the recommended apply order.
2. **Say who is affected and who is not.** "Only deployments with a
   `jdbc:mariadb:` URL" is more useful than "all deployments".
3. **Include a rollback.** If the change is not reversible, say so explicitly.
4. **Do not touch `released/`.** That directory is only written at release cut.

Typical triggers:

| Change | Example |
|---|---|
| Renamed or removed property key / env var | `USER_DB_URL` → something else |
| Changed default | TLS verification on by default |
| New required configuration | a mandatory truststore |
| Datasource or driver upgrade | MariaDB Connector/J 3.5 → 4.0 |
| Runtime requirement | JDK upgrade |
| Behaviour operators must announce | auth flow or API changes |

---

## I'm the release manager cutting a release

At release cut:

1. Confirm the target version in the root `pom.xml` (`<revision>`).
2. Freeze [`NEXT.md`](NEXT.md) — no further entries after this point.
3. Copy it to `released/v<version>.md` and update its header
   (`Previous version`, `Target release version`, `Status: released`).
4. Add a release-wide pre-flight section to the new file if the release needs
   one (backup, maintenance window, announcement).
5. Reset [`NEXT.md`](NEXT.md) to a fresh template for the subsequent release.
6. Commit the release-cut commit.

A released guide is immutable. Corrections go into the next release's guide.

---

## Naming conventions

| Artifact | Convention | Example |
|---|---|---|
| Released operator guide | `released/v<major>.<minor>.<patch>.md` | `released/v1.4.6.md` |
| Next-release draft | `NEXT.md` | (always this name) |
| Entry heading | `## Migration #<n>: <title>` | `## Migration #1: MariaDB Connector/J 4.0.0` |

The version in the file name matches the Git tag and the `<revision>` property
of the release it describes.
