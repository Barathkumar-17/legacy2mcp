# Configuration

Hand-written `config.yaml` examples for each adapter, and every config key. `legacy2mcp init` and `legacy2mcp generate` write these files for you; see [cli.md](cli.md).

## Point it at your own WSDL

```yaml
# config.yaml
server:
  name: my-legacy-mcp

adapters:
  - id: legacy
    type: soap
    config:
      wsdl_url: "https://service.example.com/LegacyService?wsdl"
      auth:
        type: basic
        username: "svc-account"
        password_env: "SERVICE_PASSWORD"   # value read from the environment, never the file
      tls:
        client_cert_env: "SERVICE_CLIENT_CERT"  # env vars contain file paths
        client_key_env: "SERVICE_CLIENT_KEY"
        ca_bundle_env: "SERVICE_CA_BUNDLE"      # optional; system CA store by default
      wsse:
        username_token:
          username: "svc-reader"
          password_env: "SERVICE_WSSE_PASSWORD"
          digest: false
        signature:
          key_env: "SERVICE_WSSE_SIGNING_KEY"       # env vars contain file paths
          cert_env: "SERVICE_WSSE_SIGNING_CERT"
          key_password_env: "SERVICE_WSSE_KEY_PASSWORD" # optional
          verify_response_signature: true
          response_cert_env: "SERVICE_WSSE_SERVICE_CERT"
          timestamp_ttl_seconds: 300
          require_response_timestamp: false
          response_timestamp_clock_skew_seconds: 60
      allow_write_operations: false        # Create*/Update*/Delete*/… stay hidden
      include_operations: ["GetRecord", "GetRecordDetails", "SearchRecords"]

security:
  audit:
    enabled: true
    path: "./legacy2mcp-audit.log"
```

```bash
export SERVICE_PASSWORD=...
export SERVICE_CLIENT_CERT=/run/secrets/client.crt
export SERVICE_CLIENT_KEY=/run/secrets/client.key
export SERVICE_CA_BUNDLE=/run/secrets/service-ca.pem
export SERVICE_WSSE_PASSWORD=...
export SERVICE_WSSE_SIGNING_KEY=/run/secrets/wsse-client.key
export SERVICE_WSSE_SIGNING_CERT=/run/secrets/wsse-client.crt
export SERVICE_WSSE_KEY_PASSWORD=...  # only for an encrypted signing key
export SERVICE_WSSE_SERVICE_CERT=/run/secrets/wsse-service.crt
legacy2mcp inspect --config config.yaml   # review the generated tools
legacy2mcp run     --config config.yaml   # start the MCP server (stdio)
```

A production-shaped template with comments lives at [`examples/soap/config.template.yaml`](../examples/soap/config.template.yaml).

The SOAP adapter uses one `requests.Session` for the WSDL download and every
SOAP call. Mutual TLS therefore covers services whose WSDL is protected by the
same client certificate as the endpoint. `client_cert_env`, `client_key_env`,
and the optional `ca_bundle_env` contain file paths, not PEM contents. When no
CA bundle is configured, Requests uses the system trust store. Requests cannot
load a password-protected client key, so the key file must be unencrypted and
protected with restrictive filesystem permissions, or decrypted into a
protected runtime secret before the server starts.

`wsse.username_token` adds Zeep's WS-Security `UsernameToken` to outgoing SOAP
envelopes. With `digest: false`, the envelope uses `PasswordText`; with
`digest: true`, it sends a password digest, nonce, and timestamp. In both modes
the source password comes only from `password_env`. A digest does not encrypt
the message, so use TLS in either mode. PasswordText is refused when the WSDL
URL or a SOAP service address uses plain HTTP. A local WSDL is allowed when its
service addresses use HTTPS. HTTPS-to-HTTP redirects are also refused before
Requests follows them, so a PasswordText envelope is never sent on the
downgraded connection.

Install the optional dependency before enabling XML Signature:

```bash
pip install "legacy2mcp[wsse]"
```

