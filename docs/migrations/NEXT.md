# Migration: Next release

**Current pom version:** 1.4.5
**Target release version:** TBD *(renamed to `released/v<version>.md` at release cut)*
**Status:** under development

> **To operators:** This document describes deployment changes for the
> **upcoming, unreleased** Data Download Server version. It is actively edited
> as changes land. Do **not** apply anything listed here to production until the
> release is published and this file has moved to `released/v<version>.md`.

For the structure of this directory, see [`README.md`](README.md).

---

## Summary of deployment changes in this release

> *Append a row here whenever a deployment-affecting change is added. Numbering
> is sequential within the release and determines the recommended apply order.*

| # | Change | Affected deployments | Risk |
|---|---|---|---|
| 1 | MariaDB Connector/J 4.0.0: TLS is enabled and verified by default (`sslMode=verify-full` instead of `disable`) | every datasource that connects with a `jdbc:mariadb:` URL and/or `org.mariadb.jdbc.Driver` | **High** if the server offers no TLS, or offers a certificate the JVM does not trust / whose SAN does not match the JDBC host. **None** for `jdbc:mysql:` / MySQL Connector/J deployments |

There is no schema change in this release. Nothing in this guide moves data, and
no rollback destroys data.

---

## Release-wide pre-flight

The change is configuration, not data, so a database backup is not required.
Record what you are running before you start:

1. **Record the deployed artifact and its configuration.**
   ```bash
   ls -l /opt/app/rest-server-*.jar
   cp /opt/app/application.properties /opt/app/application.properties.bak
   ```
2. **Confirm the runtime is Java 21 or newer.** The application already requires
   this (`maven.compiler.target=21`); the driver's own minimum of Java 17 is
   therefore not an additional constraint.
   ```bash
   java -version   # expect 21+
   ```
3. **Identify the driver of each datasource.** The service has two, and the
   driver is chosen per datasource:

   | Datasource | URL key | Driver key | Env override |
   |---|---|---|---|
   | Main (JPA, measurements) | `spring.datasource.url` | `spring.datasource.driver-class-name` | `USER_DB_URL`, `USER_DB_DRIVER` |
   | Access management / ACL | `qbic.access-management.datasource.url` | `qbic.access-management.datasource.driver-class-name` | `ACCESS_DB_URL`, `ACCESS_DB_DRIVER` |

   The access-management datasource falls back to the main one when its keys are
   empty. A datasource is affected when its URL starts with `jdbc:mariadb:` or
   its driver class is `org.mariadb.jdbc.Driver`. The packaged default is still
   `com.mysql.cj.jdbc.Driver`, so a deployment that never overrides the driver
   and uses a `jdbc:mysql:` URL is **not** affected by this release.
4. **Decide the target `sslMode` for each affected datasource** (see below).
   Adding `sslMode=...` to the URL is backwards compatible: the current 3.5.x
   driver understands the same option, so the configuration can be rolled out
   before the new artifact.

### Recommended upgrade sequence

Configuration first, artifact second. The URL option works on both driver
versions, so an intermediate state is safe; the reverse order is not, because a
4.0.0 driver started with a plaintext configuration fails on the first
connection.

| Step | Action | Notes |
|---|---|---|
| 1 | Record jar + configuration | Pre-flight step 1 |
| 2 | Decide `sslMode` per affected datasource | `disable`, `trust`, `verify-ca` or `verify-full` + truststore |
| 3 | Add `sslMode=...` to the affected URLs | Restart required; still runs the 1.4.5 artifact |
| 4 | Verify the service is healthy on the old artifact | Confirms the URL option is accepted |
| 5 | Deploy the new artifact | Rolling restart; no data migration to wait for |
| 6 | Run *Verify* below | Confirms TLS is actually in use / connections succeed |

---

## Migration #1: MariaDB Connector/J 4.0.0 — TLS by default