The extra installs `xmlsec>=1.3,<2` and keeps Zeep on 4.x because response
verification uses Zeep 4.x signature internals. Some platforms need the
`libxmlsec1` development library and `pkg-config`; see the
[python-xmlsec installation guide](https://github.com/xmlsec/python-xmlsec#install).
If `lxml` and `xmlsec` are built from source, build both against the same
`libxml2` version.

`wsse.signature` signs each outgoing SOAP Body and a fresh `wsu:Timestamp`
with RSA-SHA256 and SHA-256. The signing key, client certificate, optional key
password, and service response certificate all come from environment
variables. The UsernameToken itself is not covered by the signature in this
slice. When both plugins are configured, their fixed application order is
`UsernameToken`, then `Signature`. The signing key, its password, and its
certificate are loaded and cryptographically matched while the SOAP client is
built, so `legacy2mcp inspect` fails before the first call when that material
is invalid.

Response verification is enabled by default. In that mode,
`response_cert_env` is required and must name the service certificate used to
verify the peer's signature. An unsigned response, a changed response, or a
response signed by the client key fails the call. Verification also requires
the signature to reference the unique SOAP Body that Zeep will deserialize,
and requires RSA-SHA256, SHA-256 digests, and exclusive canonicalization.
Empty HTTP 201/202 acknowledgements are rejected because they contain no
signature. Set
`verify_response_signature: false` only for a service that does not sign its
responses; this explicitly accepts responses without WS-Security
authentication. XML Signature authenticates content but does not encrypt it.
The service certificate is used as a pinned verification certificate, not as
a CA bundle: this mode does not perform certificate-chain or revocation
checking. Protect and rotate that certificate as deployment configuration.
Confidentiality and HTTPS server identity still come from TLS.

Signed response Timestamp freshness is checked whenever the service includes
a `wsu:Timestamp`. It must be unique, covered by the response signature, and
contain `Created` and `Expires`; responses that are expired or not valid yet
are rejected. The default clock skew allowance is 60 seconds and can be
changed with `response_timestamp_clock_skew_seconds`. Body-only signatures
remain supported by default. Set `require_response_timestamp: true` to reject
signed responses that omit a Timestamp and require replay age enforcement on
every response. A Timestamp that is present but unsigned is rejected even when
`require_response_timestamp` is false. Timestamp fractions of any precision
are accepted; values beyond microseconds are truncated for Python 3.10
compatibility.

An unsigned SOAP Fault cannot be authenticated, so it is still rejected. Its
error is reported as an **unsigned SOAP Fault (unauthenticated)** with a
bounded fault reason instead of the less useful generic signature failure.

When any WS-Security plugin is configured, non-SOAP WSDL bindings are not
exposed because Zeep's HTTP bindings bypass WS-Security. Calls are dispatched
through the exact SOAP service and port recorded during tool discovery.

## Point it at your own database

```bash
pip install "legacy2mcp[db-postgres]"   # or db-access / db-mssql / db-oracle / db-mysql / db-db2 / db-teradata / db-firebird / db-sqlanywhere / db-openedge; sqlite needs no extra
```

```yaml
# config.yaml
adapters:
  - id: orders
    type: db
    config:
      dialect: postgres             # postgres | access | mssql | oracle | sqlite | mysql | db2 | teradata | firebird | sqlanywhere | openedge
      dsn_env: "ORDERS_DB_DSN"      # connection string, read from the environment
      allow_write_operations: false # insert_<table> / write: true queries stay hidden
      tables:
        - name: orders
          operations: [select]
          columns: [id, status, total, created_at]   # column allowlist
          filterable_columns: [status]                # equality filters on select_orders
          max_rows: 200
      queries:
        - name: orders_by_status_since
          sql: "SELECT id, status, total FROM orders WHERE status = :status AND created_at >= :since"
          params:
            - { name: status, type: string, required: true }
            - { name: since, type: string, required: true }
      procedures:                   # postgres only so far
        - name: orders_by_status    # a function: rows come back
          read_only: true           # runs in a read-only transaction
        - name: apply_discount      # a write: hidden unless allow_write_operations
          schema: public
```

```bash
export ORDERS_DB_DSN=...
legacy2mcp inspect --config config.yaml   # review the generated tools
```

For `dialect: sqlite` the DSN is the path to the database file, and there is no driver to
install. The file is opened read-only unless `allow_write_operations: true`, so with writes
off SQLite itself refuses any statement that would change it, and a path that doesn't exist
is an error rather than a new empty database. SQLite has no stored procedures, so
`procedures:` doesn't apply to it. The dialect needs SQLite 3.26 or newer, which is what
`python -c "import sqlite3; print(sqlite3.sqlite_version)"` prints.

`dialect: access` supports Microsoft Access `.mdb` and `.accdb` files through pyodbc
(`pip install "legacy2mcp[db-access]"`). The Microsoft Access ODBC driver must also be
installed on the host; Microsoft's driver is primarily available on Windows, and the
application and driver bitness must match. Put either a DSN name or an ODBC connection
string in the environment variable named by `db_dsn_env` (for example `ACCESS_DB_DSN`),
never in the YAML file. Values that look like recognized ODBC attributes (`DSN=`,
`DRIVER=`, `DBQ=`, and related keys) are treated as connection strings; other values are
treated as DSN names. Prefix an ambiguous DSN name with `DSN:` (for example
`DSN:DSN=archive`) to force DSN interpretation. The dialect requests ODBC read-only access and sets the Access
driver's `READONLY=TRUE` connection option by default. Access's ODBC driver documentation
states that the generic ODBC read-only attribute does not prevent updates; use the
driver's file-read-only option and filesystem permissions as enforcement. Writes require
`allow_write_operations: true`. Access has no database schemas, so omit table `schema`.
Saved queries are not treated as stored procedures; procedure introspection is unsupported.
The optional pyodbc package does not install the Microsoft driver, and no live Access
integration is implied on platforms without it.

`dialect: mysql` covers MySQL and MariaDB, through PyMySQL (`pip install
"legacy2mcp[db-mysql]"`). The DSN is a URL, `mysql://user:password@host:3306/database`,
with user, password and database percent-encoded where needed. Its query string takes
`ssl_ca`, `ssl_cert` and `ssl_key` (file paths) and `ssl_verify_identity`; with
`ssl_ca` the server's certificate must chain to that CA and its host name must match;
`ssl_verify_identity=false` opts out of the name check (for example when connecting by IP).
`ssl_cert`, `ssl_key` and `ssl_verify_identity` without `ssl_ca` are refused, because
PyMySQL would verify nothing. Any other option is an error. A table's `schema` is a database
name, and defaults to the DSN's database. Unless `allow_write_operations: true`, the
session is set `READ ONLY` when it opens, so the server itself refuses any statement that
would change data or schema. `discover --stored-procs` reads MySQL's procedures and
functions, but `procedures:` is Postgres-only so far. `information_schema.ROUTINES` only
lists the routines the user may run, so a user granted `SELECT` alone finds none: grant it
`EXECUTE` on the database (or the global `SHOW_ROUTINE` on MySQL 8.0.20 and later) for discovery.

`dialect: oracle` uses python-oracledb (`pip install "legacy2mcp[db-oracle]"`). A table's
`name` and `schema` are matched in upper case, the way Oracle resolves an unquoted name, so
`schema: sales` means `SALES`. A table or schema that exists only under a quoted lower- or
mixed-case name is not supported. `columns` and `filterable_columns` must use the catalog's
spelling, normally upper case (`[ID, STATUS]`).

`dialect: db2` targets IBM Db2 LUW through `ibm_db_dbi` (`pip install
"legacy2mcp[db-db2]"`). The DSN is the Db2 connection string held by `dsn_env`,
for example `DATABASE=LEGACY;HOSTNAME=db.internal;PORT=50000;PROTOCOL=TCPIP;UID=app;PWD=...`.
Leave `schema` unset to use Db2's `CURRENT SCHEMA`. Tables, columns and stored procedures
are read from the `SYSCAT` catalog; `discover --stored-procs` supports LUW procedures,
while exposing configured `procedures:` for calls remains Postgres-only. Use a Db2 role
with only the catalog and table `SELECT` privileges the MCP server needs: Db2 has no
portable connection-level read-only switch, so server grants enforce read-only access.
Db2 for z/OS and IBM i use different catalog views and are not included in this first
dialect slice; connecting to those platforms commonly also requires a Db2 Connect license.

`dialect: teradata` targets Teradata through the `teradatasql` driver (`pip install
"legacy2mcp[db-teradata]"`). The DSN is the driver's JSON connection string held by
`dsn_env`, for example `{"host": "td.internal", "user": "app", "password": "..."}`.
Leave `schema` unset to use the session's current `DATABASE`. Tables, columns and stored
procedures are read from the `DBC.TablesVX`, `DBC.ColumnsVX` and `DBC.IndicesVX` views. Base
tables include tables with no primary index (NoPI). For now a column is marked as a primary
key when it is part of the table's primary index, partitioned (PPI) or not, which on
Teradata is not always unique.
`DBC.ColumnsVX` has no type for a view's columns, so a view listed under `tables:` gets
plain string schemas. `discover --stored-procs` reads Teradata's SQL and external stored
procedures and their parameters (external procedures have not been tested against a live
system yet), while exposing configured `procedures:` for calls remains Postgres-only. Use a
Teradata user with only `SELECT` on those `DBC` views and on the tables the MCP server
needs: the adapter is read-only by default, but the database grants are what enforce it.
A table select sends its row cap to Teradata as `TOP n`, so the database stops after that
many rows; still keep `max_rows` low on large tables (the example uses 50) and expose
`filterable_columns` so callers can narrow what is read.

`dialect: firebird` targets Firebird through the optional `firebird-driver` package
(`pip install "legacy2mcp[db-firebird]"`). InterBase inherited many of the same
`RDB$` catalogs, but its current protocol/driver combinations are not covered. The
`dsn_env` variable contains a Firebird connection string such as
`inet://app:password@db.internal:3050/legacy`. Firebird has no schemas, so leave
`schema` unset. Configure the driver's `ConnectionTimeout` when the default is not
appropriate. Use a database account with only the table and system-catalog privileges
the MCP server needs; the adapter remains read-only by default but Firebird has no
portable connection-level read-only switch.

`dialect: sqlanywhere` uses SAP SQL Anywhere's `sqlanydb` driver (`pip install
"legacy2mcp[db-sqlanywhere]"`). `dsn_env` may hold either a configured data-source
name or a SQL Anywhere connection string such as
`UID=app;PWD=secret;Host=db.example:2638;DBN=legacy`. Its value remains in the
environment and is never copied into generated config. The optional `schema`
is the SQL Anywhere object owner and defaults to the current user. Table,
column, primary-key, procedure, and function metadata comes from the `SYS`
catalog; result, SQLSTATE, SQLCODE, and function-return pseudo-parameters are
not exposed as routine inputs. A SQL Anywhere client installation providing
the native DBCAPI library is required in addition to the Python package.

`dialect: openedge` connects to Progress OpenEdge SQL92 databases over ODBC via
`pyodbc` (`pip install "legacy2mcp[db-openedge]"`). The **Progress DataDirect
OpenEdge ODBC driver must be installed separately** on the host. Set `dsn_env`
to an ODBC connection string, for example:
`Driver={Progress OpenEdge 12.8 Driver};Host=db.example.com;Port=2055;Database=sports2000;UID=sysprogress;PWD=secret`.
A table's `schema` defaults to `PUB` (the standard OpenEdge ABL owner), identifiers
use double quotes so hyphenated names such as `cust-num` work cleanly, and
`discover --stored-procs` (and `procedures:`) isn't supported. Note one common
OpenEdge SQL92 gotcha: ABL `CHARACTER` fields can store strings longer than
their defined SQL width, and if a row exceeds that limit the OpenEdge SQL engine
fails the whole `SELECT`. If you hit SQL-width errors against a live database,
run Progress's `dbtool` utility to scan and widen column SQL widths first. Table
selects send their row cap as `SELECT TOP n`, which needs OpenEdge 10.1B or later.

Each entry under `procedures:` becomes a `proc_<name>` tool for that stored procedure or
function. Only the name is configured: its parameters, their `IN`/`OUT`/`INOUT` modes and
whether it's a procedure or a function are read from the live catalog at startup. `IN`
and `INOUT` parameters are the tool's arguments (required unless the parameter has a
default), and `INOUT` and `OUT` values come back in the result:

```sql
CREATE PROCEDURE apply_discount(IN p_order_id integer, IN p_pct numeric,
                                INOUT p_note text, OUT p_new_total numeric) ...
```

```text
orders_proc_apply_discount({"p_order_id": 1, "p_pct": 10, "p_note": "vip"})
-> {"p_note": "vip (-10%)", "p_new_total": "9.45"}
```

A function's result set comes back as rows, capped at `max_rows` (default 200), with its
`OUT` (or `RETURNS TABLE`) columns as the keys. Every procedure counts as a write, since
the catalog can't say what it does: it stays hidden unless `allow_write_operations: true`,
or unless you mark it `read_only: true`, in which case it runs in a read-only transaction
and Postgres refuses any table write it attempts (a read-only transaction doesn't stop
everything, e.g. `nextval()` on a sequence or calls out to other systems). Overloaded
procedures, parameters with no name, and procedures that `COMMIT` or `ROLLBACK` themselves
(the call runs inside the driver's transaction) aren't supported yet.

Columns are introspected from the live schema at startup, the same way SOAP operation
schemas come from the WSDL -- there's nothing to hand-maintain. **There is no path from
the LLM to arbitrary SQL, ever**: it can only call `select_<table>` / `insert_<table>` for
tables listed under `tables:`, a `query_<name>` tool whose SQL you wrote under
`queries:`, or a `proc_<name>` tool for a procedure listed under `procedures:` -- the LLM
supplies only the placeholder values a query's `params` declare or a procedure's
parameter values, never SQL text or a procedure name. A production-shaped template lives at
[`examples/db/config.template.yaml`](../examples/db/config.template.yaml).

## Point it at Apache Cassandra or ScyllaDB

Cassandra gets its own adapter (`type: cassandra`) rather than a `db` dialect: its
catalog, its prepared-statement protocol and its query rules are different enough that
sharing the SQL path would have meant a second implementation inside it. Install the
optional client:

```bash
pip install "legacy2mcp[cassandra]"
```

```yaml
adapters:
  - id: events
    type: cassandra
    config:
      hosts: [cassandra.internal]
      port: 9042
      keyspace: telemetry
      username: legacy_reader
      password_env: LEGACY_CASSANDRA_PASSWORD
      tables:
        - name: device_events
          columns: [tenant, device_id, recorded_at, event_type]
          max_rows: 200
```

Each entry under `tables:` becomes one `select_<table>` tool. Its columns, partition key
and clustering columns are read from `system_schema.columns` at startup, so the tool's
JSON Schema comes from the live table rather than from config. Every partition-key
column is a required argument: a read that does not name the whole partition key would
need `ALLOW FILTERING` and a cluster-wide scan. The first clustering column also takes
an optional range, as `<column>_min` and `<column>_max`, and `limit` is capped by the
table's `max_rows` (default 200).

```text
events_select_device_events({"tenant": "acme", "recorded_at_min": "2026-12-01", "limit": 50})
-> [{"tenant": "acme", "device_id": "d-17", "recorded_at": "2026-12-01T00:02:11+00:00", "event_type": "boot"}]
```

The CQL is assembled from introspected identifiers and executed as a prepared statement
only: the model supplies bound values, never CQL text, a table name or a column name.
The adapter generates no write tools, so `allow_write_operations` has nothing to enable
here. A template lives at
[`examples/cassandra/config.template.yaml`](../examples/cassandra/config.template.yaml).

Bound values arrive as JSON and are converted into the Python objects the driver's
serializers need before the statement runs: `uuid` and `timeuuid` to `uuid.UUID`,
`timestamp`, `date` and `time` to `datetime`, `date` and `time`, `blob` to
base64-decoded bytes, `decimal` to `decimal.Decimal`, and `inet` to a validated address
string. A value that does not parse is refused with an `AdapterError` that names the
argument, before any CQL runs.

Keyspace and table names are matched against the catalog case-insensitively, because
`system_schema` stores unquoted names in lower case: `keyspace: Shop` and
`name: Orders` find `shop.orders`, and the generated CQL uses the catalog's spelling. A
name that was created quoted (`CREATE TABLE "Orders" ...`) is a different table from
`orders`, and only its exact spelling matches it.

## Point it at your own REST API

There's no WSDL or live database schema to introspect a plain REST/JSON API
from, so the `rest` adapter's endpoint list is explicit config -- write it
by hand, or generate a starting point with `legacy2mcp init` (see
[cli.md](cli.md#generate-a-config-automatically)).

```yaml
# config.yaml
adapters:
  - id: orders
    type: rest
    config:
      base_url: "https://api.example.com"
      auth:
        type: bearer
        token_env: "ORDERS_API_TOKEN"
      allow_write_operations: false
      endpoints:
        - name: get_order
          method: GET
          path: "/orders/{order_id}"
          params:
            - { name: order_id, location: path, type: integer, required: true }
        - name: create_order
          method: POST
          path: "/orders"
          write: true   # stays hidden unless allow_write_operations: true
          params:
            - { name: total, location: body, type: number, required: true }
```

A production-shaped template lives at
[`examples/rest/config.template.yaml`](../examples/rest/config.template.yaml).

> [!NOTE]
> Both a non-`GET` method and an LLM-assisted classification are
> heuristics, not a guarantee the endpoint is actually safe to call
> unsupervised -- review `write:` flags and `allow_write_operations` before
> running against a real backend, same caveat as the SOAP adapter's
> write-verb heuristic (see [security.md](security.md)).

## Point it at a RabbitMQ queue

```bash
pip install "legacy2mcp[queue]"   # adds pika
```

```yaml
# config.yaml
adapters:
  - id: orders_mq
    type: queue
    config:
      broker: rabbitmq
      url_env: ORDERS_AMQP_URL      # amqp(s)://user:pass@host/vhost, never in the YAML
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                       # same shape as discover --queue-config
        - name: order-events
          direction: both           # read -> peek, write -> publish, both -> both
          max_messages: 10
          peek: true                # false: no peek tool for this queue (see below)
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Each queue gets fixed tools; none of them takes a queue name, so the LLM can only reach
the queues listed here:

- **`orders_mq_peek_order_events`** (read-only, for `read` and `both` queues) returns up to
  `max_messages` waiting messages and puts every one back on the queue:

  ```text
  orders_mq_peek_order_events {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"}, "headers": {}, "redelivered": false},
                   {"body": {"orderId": 1002}, "headers": {}, "redelivered": false}],
      "count": 2, "truncated": true}
  ```

  `truncated` is true when the peek stopped at its limit, so more messages may be waiting. A
  body that is valid JSON comes back parsed, anything else as text; a body over
  `max_body_bytes` is cut short and flagged `"body_truncated": true`. Peeked messages come
  back marked `redelivered`, and on a quorum queue with a `delivery-limit` every peek counts
  as a delivery, so repeated peeks can dead-letter a message. The tool's own description
  says this, so the model sees it too. Set `peek: false` on a queue to drop its peek tool;
  see [security.md](security.md#queue-adapter-rabbitmq) for what a peek does to a live queue.
- **`orders_mq_publish_order_events`** (a write, for `write` and `both` queues) only exists
  with `allow_write_operations: true`. Its arguments are the queue's `fields`, sent as one
  JSON message through the default exchange:

  ```text
  orders_mq_publish_order_events {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "429f1fc4b9b44fa598cf8b8a878440b2"}
  ```

Every call opens its own connection and closes it when done. `legacy2mcp init
--from-contract` turns a `discover --queue-config` contract into this config, with
`url_env: LEGACY_AMQP_URL` and writes off. A template lives at
[`examples/queue/config.template.yaml`](../examples/queue/config.template.yaml).

An adapter-level `authorization` block works here as for every other adapter (see
[Authorization](#authorization)); a queue's tools are `peek_<queue>` and `publish_<queue>`
without the adapter prefix:

```yaml
    authorization:
      allowed_tool_patterns: ["peek_*"]   # serve only the peek tools
      denied_tool_patterns: ["peek_audit_*"]
```

## Point it at a Redis key space

```bash
pip install "legacy2mcp[redis]"   # adds redis
```

```yaml
# config.yaml
adapters:
  - id: kv
    type: redis
    config:
      # Name of the environment variable holding the URL -- never the URL.
      url_env: REDIS_URL          # redis://user:pass@host:6379/0
      allow_write_operations: false
      timeout_seconds: 5
      max_items: 100              # per-read cap for lists, sets and hash fields
      max_value_bytes: 65536      # longer strings, hash values and list/set elements are cut, in UTF-8 bytes
      keys:
        - name: profile
          key_pattern: "user:{id}:profile"
          type: string
          description: Public profile JSON
        - name: session
          key_pattern: "sess:{sid}"
          type: hash
        - name: recent
          key_pattern: "recent:{uid}"
          type: list
          max_items: 20           # lower than the adapter's cap; cannot raise it
        - name: tags
          key_pattern: "tags:{uid}"
          type: set
          writes: true            # only matters with allow_write_operations: true
```

Each key becomes fixed tools; the model never supplies a key name:

| Tool | Operation | When it exists |
|---|---|---|
| `get_<name>` | `GET` (string), `HGETALL` (hash), `LRANGE` capped (list), `SMEMBERS` capped (set) | always |
| `ttl_<name>` | `TTL` | always |
| `set_<name>` | `SET` (+ optional `ttl_seconds`) | `string` keys, with `allow_write_operations: true` **and** the key's `writes: true` |
| `delete_<name>` | `DEL` | any key with `writes: true`, with the same two flags |

The `{placeholders}` in `key_pattern` are the only arguments a tool accepts
and the only part of the key the model controls, so `user:{id}:profile` can
read `user:42:profile` and nothing else. Each placeholder value must be
non-empty and match `[A-Za-z0-9_.@-]+`; a colon in a value is rejected because
it would move the boundary (`id: "1:admin:token"` would reach
`user:1:admin:token:profile`). Wildcards in `key_pattern` are rejected at load
time: `KEYS`, `SCAN`, `EVAL`, `CONFIG` and `FLUSH*` are not implemented at all.
Reads are bounded. A list or set read returns at most `max_items`, and a long
string value, each hash value, and each list or set element is cut at
`max_value_bytes` with `truncated: true` in the result. A hash read returns at
most `max_items` fields (alphabetically first) and reports the total in
`count`; `HGETALL` still pulls the whole hash server-side before that slice.

## Point it at a GraphQL API

```bash
pip install "legacy2mcp[graphql]"   # adds graphql-core
```
## SAP RFC / BAPI

> [!WARNING]
> This adapter has not yet been tested against a live SAP system. Its first
> release supports reads only and is tested offline against hand-written
> metadata fixtures based on SAP's archived PyRFC documentation. Validate the
> generated tools against your system before relying on them.

SAP's NW RFC SDK is proprietary and must be downloaded and installed by the
user. The adapter also needs an importable module named `pyrfc` that exposes
the `pyrfc.Connection` API. PyRFC itself is
[archived upstream](https://github.com/SAP-archive/PyRFC), so legacy2mcp does
not install or endorse a particular build. SAP's last release, an internal
build, or a maintained fork can be used if it provides that API.

```yaml
# config.yaml
adapters:
  - id: billing
    type: graphql
    config:
      url: "https://billing.internal/graphql"
      auth:
        type: bearer
        token_env: BILLING_API_TOKEN
      allow_write_operations: false
      scalars:
        DateTime: string        # custom scalars a variable may use
      operations:
        - name: get_invoice
          query: |
            query GetInvoice($id: ID!) { invoice(id: $id) { id total status } }
        - name: cancel_invoice  # a mutation: hidden unless allow_write_operations: true
          query: |
            mutation Cancel($id: ID!) { cancelInvoice(id: $id) { id status } }
```

Each operation becomes one tool, `<adapter_id>_<name>`, whose arguments are the
document's variables. The model never sends query text:

```text
billing_get_invoice {"id": "1"}
-> {"invoice": {"id": "1", "total": 42.5, "status": "paid"}}
```

Introspection isn't used, so this works against servers that turn it off. A
template lives at
[`examples/graphql/config.template.yaml`](../examples/graphql/config.template.yaml);
see [security.md](security.md#graphql-adapter) for what is and isn't checked.
  - id: sap
    type: sap_rfc
    config:
      connection:
        user_env: SAP_USER
        password_env: SAP_PASSWORD
        client_env: SAP_CLIENT
        ashost_env: SAP_ASHOST
        sysnr_env: SAP_SYSNR
        lang: EN
      timeout_seconds: 15
      allow_write_operations: false
      functions:
        - name: BAPI_USER_GET_DETAIL
          description: Read one user's details.
          write: false
        - name: BAPI_SALESORDER_CREATEFROMDAT2
          write: true  # accepted for future use, but never exposed yet
```

```bash
export SAP_USER=readonly_user
export SAP_PASSWORD='...'
export SAP_CLIENT=100
export SAP_ASHOST=sap.example.internal
export SAP_SYSNR=00

legacy2mcp inspect --config config.yaml
```

Every read entry becomes one fixed tool. The model never supplies an RFC
function name. Function metadata supplies the schema: `IMPORTING`, `CHANGING`
and `TABLES` parameters are inputs, while `EXPORTING`, `CHANGING` and `TABLES`
values are returned. Structures and table rows are closed nested objects with
`additionalProperties: false`. Decimal and NUMC values remain strings, which
preserves precision and leading zeroes.

SAP namespace slashes are changed to underscores for the MCP tool name, so
`/ABC/GET_X` becomes `sap__ABC_GET_X`. Config loading fails if two function
names map to the same tool name. A defense-in-depth blocklist also rejects
known arbitrary-code, OS-command, generic-table-read, and transaction-helper
functions. The explicit allowlist still needs human review; the blocklist is
only a backstop. See the [security model](security.md#sap-rfc--bapi-adapter).

Discovery uses one short-lived connection for its sequential metadata lookups;
each tool call opens a separate connection and closes it afterward.
`timeout_seconds` is passed to PyRFC's per-call timeout option.
Read BAPIs that report `A`, `E`, or `X` in a `RETURN` structure or table fail
with `AdapterError`; `W`, `I`, and `S` messages stay in the returned result.

Write entries are accepted so a config can record the intended allowlist, but
this first version never exposes them, even when `allow_write_operations` is
true. BAPI commit and rollback support is deferred until it can be validated
against a live SAP system. Start from
[`examples/sap-rfc/config.template.yaml`](../examples/sap-rfc/config.template.yaml).

## Configuration reference

| Key | Default | Meaning |
|---|---|---|
| `server.name` | `legacy2mcp` | MCP server name reported to clients |
| `server.transport` | `stdio` | `stdio`, or `http` for Streamable HTTP (see [HTTP transport](#http-transport)) |
| `server.host` | `127.0.0.1` | `http` only: the address to listen on; any non-loopback address needs `server.token_env` or `authorization.roles` |
| `server.port` | `8000` | `http` only |
| `server.path` | `/mcp` | `http` only: the MCP endpoint's path |
| `server.token_env` | — | `http` only: the environment variable holding the bearer token callers must send |
| `adapters[].id` | — | prefix for this adapter's tool names |
| `adapters[].type` | — | `soap`, `db`, `rest`, `queue` (RabbitMQ), `graphql`, or `cassandra` |
| `adapters[].type` | — | `soap`, `db`, `rest`, `queue` (RabbitMQ), `sap_rfc`, or `cassandra` |
| `adapters[].authorization` | unset | allow/deny tool patterns and per-role patterns (see [Authorization](#authorization)) |
| `authorization` | unset | caller roles (see [Authorization](#authorization)) |

**SOAP adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.wsdl_url` | — | WSDL location (`http(s)://…?wsdl` or a file path) |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, or `{type: oauth2, file: "auth.json"}` |
| `adapters[].config.tls.client_cert_env` | unset | env var containing the client certificate file path; requires `client_key_env` |
| `adapters[].config.tls.client_key_env` | unset | env var containing the unencrypted client private-key file path |
| `adapters[].config.tls.ca_bundle_env` | system CA store | optional env var containing a CA-bundle file path for server TLS verification |
| `adapters[].config.wsse.username_token.username` | unset | WS-Security UsernameToken username |
| `adapters[].config.wsse.username_token.password_env` | unset | env var containing the UsernameToken password |
| `adapters[].config.wsse.username_token.digest` | `false` | use Zeep PasswordDigest with nonce and timestamp instead of PasswordText |
| `adapters[].config.wsse.signature.key_env` | unset | env var containing the XML signing private-key file path |
| `adapters[].config.wsse.signature.cert_env` | unset | env var containing the XML signing certificate file path |
| `adapters[].config.wsse.signature.key_password_env` | unset | optional env var containing the signing-key password |
| `adapters[].config.wsse.signature.verify_response_signature` | `true` | require the response to carry a valid signature from the configured service certificate |
| `adapters[].config.wsse.signature.response_cert_env` | required when verification is enabled | env var containing the service response-certificate file path |
| `adapters[].config.wsse.signature.timestamp_ttl_seconds` | `300` | lifetime of the signed `wsu:Timestamp`; must be positive |
| `adapters[].config.wsse.signature.require_response_timestamp` | `false` | reject signed responses that omit a Timestamp; any Timestamp present is always verified for freshness |
| `adapters[].config.wsse.signature.response_timestamp_clock_skew_seconds` | `60` | non-negative clock skew allowed when checking response Timestamp freshness |
| `adapters[].config.allow_write_operations` | `false` | expose write-like operations |
| `adapters[].config.include_operations` | all | allowlist of operation names |
| `adapters[].config.exclude_operations` | `[]` | denylist of operation names |
| `adapters[].config.timeout_seconds` | `15` | per-call SOAP timeout |

**DB adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.dialect` | — | `postgres`, `access`, `mssql`, `oracle`, `sqlite`, `mysql` (MySQL and MariaDB), `db2` (Db2 LUW), `teradata`, `firebird`, `sqlanywhere`, or `openedge` (Progress OpenEdge) |
| `adapters[].config.dsn_env` | — | env var holding the connection string/DSN (for `sqlite`, the database file path; for `access`, an Access ODBC DSN or connection string; for `mysql`, a `mysql://` URL; for `db2`, an `ibm_db` connection string; for `teradata`, a `teradatasql` JSON connection string; for `firebird`, an `inet://` DSN; for `sqlanywhere`, a data-source name or SQL Anywhere connection string; for `openedge`, an ODBC connection string) |
| `adapters[].config.allow_write_operations` | `false` | expose `insert_<table>` and `write: true` queries |
| `adapters[].config.timeout_seconds` | `15` | connection timeout |
| `adapters[].config.tables[].name` / `.schema` | — | table (and optional schema/owner) to allowlist |
| `adapters[].config.tables[].operations` | `[select]` | `select` and/or `insert` |
| `adapters[].config.tables[].columns` | all introspected | column allowlist |
| `adapters[].config.tables[].filterable_columns` | `[]` | columns usable as equality filters on `select_<table>` |
| `adapters[].config.tables[].max_rows` | `200` | row cap, written into the query where the dialect supports it and enforced again after it runs |
| `adapters[].config.queries[].name` / `.sql` / `.params` | — | a named query; `sql` uses `:param_name` placeholders |
| `adapters[].config.queries[].write` | `false` | gates this query behind `allow_write_operations` |

**Cassandra adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.hosts` | — | contact points, e.g. `[cassandra.internal]`; not a secret |
| `adapters[].config.port` | `9042` | CQL native-transport port |
| `adapters[].config.keyspace` | — | keyspace used by tables that do not name one |
| `adapters[].config.username` | unset | Cassandra role; set together with `password_env` |
| `adapters[].config.password_env` | unset | env var holding that role's password |
| `adapters[].config.allow_write_operations` | `false` | accepted for consistency; the adapter exposes read-only tools only |
| `adapters[].config.timeout_seconds` | `15` | per-request driver timeout |
| `adapters[].config.tables[].name` / `.keyspace` | — | table to allowlist, and optional keyspace override |
| `adapters[].config.tables[].columns` | all introspected | returned-column allowlist |
| `adapters[].config.tables[].max_rows` | `200` | row cap, applied as the statement's `LIMIT` |

**REST adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.base_url` | — | base URL the configured endpoints are relative to |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, or `{type: bearer, token_env}` |
| `adapters[].config.accept` | unset | one reviewed `Accept` media type, such as `application/fhir+json` or `application/json; charset=utf-8`; optional parameters use unquoted ASCII values; empty values, CR/LF and media-type lists are rejected |
| `adapters[].config.allow_write_operations` | `false` | expose endpoints marked `write: true` |
| `adapters[].config.timeout_seconds` | `15` | per-call HTTP timeout |
| `adapters[].config.endpoints[].name` / `.method` / `.path` / `.description` | — | one allowlisted endpoint; `path` uses `{param}` placeholders for path params |
| `adapters[].config.endpoints[].params[].name` / `.location` / `.type` / `.required` | — | `location` is `path`, `query`, or `body` |
| `adapters[].config.endpoints[].params[].enum` | unset | a closed set of allowed values, enforced by schema validation — not just descriptive |
| `adapters[].config.endpoints[].write` | `false` | gates this endpoint behind `allow_write_operations` |
| `adapters[].config.endpoints[].confidence` / `.error_codes` / `.needs_review` | unset / `[]` / `false` | only ever populated by `legacy2mcp discover` + `init --from-contract` — how much to trust the finding, known error responses, and whether a human should look at it |

`accept` applies to all endpoints in that REST adapter. It is configuration,
not a tool argument: callers cannot supply request headers. Without it, the
HTTP client's default `Accept` header is unchanged. Authentication continues
to use `auth` and environment variables, independently of this media type.

**Queue adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.broker` | `rabbitmq` | the only broker so far |
| `adapters[].config.url_env` | — | env var holding the broker URL (`amqp(s)://user:pass@host/vhost`) |
| `adapters[].config.allow_write_operations` | `false` | expose the publish tools |
| `adapters[].config.timeout_seconds` | `5` | connect/socket timeout, and the longest a peek runs |
| `adapters[].config.max_body_bytes` | `65536` | largest body a publish sends; longer peeked bodies are cut short |
| `adapters[].config.queues[].name` / `.description` | — | one allowlisted queue |
| `adapters[].config.queues[].direction` | `both` | `read` (peek tool), `write` (publish tool), or `both` |
| `adapters[].config.queues[].max_messages` | `10` | most messages one peek returns |
| `adapters[].config.queues[].peek` | `true` | `false` drops this queue's peek tool (a peek requeues, which sets `redelivered` and counts toward a quorum queue's `delivery-limit`) |
| `adapters[].config.queues[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the publish tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

**GraphQL adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url` | — | the GraphQL endpoint every operation is POSTed to |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, or `{type: bearer, token_env}` |
| `adapters[].config.allow_write_operations` | `false` | expose mutations |
| `adapters[].config.timeout_seconds` | `15` | per-call HTTP timeout |
| `adapters[].config.scalars` | `{}` | custom scalar name → `string`, `integer`, `number` or `boolean`; any other non-built-in variable type is a config error |
| `adapters[].config.operations[].name` / `.description` | — | one allowlisted operation; `name` is the tool-name suffix |
| `adapters[].config.operations[].query` | — | the full GraphQL document; its variables become the tool's arguments |
| `adapters[].config.operations[].operation_name` | unset | which operation to run, required when `query` holds more than one; only it and the document's fragments are sent |
**SAP RFC adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.connection.user_env` | — | env var holding the SAP user |
| `adapters[].config.connection.password_env` | — | env var holding the SAP password |
| `adapters[].config.connection.client_env` | — | env var holding the SAP client number |
| `adapters[].config.connection.ashost_env` | — | env var holding the application server host |
| `adapters[].config.connection.sysnr_env` | — | env var holding the SAP system number |
| `adapters[].config.connection.lang` | `EN` | SAP logon language |
| `adapters[].config.timeout_seconds` | `15` | per-call RFC timeout |
| `adapters[].config.allow_write_operations` | `false` | reserved for a later live-validated write implementation; writes are never exposed yet |
| `adapters[].config.functions[].name` | — | one explicitly allowlisted RFC-enabled function module or BAPI |
| `adapters[].config.functions[].description` | empty | tool description shown to MCP clients |
| `adapters[].config.functions[].write` | required | explicit safety classification; `true` entries are hidden in this read-only release |

**Security config:**

| Key | Default | Meaning |
|---|---|---|
| `security.audit.enabled` | `true` | write the audit log |
| `security.audit.path` | `./legacy2mcp-audit.log` | audit log location |

## HTTP transport

`legacy2mcp run` speaks MCP over stdio by default, the transport a client
uses when it launches the server itself. For a client that connects over
HTTP instead (a hosted agent, or anything that can't start a subprocess),
set `server.transport: http`:

```yaml
server:
  name: orders
  transport: http
  port: 8765
  token_env: LEGACY2MCP_HTTP_TOKEN # optional on localhost, required beyond it
```

```bash
export LEGACY2MCP_HTTP_TOKEN="$(openssl rand -hex 32)"
legacy2mcp run --config config.yaml   # Serving MCP over HTTP at http://127.0.0.1:8765/mcp
```

The server speaks the MCP SDK's Streamable HTTP transport at
`http://<host>:<port><path>`, with the same tools, validation, audit log
and writes-off defaults as over stdio. A client sends
`Authorization: Bearer <token>` on every request; without it, or with
another token, the answer is `401`. See
[docs/security.md](security.md#the-http-transport) for what is checked.

## Authorization

Two optional blocks narrow what callers can do and record who they are.
Without them, every discovered tool is served and `server.token_env` works
as described above.

```yaml
server:
  transport: http
authorization:
  stdio_role: operator              # over stdio, the role is this
  roles:                            # over HTTP, the role is whose token the request carries
    reader:   {token_env: L2M_READER_TOKEN}
    operator: {token_env: L2M_OPERATOR_TOKEN}
adapters:
  - id: orders
    type: db
    config: {...}
    authorization:                  # sibling of config, so it works for every adapter type
      allowed_tool_patterns: ["select_*", "query_*"]
      denied_tool_patterns: ["query_internal_*"]
      roles:                        # once set, a role not listed here gets none of these tools
        reader:   ["select_*"]
        operator: ["select_*", "query_*"]
```

**Tool patterns.** `allowed_tool_patterns` and `denied_tool_patterns` are
case-sensitive globs (`*`, `?`, `[...]`) over the adapter's tool names,
written without the `<adapter_id>_` prefix: `select_*` matches
`orders_select_customers`. A tool is served only if it matches an allowed
pattern (when the list is set; an empty list allows nothing) and no denied
pattern. Deny wins. The patterns apply to what the adapter discovered, so
`allow_write_operations`, `include_operations` / `exclude_operations`,
the DB/REST/SAP `write` flags and a queue's `direction` / `peek` stay the
ceiling: `["*"]` never brings back a write the adapter hid, such as a
queue's `publish_*` tool while writes are off. A hidden tool is left out of `tools/list` and
`describe_capabilities`, and calling it answers `Unknown tool`, the same as
a tool that doesn't exist. A pattern that matches no discovered tool logs a
warning at startup.

**Per-role patterns.** An adapter's `authorization.roles` maps a role to
the patterns that role may use, in the same glob form. They narrow what
the allow/deny patterns left, per caller and on every request: a caller
sees only the tools that match one of its role's patterns, in `tools/list`
and in `describe_capabilities`, and calling any other tool of that adapter
answers `Unknown tool`. Once an adapter has a `roles` map, a role it
doesn't list gets none of its tools, and so does a caller with no role:
a stdio caller when `stdio_role` is unset, and an HTTP caller that sent
`server.token_env`'s token. An empty map (`roles: {}`) serves the adapter
to nobody. Adapters without a `roles` map serve every caller, as before.
A role pattern that matches none of the adapter's tools, a role that is
neither in `authorization.roles` nor `stdio_role`, and an empty map each
log a warning at startup, so a typo shows. `describe_capabilities` itself
is never filtered.

**Roles.** Each role's bearer token is read from its own environment
variable. Over HTTP a request must carry one of the role tokens or
`server.token_env`'s token, compared in constant time against all of them.
Two entries sharing a token, or a role whose variable is unset, stop `run`
at startup. When `roles` is set, `stdio_role` must name one of them. The
role goes into every audit line as `identity`: `"stdio:operator"`,
`"http:reader"`, or `"http:server.token_env"` for a caller that sent
`server.token_env`'s token. A caller with no role is logged as
`"unknown"`, as before. Role names use letters, digits, `_` and `-`.

| Key | Default | Meaning |
|---|---|---|
| `authorization.stdio_role` | — | the role of stdio callers, recorded in the audit log and matched against adapters' `roles` |
| `authorization.roles.<name>.token_env` | — | `http` only: the environment variable holding that role's bearer token |
| `adapters[].authorization.allowed_tool_patterns` | unset (all) | globs a tool must match to be served |
| `adapters[].authorization.denied_tool_patterns` | `[]` | globs that hide a tool; deny wins |
| `adapters[].authorization.roles.<role>` | unset (every caller) | globs a caller with that role must match; once `roles` is set, an unlisted role gets none of the adapter's tools |