| Field | Value |
|---|---|
| **PR** | [#169](https://github.com/qbicsoftware/data-download-server/pull/169) |
| **Scope** | runtime dependency bump plus datasource configuration |
| **Affects** | deployments connecting with the MariaDB driver (`jdbc:mariadb:` URL or `org.mariadb.jdbc.Driver`) |
| **Reversible** | yes — redeploy the previous jar; no schema or data change |

### What it does

`org.mariadb.jdbc:mariadb-java-client` moves from 3.5.11 to 4.0.0. The new
version contains every 3.5.11 fix, but changes the transport default: `sslMode`
is now `verify-full` instead of `disable`.

| | 3.5.11 | 4.0.0 |
|---|---|---|
| `jdbc:mariadb://db:3306/app` | no TLS | TLS **required**, certificate and hostname verified |
| server without TLS | connects | **connection fails** |

A server that does not announce TLS produces this error at startup (the message
comes from the driver; Spring wraps it in a `SQLNonTransientConnectionException`):

```
Trying to connect with ssl, but ssl not enabled in the server.
TLS is enabled by default, set sslMode=disable to permit unencrypted connection
```

A server that offers TLS with a self-signed certificate, an untrusted CA, or a
certificate whose subject alternative names do not include the host from the JDBC
URL fails later, during the TLS handshake.

### Who is affected

Affected:

- `spring.datasource.url` / `USER_DB_URL` starts with `jdbc:mariadb:`, or
- `spring.datasource.driver-class-name` / `USER_DB_DRIVER` is `org.mariadb.jdbc.Driver`,
- or the same for the access-management datasource (`qbic.access-management.*`,
  `ACCESS_DB_*`).

Not affected:

- deployments on MySQL Connector/J (`jdbc:mysql:`, `com.mysql.cj.jdbc.Driver`) —
  the packaged default;
- deployments already setting `useSsl=false` — that still maps to `sslMode=disable`;
- deployments already setting an explicit `sslMode` in the URL — no change.

### Pre-flight

On the database server:

```sql
-- Is TLS available at all?
SHOW VARIABLES LIKE 'have_ssl';
-- Expected: YES. DISABLED means no TLS is configured.

-- Where is the server certificate, if TLS is on?
SHOW VARIABLES LIKE 'ssl_cert';
```

On the database host, inspect the certificate that the server presents (the path
comes from the `ssl_cert` value above):

```bash
openssl x509 -in /path/from/ssl_cert -noout -subject -issuer -ext subjectAltName
```

The host name used in the JDBC URL — not a container alias, service short name or
IP unless the certificate carries it — must appear in `subjectAltName`.

On the application host, confirm that the issuing CA is in the JVM truststore:

```bash
keytool -list -cacerts -storepass changeit 2>/dev/null | grep -i "<your CA>"
```

An end-to-end check that uses the same certificate/ hostname rules is a client
connection with verification enabled (the CLI uses OpenSSL, not the JVM
truststore, but it validates the chain and SAN):

```bash
mariadb --host=<jdbc-host> --port=3306 --user=<user> --ssl-verify-server-cert \
    -e "SHOW STATUS LIKE 'Ssl_cipher';"
```

### Apply

Pick one target per affected datasource:

| Goal | `sslMode` | Note |
|---|---|---|
| Full validation (**recommended**) | `verify-full` (the default) | certificate and hostname are verified against the JVM truststore, or the supplied `trustStore` |
| Encrypted, no certificate validation | `trust` | encrypts but accepts any certificate; protects the password, not against an active attacker |
| Certificate validated, hostname not | `verify-ca` | use when the certificate carries no usable SAN |
| No TLS (previous behaviour) | `disable` | **credentials and query data are sent in clear text**; only acceptable on a trusted network |
| Transitional, mixed fleet | `allow` | TLS when the server announces it, plaintext otherwise; logs a warning — an active attacker can downgrade the connection |

With a JVM-trusted certificate, nothing needs to change in the configuration.
Otherwise add the option to **each** affected URL:

```properties
# external application.properties
spring.datasource.url=jdbc:mariadb://db.example.com:3306/qbic?sslMode=trust
qbic.access-management.datasource.url=jdbc:mariadb://db.example.com:3306/qbic_iam?sslMode=trust
```

or, when the URLs come from the environment:

```bash
USER_DB_URL='jdbc:mariadb://db.example.com:3306/qbic?sslMode=trust'
ACCESS_DB_URL='jdbc:mariadb://db.example.com:3306/qbic_iam?sslMode=trust'
```

When the CA is private, keep `verify-full` and point the driver at it instead of
lowering the mode:

```properties
spring.datasource.url=jdbc:mariadb://db.example.com:3306/qbic?sslMode=verify-full&trustStore=/etc/pki/qbic-db.p12&trustStoreType=PKCS12
```

Spring Boot's property precedence is unchanged: an environment variable wins over
the external file, which wins over the bundled defaults. A datasource whose URL
is left empty inherits the main datasource and needs no separate option.

### Verify

1. **The service starts and serves a request.** A driver that refuses the
   connection fails when Hibernate resolves the dialect during startup (that
   opens a connection unless a dialect is configured explicitly), or at the
   latest on the first request. Look for the startup line:
   ```
   Started DataDownloadRestServer in ... seconds
   ```
2. **TLS is actually in use.** On the database server, watch the TLS counter
   across the restart:
   ```sql
   SHOW GLOBAL STATUS LIKE 'Ssl_accepts';
   ```
   The counter increases when the new connections are accepted. A deployment on
   `sslMode=disable` leaves it flat.
3. **The ACL datasource works**, since it is a second connection pool:
   request any endpoint that resolves group memberships (a download of a
   measurement the user may access) and confirm the response is not a 500.
4. **No TLS warnings in the log.** Search for `Trying to connect with ssl` and
   for `SSL hostname verification failed`.

### Rollback

Redeploy the previous artifact (`rest-server-1.4.5.jar`) with the unchanged
configuration. Nothing in this release touches schema or data, so this is a pure
artifact rollback.

A quick mitigation without rolling back the artifact is to set `sslMode=disable`
in the affected URLs and restart — the previous behaviour — accepting that the
connection is then unencrypted.

### Operator notes

- **Configure before you deploy.** Adding `sslMode=...` is valid on 3.5.x, so the
  URL change can be rolled out first. Deploying 4.0.0 against a plaintext
  configuration is the failure case this guide exists for.
- **`useSsl=true` is not a safe legacy setting.** It is deprecated but still
  parsed, and it now maps to `verify-full` — a self-signed certificate that
  worked on 3.5.x will fail the handshake. Use `sslMode` explicitly.
- **`trustServerCertificate=true` alone does nothing.** The compatibility mapping
  is only applied when `useSsl`/`useSSL` is also present; without it the option is
  ignored and the driver stays at `verify-full`.
- **`sslMode=disable` exposes credentials.** The database password crosses the
  network in clear text, as it did before this release. Prefer `verify-full` with
  a truststore, or `trust` at minimum.
- **Two datasources, two URLs.** A configuration that adds `sslMode` only to
  `spring.datasource.url` still fails on the access-management datasource if that
  one is explicitly configured with a MariaDB URL.
- **The removed `useReadAheadInput` option is harmless.** If a URL still carries
  it, the driver logs it as an unknown option and continues.
- **Service interruption:** a restart only. The change does not invalidate
  sessions that are stored outside the JVM, and there is no data migration.
- **No other 4.0.0 change affects this service.** The JDBC semantics changes in
  4.0.0 (`executeQuery()` rejecting statements without a result set,
  `setSavepoint()` in auto-commit, streamed LOBs) do not touch the
  `JdbcTemplate`, JPA or Spring Security ACL code paths used here.

---

## Not in this release

Nothing else in this release requires operator action.

---

## Migration #<next>: <title>

*Template — copy this heading and fill it in when a deployment-affecting change
lands.*

| Field | Value |
|---|---|
| **PR / issue** | <GitHub link> |
| **Scope** | <property rename / default change / driver / runtime requirement …> |
| **Affects** | <which deployments, and how to tell> |
| **Reversible** | <yes / no — and what rollback means> |

### What it does

<Explanation of the change and why it is necessary.>

### Who is affected

<Affected and explicitly not-affected deployments.>

### Pre-flight

```bash
# Checks to run before the upgrade.
```

### Apply

```properties
# The exact configuration or commands.
```

### Verify

```bash
# How to confirm the change took effect.
```

### Rollback

<Restore steps. Call out anything destructive.>

### Operator notes

- <Caveats, security implications, maintenance window, announcements.>

---

## Release cut procedure

When this release is ready to ship:

1. **Freeze this file.** No further entries once the version is cut.
2. **Confirm the target version** in the root `pom.xml` (`<revision>`).
3. **Rename:** `NEXT.md` → `released/v<version>.md` and update the header.
4. **Add a release-wide pre-flight section** to the new file if applicable.
5. **Reset `NEXT.md`:** create a fresh copy from the template above for the
   *subsequent* release.

See [`README.md`](README.md) for the full structure.
