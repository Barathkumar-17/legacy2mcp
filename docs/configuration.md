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
URL, the WSDL's service address, or a configured `service_address` override
uses plain HTTP. A local WSDL is allowed when its service addresses use HTTPS.
HTTPS-to-HTTP redirects are also refused before Requests follows them, so a
PasswordText envelope is never sent on the downgraded connection.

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
pip install "legacy2mcp[db-postgres]"   # or db-access / db-mssql / db-oracle / db-mysql / db-db2 / db-teradata / db-firebird / db-sqlanywhere / db-openedge / db-sybase / db-informix; sqlite needs no extra
```

```yaml
# config.yaml
adapters:
  - id: orders
    type: db
    config:
      dialect: postgres             # postgres | access | mssql | oracle | sqlite | mysql | db2 | teradata | firebird | sqlanywhere | openedge | sybase | informix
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
      procedures:                   # postgres, mssql and oracle so far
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
functions, but `procedures:` is Postgres, SQL Server and Oracle only so far. `information_schema.ROUTINES` only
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
while exposing configured `procedures:` for calls is Postgres, SQL Server and Oracle only. Use a Db2 role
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
system yet), while exposing configured `procedures:` for calls is Postgres, SQL Server and Oracle only. Use a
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

`dialect: sybase` connects to SAP Adaptive Server Enterprise (Sybase ASE) over
ODBC via `pyodbc` (`pip install "legacy2mcp[db-sybase]"`). The **SAP ASE ODBC
driver (or FreeTDS) must be installed separately** on the host. Set `dsn_env` to
an ODBC connection string, for example:
`Driver={Adaptive Server Enterprise};Server=db.example;Port=5000;Database=legacy;UID=app;PWD=secret`.
Identifiers are bracketed, so they work regardless of the session's
`quoted_identifier` setting. A table's `schema` is its owner and defaults to the
connecting user (`user_name()`). Tables, columns, and stored-procedure parameters
come from `sysobjects`, `syscolumns`, `sysusers`, and `systypes`; primary-key
columns come from `sysindexes` and `index_col()`, because ASE only fills the
legacy `syskeys` table through `sp_primarykey`. `discover --stored-procs`
supports ASE procedures, while exposing configured `procedures:` for calls
is Postgres, SQL Server and Oracle only. Table selects send their row cap as `SELECT TOP n`.

`dialect: informix` connects to IBM Informix over ODBC via `pyodbc`
(`pip install "legacy2mcp[db-informix]"`). The **IBM Informix ODBC driver**
(part of IBM's Informix Client SDK) must be installed separately on the host.
Set `dsn_env` to an ODBC connection string, for example
`Driver={IBM INFORMIX ODBC DRIVER};Host=db.example;Service=9088;Server=ol_informix;Protocol=onsoctcp;Database=stores;UID=app;PWD=secret`,
or to the name of a configured data source. legacy2mcp always adds
`DELIMIDENT=y` to the connection (replacing any value already there), because
Informix only treats `"name"` as a quoted identifier when DELIMIDENT is on, and
every table and column name is double-quoted. That also means **string literals
in a named query's SQL must use single quotes** (`WHERE status = 'open'`); with
DELIMIDENT on, `"open"` refers to a column. The connection runs in autocommit
mode, so databases created without transaction logging work too. A table's
`schema` is its owner (`systables.owner`) and defaults to the connecting user
(`USER`); pass `--db-schema informix` (or set `schema:`) for tables owned by
`informix`. Only user tables are read (`tabid >= 100`, `tabtype = 'T'`).
Column types are decoded from `syscolumns.coltype` into names such as `CHAR`,
`INTEGER`, `DECIMAL`, `SERIAL` or `DATETIME` (opaque types like `LVARCHAR` and
`BLOB` are named from `sysxtdtypes`); `SERIAL`, `SERIAL8` and `BIGSERIAL`
columns count as having a default. Primary-key columns come from the `P`
constraint in `sysconstraints` and its index's `part1`..`part16` in `sysindexes`.
Table selects send their row cap as `SELECT FIRST n`. `discover --stored-procs`
and `procedures:` aren't supported for Informix yet (SPL routines are planned as
a follow-up). So far this dialect has only been tested offline, against fake
connections: neither a real Informix server nor the Informix ODBC driver was
involved yet.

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

On `dialect: mssql` (default schema `dbo`) a few things work differently, because T-SQL does:

- An `OUTPUT` parameter is `INOUT`: the tool accepts a value for it but never requires one,
  and passes `NULL` when it's left out. Its value comes back in the result, read through a
  declared variable, so a procedure that also `SELECT`s rows of its own still returns just
  its `OUTPUT` values:

  ```sql
  CREATE PROCEDURE dbo.apply_discount @order_id int, @pct decimal(5, 2),
      @note nvarchar(200) OUTPUT, @new_total decimal(10, 2) OUTPUT AS ...
  ```

  ```text
  orders_proc_apply_discount({"order_id": 1, "pct": 10, "note": "vip"})
  -> {"note": "vip (-10%)", "new_total": "9.45"}
  ```

- Every other parameter is required. SQL Server keeps a T-SQL parameter's default in the
  procedure's source, not the catalog, so the tool can't tell which ones have one.
- A table-valued function's rows come back like a Postgres function's. A scalar function
  comes back as one row with one column named after the function.
- `read_only: true` rolls the call back instead of committing it, since SQL Server has no
  read-only transaction (see [security.md](security.md)).
- Table-valued, `cursor` and `sql_variant` parameters aren't supported.

On `dialect: oracle` the routine is looked up in `schema:` when it's set, and otherwise in
the session's current schema, which is also where the unqualified call resolves:

- Names are matched the way Oracle resolves an unquoted identifier, so `apply_discount`
  and `APPLY_DISCOUNT` reach the same routine. Parameters are exposed in lower case, and
  only plain unquoted parameter names (letters, digits and `_`) are accepted.
- A parameter declared with a `DEFAULT` can be left out: the call uses named notation, so
  it's simply not passed. Every other `IN` and `IN OUT` parameter is required. `OUT` and
  `IN OUT` values come back in the result:

  ```sql
  CREATE PROCEDURE apply_discount (order_id IN NUMBER, pct IN NUMBER DEFAULT 10,
      note IN OUT VARCHAR2, new_total OUT NUMBER) AS ...
  ```

  ```text
  orders_proc_apply_discount({"order_id": 1, "note": "vip"})
  -> {"note": "vip (-10%)", "new_total": 9.45}
  ```

- A function's return value comes back as one row with one column named after the
  function, plus any `OUT` parameters it has.
- `read_only: true` runs the call in a read-only transaction (`SET TRANSACTION READ ONLY`),
  so Oracle refuses any DML the routine attempts, and the call is rolled back. A routine
  that issues its own `COMMIT` or uses an autonomous transaction can still write. Such a
  transaction also can't read a table created in the last few seconds (`ORA-01466`).
- Only standalone routines can be called: packaged procedures and functions, and
  `REF CURSOR`, record, collection and object parameters or return types aren't supported.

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
[Authorization](#authorization)); a queue's tools are `peek_<queue>`, `publish_<queue>`
and, on SQS, `depth_<queue>` without the adapter prefix:

```yaml
    authorization:
      allowed_tool_patterns: ["peek_*"]   # serve only the peek tools
      denied_tool_patterns: ["peek_audit_*"]
```

## Point it at a JMS queue or topic

```bash
pip install "legacy2mcp[jms]"   # adds stomp.py
```

```yaml
# config.yaml
adapters:
  - id: orders_jms
    type: jms
    config:
      url_env: ORDERS_JMS_URL        # stomp:// or stomp+ssl:// URL, never in the YAML
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      destinations:
        - name: order-events
          kind: queue                # queue or topic; topics are send-only
          direction: both            # read -> browse, write -> send, both -> both
          max_messages: 10
          browse: true               # false: no browse tool for this queue (see below)
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
        - name: events
          kind: topic
          direction: write
          fields:
            - { name: kind, type: string, required: true }
```

`url_env` holds a `stomp://user:pass@host:port` or
`stomp+ssl://user:pass@host:port` URL, read from the environment on each call.
Default ports are 61613 for STOMP and 61614 for STOMP over TLS. The URL is
never placed in the YAML or logs.

Each destination gets fixed tools; none of them takes a destination name:

- **`orders_jms_browse_order_events`** (read-only, for queue destinations with
  `read` or `both`) subscribes with client acknowledgement, collects up to
  `max_messages` messages, then closes without acknowledging them. The broker
  requeues unacknowledged messages when the connection closes, which can mark
  them `redelivered` and count toward a broker delivery limit. The tool
  description says so. Set `browse: false` on a queue where that matters.
  `truncated` is true when the browse stopped at its limit. Bodies over
  `max_body_bytes` are cut short and flagged `body_truncated`.
- **`orders_jms_send_order_events`** (a write, for queues and topics with
  `write` or `both`) only exists with `allow_write_operations: true`. Its
  arguments are the destination's `fields`, sent as one JSON message. The
  call waits for the broker's STOMP `RECEIPT` before reporting success, and a
  broker `ERROR` or a missing receipt within `timeout_seconds` raises
  `AdapterError`. Topics are send-only because browsing a topic only sees
  messages published after subscribing unless a durable subscription exists.

Every call opens its own connection and closes it when done. A template lives
at [`examples/jms/config.template.yaml`](../examples/jms/config.template.yaml).
See [security.md](security.md#jms-adapter) for the safety model.

## Point it at an IBM MQ queue

The same `queue` adapter speaks MQI to IBM MQ through
[`pymqi`](https://pypi.org/project/pymqi/), with `broker: ibmmq`. IBM MQ uses
its own words for the two tools, so they are `browse_<queue>` and
`put_<queue>`.

```bash
pip install "legacy2mcp[ibmmq]"   # adds pymqi; the MQ client libraries must be installed too
```

```yaml
# config.yaml
adapters:
  - id: orders_mq
    type: queue
    config:
      broker: ibmmq
      queue_manager: QM1              # the queue manager to connect to
      channel: L2M.SVRCONN            # its server-connection channel
      host: mq.internal               # the listener; host + port form the MQI connection name
      port: 1414
      user_env: MQ_USER               # optional: environment variable names, never values
      password_env: MQ_PASSWORD
      ssl_cipher_spec: ANY_TLS12_OR_HIGHER   # optional: the channel's SSLCIPH
      ssl_key_repository_env: MQ_KEY_REPO    # optional: env var naming the client key repository
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                         # same shape as discover --queue-config
        - name: ORDERS.IN
          direction: both             # read -> browse, write -> put, both -> both
          max_messages: 10
          peek: true                  # false: no browse tool for this queue
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Neither tool takes a queue name, so the model can only reach the queues listed
here:

- **`orders_mq_browse_ORDERS_IN`** (read-only, for `read` and `both` queues)
  browses up to `max_messages` messages with `MQGMO_BROWSE_FIRST` /
  `MQGMO_BROWSE_NEXT`, so every message stays on the queue in its order and none
  is marked redelivered:

  ```text
  orders_mq_browse_ORDERS_IN {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"},
                    "headers": {"msg_id": "414d5120...", "correl_id": "",
                                "put_date": "20261221", "put_time": "00112233",
                                "user_identifier": "app", "backout_count": "0"}},
                   {"body": {"orderId": 1002}, "headers": {"...": "..."}}],
      "count": 2, "truncated": true}
  ```

  Each message's MQMD metadata comes back in `headers`. A body that is valid
  JSON comes back parsed, anything else as text; a body over `max_body_bytes` is
  cut short and flagged `"body_truncated": true`. The first browse of a call
  waits up to `timeout_seconds` for a message to arrive. There is no
  `redelivered` field, because a browse never redelivers anything.
- **`orders_mq_put_ORDERS_IN`** (a write, for `write` and `both` queues) only
  exists with `allow_write_operations: true`. Its arguments are the queue's
  `fields`, put as one UTF-8 JSON message (`MQFMT_STRING`, CCSID 1208) with
  `MQPMO_NO_SYNCPOINT`, so no unit of work is left open:

  ```text
  orders_mq_put_ORDERS_IN {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "414d5120514d31202020202020202020..."}
  ```

The adapter never creates a queue or a queue manager, and it sets no MQ message
properties: the put sends the JSON body alone. `legacy2mcp init --from-contract`
still writes a RabbitMQ config, so an IBM MQ config is written by hand from
[`examples/ibmmq/config.template.yaml`](../examples/ibmmq/config.template.yaml).
For `authorization`, its tools are `browse_<queue>` and `put_<queue>` without
the adapter prefix. See
[security.md](security.md#queue-adapter-ibm-mq) for what a browse and a put do
to a live queue.

## Point it at a Kafka topic

The same `queue` adapter reads and writes Kafka topics through
[`confluent-kafka`](https://pypi.org/project/confluent-kafka/), with
`broker: kafka`. Each queue `name` is a topic, and the tools are
`peek_<topic>` and `publish_<topic>`.

```bash
pip install "legacy2mcp[kafka]"   # adds confluent-kafka; its wheels bundle librdkafka
export ORDERS_KAFKA_BOOTSTRAP=kafka-1.internal:9093,kafka-2.internal:9093
```

```yaml
# config.yaml
adapters:
  - id: orders_kafka
    type: queue
    config:
      broker: kafka
      url_env: ORDERS_KAFKA_BOOTSTRAP   # env var holding the bootstrap servers, never the value
      security_protocol: SASL_SSL       # optional: PLAINTEXT (default), SSL, SASL_PLAINTEXT, SASL_SSL
      sasl_mechanism: SCRAM-SHA-512     # with SASL_*: PLAIN, SCRAM-SHA-256 or SCRAM-SHA-512
      user_env: KAFKA_USER              # with SASL_*: env var names, never values
      password_env: KAFKA_PASSWORD
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                           # same shape as discover --queue-config
        - name: orders.events           # the topic
          direction: both               # read -> peek, write -> publish, both -> both
          max_messages: 10
          peek: true                    # false: no peek tool for this topic
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Neither tool takes a topic name, so the model can only reach the topics listed
here:

- **`orders_kafka_peek_orders_events`** (read-only, for `read` and `both`
  topics) returns the newest `max_messages` messages across all partitions,
  oldest first:

  ```text
  orders_kafka_peek_orders_events {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"},
                    "headers": {"trace-id": "abc", "partition": "2", "offset": "41",
                                "timestamp": "2026-12-21T10:15:30.123Z", "key": "1001"}},
                   {"body": {"orderId": 1002}, "headers": {"...": "..."}}],
      "count": 2, "truncated": true}
  ```

  What a peek touches: it reads each partition's watermarks, is assigned each
  partition at `max(low, high - max_messages)`, and reads up to the high
  watermark it started from (or until `timeout_seconds`). What it does not
  touch: it never joins a consumer group (it uses `assign`, not `subscribe`,
  so no group rebalances), never commits an offset (its throwaway `group.id`
  has auto commit off), and removes nothing. Real consumer groups keep their
  positions, and every message stays on the topic.

  `headers` holds the message's own headers as text, plus its `partition`,
  `offset`, `timestamp` (UTC, when the message has one) and `key` (when it
  has one). Kafka's values win over a message header with the same name. A
  body that is valid JSON comes back parsed, anything else as text, and a body
  over `max_body_bytes` is cut short and flagged `"body_truncated": true`.
  There is no `redelivered` field: Kafka has no such thing.
- **`orders_kafka_publish_orders_events`** (a write, for `write` and `both`
  topics) only exists with `allow_write_operations: true`. Its arguments are the
  topic's `fields`, sent as one UTF-8 JSON message with `acks=all`. It waits up
  to `timeout_seconds` for the brokers to acknowledge it, and returns
  `<partition>:<offset>` as the message id:

  ```text
  orders_kafka_publish_orders_events {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "2:42"}
  ```

The adapter never creates a topic, even on a cluster with
`auto.create.topics.enable`: a topic that isn't there is an error
(`Topic 'orders.events' does not exist on the broker.`) for both tools. The
publish sets no key and no headers, so the partitioner picks the partition.
`legacy2mcp init --from-contract` still writes a RabbitMQ config, so a Kafka
config is written by hand from
[`examples/kafka/config.template.yaml`](../examples/kafka/config.template.yaml).
For `authorization`, its tools are `peek_<topic>` and `publish_<topic>` without
the adapter prefix. See [security.md](security.md#queue-adapter-kafka) for what
a peek and a publish do to a live cluster.

## Point it at an Amazon SQS queue

The same `queue` adapter reads and writes Amazon SQS through `boto3`, with
`broker: sqs`. Each queue `name` carries its own allowlisted `url`, and the
tools are `depth_<queue>`, `peek_<queue>` and `publish_<queue>`.

```bash
pip install "legacy2mcp[queue-sqs]"   # adds boto3
```

```yaml
# config.yaml
adapters:
  - id: orders_sqs
    type: queue
    config:
      broker: sqs
      region: us-east-1               # optional; otherwise AWS_REGION / the AWS chain
      # Optional explicit credentials; omit to use the standard AWS chain.
      access_key_id_env: ORDERS_AWS_ACCESS_KEY_ID
      secret_access_key_env: ORDERS_AWS_SECRET_ACCESS_KEY
      # session_token_env: ORDERS_AWS_SESSION_TOKEN
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                         # same queue fields as RabbitMQ, plus url
        - name: order-events
          url: https://sqs.us-east-1.amazonaws.com/123456789012/order-events
          direction: both             # read -> depth + peek, write -> publish, both -> all
          max_messages: 10            # SQS ReceiveMessage returns at most 10
          peek: true                  # false: no peek tool for this queue
          allow_redrive_peek: false   # true: allow peeking even with a redrive policy
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Each queue gets fixed tools; no tool takes a queue name or URL, and queue URLs
are allowlisted individually (the adapter never calls `ListQueues`):

- **`orders_sqs_depth_order_events`** (read-only, for `read` and `both` queues)
  returns approximate counts from `GetQueueAttributes`: `visible`, `in_flight`
  (not visible), `delayed`, and `"approximate": true`. No message is read or
  removed.
- **`orders_sqs_peek_order_events`** (read-only, for `read` and `both` queues)
  calls `ReceiveMessage` with `VisibilityTimeout=0` and `MaxNumberOfMessages`
  up to 10, and never calls `DeleteMessage`. Messages stay on the queue, but SQS
  counts the receive toward the queue's redrive `maxReceiveCount`, so peeking a
  queue with a redrive policy can move messages to its dead-letter queue. Such
  queues refuse peeks unless `allow_redrive_peek: true`; messages received
  before come back marked `redelivered`. Message attributes come back in
  `headers`, a body over `max_body_bytes` is cut short and flagged
  `"body_truncated": true`, and `max_messages` cannot exceed 10 for SQS.
- **`orders_sqs_publish_order_events`** (a write, for `write` and `both` queues)
  only exists with `allow_write_operations: true`. Its arguments are the
  queue's `fields`, sent as one UTF-8 JSON message with `SendMessage`, and it
  returns the SQS `MessageId`.

Credentials come from the standard AWS chain (environment, profile,
instance/task role) unless `access_key_id_env` / `secret_access_key_env` (and
optionally `session_token_env`) name environment variables; values are read at
call time and never logged or written to config. `region` can be set in config,
otherwise the AWS chain / `AWS_REGION` decides. The queue `url` must be
`https://` (or `http://` only for `localhost`) without embedded credentials,
query or fragment. `legacy2mcp init --from-contract` still writes a RabbitMQ
config, so an SQS config is written by hand from
[`examples/sqs/config.template.yaml`](../examples/sqs/config.template.yaml).
For `authorization`, its tools are `depth_<queue>`, `peek_<queue>` and
`publish_<queue>` without the adapter prefix. See
[security.md](security.md#queue-adapter-amazon-sqs) for what a peek and a
publish do to a live queue.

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

## Point it at a MongoDB database

```bash
pip install "legacy2mcp[mongodb]"   # adds pymongo
```

```yaml
# config.yaml
adapters:
  - id: shop
    type: mongodb
    config:
      dsn_env: SHOP_MONGO_DSN       # mongodb(+srv)://user:pass@host/..., never in the YAML
      database: shop
      allow_write_operations: false
      timeout_seconds: 15
      collections:
        - name: orders
          description: Customer orders.
          max_rows: 50
          fields:                   # the only fields ever filtered on or returned
            - { name: _id, type: objectid, filter: equality }
            - { name: status, type: string, filter: equality }
            - { name: total, type: number, filter: range }
            - { name: created_at, type: datetime, filter: range }
            - { name: customer_name, type: string }
```

Each collection gets one read-only tool, **`shop_find_orders`**. Its arguments are fixed by
config: a field with `filter: equality` becomes one argument (`status`), a field with
`filter: range` becomes two (`total_gte` / `total_lte`), plus an optional `limit` capped at
`max_rows`. The model never sends a query document or an operator:

```text
shop_find_orders {"status": "pending", "created_at_gte": "2024-02-01T00:00:00Z", "limit": 2}
-> {"documents": [{"status": "pending", "total": 99.5, "created_at": "2024-02-01T00:00:00",
                   "customer_name": "Ada"}],
    "count": 1, "truncated": false}
```

Only the listed fields come back (`_id` too only when it's listed). `ObjectId`, `Decimal128`
and other BSON values are returned as strings, datetimes as ISO 8601 strings, and binary data
as base64. `objectid` arguments take the 24-character hex form; `datetime` arguments take
ISO 8601. `truncated` is true when more documents matched than the limit returned.

This first release is read-only: there are no insert or update tools yet, and
`allow_write_operations` has no effect beyond keeping the safe default explicit. A template
lives at [`examples/mongodb/config.template.yaml`](../examples/mongodb/config.template.yaml);
see [security.md](security.md#mongodb-adapter) for how queries are bounded.

## Point it at MQTT telemetry

```bash
pip install "legacy2mcp[mqtt]"   # adds paho-mqtt
```

```yaml
# config.yaml
adapters:
  - id: plant
    type: mqtt
    config:
      url_env: PLANT_MQTT_URL      # mqtt(s)://user:pass@host:port, never in the YAML
      allow_write_operations: false
      wait_seconds: 2              # how long a read listens after subscribing
      topics:
        - name: boiler_temp
          topic: plant/boiler/1/temperature   # direction defaults to read
        - name: line_status
          topic: plant/line/+/status
          wildcard: true           # required for + or #; wildcard topics are read-only
          max_messages: 20
        - name: setpoint
          topic: plant/boiler/1/setpoint
          direction: write         # publish tool, only with allow_write_operations: true
          qos: 1
          fields:
            - { name: celsius, type: number, required: true }
```

Each topic gets fixed tools; none of them takes a topic, so the model can only reach the
topics listed here:

- **`plant_latest_boiler_temp`** (read-only, for `read` and `both` topics) connects with a
  clean session, subscribes to the topic, collects up to `max_messages` messages or waits
  `wait_seconds`, and disconnects:

  ```text
  plant_latest_boiler_temp {}
  -> {"messages": [{"topic": "plant/boiler/1/temperature", "payload": {"celsius": 71.5},
                    "qos": 0, "retained": true}],
      "count": 1, "timed_out": false}
  ```

  A retained value arrives right after subscribing, so the call usually returns at once.
  Without one, only what is published during the wait is seen; an empty list with
  `timed_out: true` means nothing arrived, and is not an error. A payload that is valid
  JSON comes back parsed, anything else as text; one over `max_payload_bytes` is cut short
  and flagged `"payload_truncated": true`.
- **`plant_publish_setpoint`** (a write, for `write` and `both` topics) only exists with
  `allow_write_operations: true`. Its arguments are the topic's `fields`, sent as one JSON
  payload. With `qos: 1` it succeeds only after the broker's `PUBACK`; `retain: true` asks
  the broker to keep the message as the topic's retained value.

For `mqtts://`, `tls_ca_file_env` names an environment variable holding the path of a CA
bundle to trust instead of the system's, and `tls_client_cert_env` / `tls_client_key_env`
hold a client certificate and key for mutual TLS. A template lives at
[`examples/mqtt/config.template.yaml`](../examples/mqtt/config.template.yaml); see
[security.md](security.md#mqtt-adapter) for what a call does on the broker.

## Point it at a gRPC service

```bash
pip install "legacy2mcp[grpc]"   # adds grpcio, grpcio-reflection and protobuf
```

```yaml
# config.yaml
adapters:
  - id: banking
    type: grpc
    config:
      target: "banking.example.com:443"   # host:port, no URL scheme
      # descriptor_set: ./banking.protoset   # omit to use server reflection
      token_env: BANKING_GRPC_TOKEN         # bearer token, never in the YAML
      timeout_seconds: 15
      max_response_bytes: 4194304           # 4 MiB
      allow_write_operations: false
      operations:                           # only these methods can become tools
        - service: banking.AccountService
          method: GetAccount
        - service: banking.AccountService
          method: AccountSummary
          read_only: true                   # a read without a read verb
        - service: banking.AccountService
          method: GetAndResetBalance
          write: true                       # a write despite its Get prefix
```

Each listed unary method that passes the write gate becomes one tool, such as
**`banking_GetAccount`**. Arguments use the request fields' protobuf JSON names
(lowerCamelCase or a custom `json_name`). Every object is closed with
`additionalProperties: false`.

```text
banking_GetAccount {"accountId": "A-1"}
-> {"accountId": "A-1", "balanceCents": "1250", "status": "ACTIVE"}
```

Values follow protobuf's JSON mapping: 64-bit integers are decimal strings, enums
are value names, `bytes` is base64, and map keys are strings (integer keys in
canonical decimal form). At most one member of a `oneof` may be set. Responses
use the same mapping and include default values for fields without presence.
Unset optional fields can be absent. Responses can include well-known types
such as `Timestamp`.

For **exposed methods**, startup fails if the request contains recursive
messages, groups or well-known types other than `google.protobuf.Empty`.
The error names the method. Hidden writes skip request schema generation.

**Where the message types come from.** With `descriptor_set`, they come from a
`FileDescriptorSet` built with
`protoc --include_imports --descriptor_set_out=banking.protoset banking.proto`;
a relative path is resolved against the config file's folder. Without it, they
come from the server's reflection service (`grpc.reflection.v1alpha`), fetched
once at startup within `timeout_seconds` in total. A server without reflection
gives a startup error that says to set `descriptor_set`. Either way, each listed
service and method must exist and be unary, or startup fails; streaming methods
aren't supported.

**Reads and writes.** A method is a read when its name starts with a read verb as
a whole word: `Get`, `List`, `Read`, `Fetch`, `Find`, `Search` or `Describe`,
followed by an uppercase letter, a digit, `_` or nothing (`GetAccount`,
`get_account` and `Get` are reads; `Getaway`, `Listen` and `Fetcher` are not).
Anything else is a write, and a write's tool exists only with
`allow_write_operations: true`. Two per-operation overrides change this:
`write: true` makes a read-named method a write, and `read_only: true` makes any
method a read and so **exposes it without the write gate**. Review a `read_only`
entry as you would a write; see [security.md](security.md#grpc-adapter). Setting
both on one operation is a config error.

**Transport.** TLS is the default, verified against the system roots or the PEM
bundle whose path is in the variable named by `ca_bundle_env`. Plaintext needs
`insecure: true`, logs a warning at startup, and can't be combined with
`token_env`. The token is sent as `authorization: Bearer <token>` on reflection
and on every call. Calls are never retried, by the adapter or by gRPC itself.

A template lives at [`examples/grpc/config.template.yaml`](../examples/grpc/config.template.yaml).
Tool names don't include the service, so two listed operations with the same
method name are a config error.

## Point it at a GraphQL API

```bash
pip install "legacy2mcp[graphql]"   # adds graphql-core
```

## Search an Elasticsearch or OpenSearch index

Install the client for the selected backend:

```bash
pip install "legacy2mcp[elasticsearch]"  # Elasticsearch Python client
pip install "legacy2mcp[opensearch]"     # OpenSearch client
```

Each listed index is an explicit read-only allowlist. Mapping inspection
validates every configured search and filter field at startup. Search fields
must have supported string-like mappings (`text`, `match_only_text`, `keyword`,
or `constant_keyword`); filter fields must have mapped supported scalar types.
Object property paths such as `address.city` and multi-fields such as
`name.keyword` are resolved from mappings. Nested-object descendants are not
exposed as simple filters. The model supplies a text query, configured
equality filters, and an optional result size capped by `max_size`. It cannot
send query DSL, choose an index, run scripts, or change documents. Credentials
are read only from environment variables:

```yaml
adapters:
  - id: product-search
    type: elasticsearch
    config:
      backend: elasticsearch # or opensearch
      hosts:
        - https://search.internal:9200
      username_env: ES_USERNAME
      password_env: ES_PASSWORD
      # Alternatively, replace username_env/password_env with:
      # api_key_env: ES_API_KEY
      timeout_seconds: 15
      indices:
        - name: products
          description: Search the product catalog
          search_fields: [name, description]
          filter_fields: [category, price]
          return_fields: [name, description, category, price]
          max_size: 50
```

Supported equality filter mappings are keyword, integer, long, short, byte,
float, double, half_float, scaled_float, boolean, and date. Unsupported and
object/nested fields are rejected if configured, so a typo cannot silently
narrow the available filters. Both `search_<index>` and `get_<index>` are
generated for each successfully mapped configured index. The adapter prefixes
these tool names with the configured adapter ID. `get_<index>` retrieves one
document by ID. Search and get responses expose only source fields in
`return_fields`; if omitted, it defaults to the unique combination of
`search_fields` and `filter_fields`. Search results contain `total`,
`total_relation`, and `hits`. An
integer backend total is reported with `total_relation: "eq"`; object-form
totals preserve the backend relation (`"eq"` or `"gte"`) so a lower-bound
count is not mistaken for an exact count.

Configure concrete index names. Index aliases are not supported: mapping
discovery requires a response under the configured index name and will fail if
the target resolves to concrete backing indices instead. This avoids selecting
one mapping arbitrarily when an alias spans multiple indices.

OpenSearch uses the same shape with `backend: opensearch` and its separately
installable client:

```bash
pip install "legacy2mcp[opensearch]"
```

```yaml
adapters:
  - id: product-search
    type: elasticsearch
    config:
      backend: opensearch
      hosts:
        - https://search.example.internal:9200
        - https://search-backup.example.internal:9200
      api_key_env: OPENSEARCH_API_KEY
      timeout_seconds: 15
      indices:
        - name: products-v2
          description: Search the product catalog
          search_fields: [name, description]
          filter_fields: [category, price, available]
          return_fields: [name, description, category, price, available]
          max_size: 50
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

## Query an HL7 v2 (MLLP) endpoint

```bash
pip install "legacy2mcp[hl7]"   # adds the hl7 parser; MLLP itself is plain sockets
```

```yaml
# config.yaml
adapters:
  - id: hl7
    type: hl7
    config:
      host: hl7-gateway.example.internal
      port: 2575
      tls: true                      # MLLP itself is plaintext
      tls_ca_file_env: HL7_CA_FILE   # optional: env var holding the path of a CA bundle
      timeout_seconds: 10
      mask_fields: [PID-11]          # hide the address too; SSN fields are masked by default
      redact_audit_arguments: true   # the default: keep patient identifiers out of the audit log
      queries:
        - name: find_patient
          message_type: QBP
          trigger_event: Q22
          query_name: "PATIENT_LOOKUP"   # the name your endpoint gives the query
          max_rows: 20
          params:
            - name: patient_id
              field: 3               # QPD-3
              pattern: "[A-Z0-9-]+"
```

Every query you list becomes one `query_<name>` tool, and there is one
`parse_message` tool. Nothing else is reachable:

| Tool | What it does |
|---|---|
| `query_<name>` | Sends one QBP or QRY message built from the entry, and returns the reply as parsed segments. The model supplies only the declared parameter values and an optional `limit`. |
| `parse_message` | Parses HL7 v2 text the caller already holds. No network call. Set `enable_parse_tool: false` to drop it. |

A reply looks like `{"message_type", "message_control_id", "acknowledgement_code"
(MSA-1), "query_status" (QAK-2), "segment_count", "truncated", "segments"}`. Each
segment is `{"name": "PID", "fields": {"3": "123^^^MR", "5": "DOE^JANE"}}`, keyed
by the standard HL7 field number (MSH-1 is the field separator). Empty fields are
left out; repetitions, components and escape sequences are returned as they came.

**Masking.** The value of a masked field is returned as `[masked]`. The fields the
standard defines as a social security number are masked by default: `PID-19`
(patient), `NK1-37` (next of kin), `GT1-12` (guarantor) and `IN2-2` (insured).
`mask_fields` adds more, as `SEGMENT-FIELD` paths such as `PID-11` (address); a path
covers that whole field in every segment of that name, for both tools.
`mask_ssn: false` turns the default off. **Every field that is not masked is visible
to the AI client**, so list the ones it does not need.

The model never sends message text. Parameter values go into one field each
(`QPD-3` and up for QBP, `QRD-8` to `QRD-12` except `QRD-9` for QRY), and a value
containing `| ^ ~ \ &` or a control character is refused, so it cannot add a
field, segment or message. That also means a query whose values need components, such
as the `@PID.3.1^123` parameters of an IHE PDQ query, cannot be sent. The adapter only sends the query message types QBP and
QRY: an ADT, ORM or any other type is rejected when the config loads. v1 has no
write tool, so `allow_write_operations` is accepted but turns nothing on.

An acknowledgement code of `AE`, `AR`, `CE` or `CR`, a reply with no MSA segment
or with any MSA-1 code other than `AA` or `CA`, a query status of `AE` or `AR`, a
reply to a different message, a reply that is not MLLP, a timeout and a
connection failure all raise an error that names the problem and the endpoint but
never quotes the message. `NF` (no data found) is an empty result, not an error:
`query_status` is `NF` and `segments` is empty. `timeout_seconds` covers the whole
exchange apart from the DNS lookup, so a reply whose MLLP end block never arrives
also times out. A message that mixes line feeds with carriage-return segment ends, or
has a line that starts with neither a standard segment name nor a `Z` one, is refused,
because masking could not be applied to it reliably. So is one with an `ADD` segment,
which continues the segment before it. `truncated` is true when `max_segments` cut the
reply short or the endpoint says it holds more (`DSC-1`); the rest is not fetched.

**TLS.** With `tls: true` the server's certificate and host name are always checked,
against the system CAs or the bundle whose path is in the variable named by
`tls_ca_file_env`. `tls_client_cert_env` and `tls_client_key_env` name the variables
holding a client certificate and unencrypted key path for mutual TLS. Plain TCP is
allowed, but `legacy2mcp inspect` and `run` warn that patient data is sent unencrypted.

**HL7 adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.host` | — | MLLP endpoint host name or IP address |
| `adapters[].config.port` | — | MLLP endpoint port |
| `adapters[].config.tls` | `false` | wrap the connection in TLS, verifying the server's certificate and host name; `false` logs a warning |
| `adapters[].config.tls_ca_file_env` | unset | `tls: true` only: env var holding the path of a CA bundle; unset trusts the system CAs |
| `adapters[].config.tls_client_cert_env` / `.tls_client_key_env` | unset | `tls: true` only: env vars holding a client certificate and unencrypted key path for mutual TLS; set both or neither |
| `adapters[].config.allow_write_operations` | `false` | accepted for consistency; v1 has no write tool |
| `adapters[].config.timeout_seconds` | `10` | time limit for one whole query: connect, TLS handshake, send and complete reply; at most `600` |
| `adapters[].config.max_response_bytes` | `1048576` | largest reply, in bytes (and largest message `parse_message` accepts); parsing can use several hundred times that in memory, so lower it if your replies are small |
| `adapters[].config.max_segments` | `500` | segments returned per message; the rest are counted and `truncated` is set |
| `adapters[].config.enable_parse_tool` | `true` | offer `parse_message` |
| `adapters[].config.mask_fields` | `[]` | more fields to return as `[masked]`, e.g. `[PID-11, PID-13]` |
| `adapters[].config.mask_ssn` | `true` | mask the SSN fields `PID-19`, `NK1-37`, `GT1-12` and `IN2-2` |
| `adapters[].config.redact_audit_arguments` | `true` | log argument names but not values for these tools (`limit` is the one value kept) |
| `adapters[].config.sending_application` / `sending_facility` | `LEGACY2MCP` | MSH-3 / MSH-4; may have `^` components |
| `adapters[].config.receiving_application` / `receiving_facility` | empty | MSH-5 / MSH-6; may have `^` components |
| `adapters[].config.processing_id` | `P` | MSH-11: `P`, `T` or `D` |
| `adapters[].config.hl7_version` | `2.5` | MSH-12 |
| `adapters[].config.queries[].name` | — | tool name suffix (letters, digits, `_`) |
| `adapters[].config.queries[].message_type` | — | `QBP` or `QRY` |
| `adapters[].config.queries[].trigger_event` | — | MSH-9.2, e.g. `Q22` |
| `adapters[].config.queries[].message_structure` | unset | MSH-9.3, e.g. `QBP_Q21` |
| `adapters[].config.queries[].query_name` | — | QPD-1 for QBP, QRD-9 for QRY |
| `adapters[].config.queries[].max_rows` | `50` | ceiling for the tool's `limit` (RCP-2 / QRD-7) |
| `adapters[].config.queries[].params[].name` | — | argument name (not `limit`) |
| `adapters[].config.queries[].params[].field` | — | field number in QPD (3 or higher) or QRD (8 to 12, not 9) |
| `adapters[].config.queries[].params[].required` | `true` | whether the argument is required |
| `adapters[].config.queries[].params[].max_length` | `64` | longest accepted value |
| `adapters[].config.queries[].params[].pattern` | unset | regular expression the whole value must match |

MLLP has no login, so there is no credential to configure; who may connect is up
to the network and, with mutual TLS, the client certificate. The adapter's tests use
a fake MLLP endpoint; it has not been tested against a real HL7 engine (Mirth,
Rhapsody, Cloverleaf or any other). See
[HL7 adapter](security.md#hl7-v2-mllp-adapter) for PHI and audit-log handling.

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
| `adapters[].type` | — | `soap`, `db`, `rest`, `queue` (RabbitMQ, IBM MQ, Kafka or SQS), `jms`, `graphql`, `sap_rfc`, `elasticsearch`, `redis`, `cassandra`, `edi`, `mongodb`, `mqtt`, `hl7`, or `grpc` |
| `adapters[].authorization` | unset | allow/deny tool patterns and per-role patterns (see [Authorization](#authorization)) |
| `authorization` | unset | caller roles (see [Authorization](#authorization)) |

**SOAP adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.wsdl_url` | — | WSDL location (`http(s)://…?wsdl` or a file path) |
| `adapters[].config.service_address` | unset | optional endpoint override for SOAP calls; replaces the address in the WSDL without editing it. An `http://` override is refused when PasswordText is configured |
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
| `adapters[].config.dialect` | — | `postgres`, `access`, `mssql`, `oracle`, `sqlite`, `mysql` (MySQL and MariaDB), `db2` (Db2 LUW), `teradata`, `firebird`, `sqlanywhere`, `openedge` (Progress OpenEdge), `sybase` (SAP ASE), or `informix` (IBM Informix) |
| `adapters[].config.dsn_env` | — | env var holding the connection string/DSN (for `sqlite`, the database file path; for `access`, an Access ODBC DSN or connection string; for `mysql`, a `mysql://` URL; for `db2`, an `ibm_db` connection string; for `teradata`, a `teradatasql` JSON connection string; for `firebird`, an `inet://` DSN; for `sqlanywhere`, a data-source name or SQL Anywhere connection string; for `openedge`, an ODBC connection string; for `sybase`, an ODBC connection string for the SAP ASE ODBC driver or FreeTDS; for `informix`, an ODBC connection string for the IBM Informix ODBC driver or a data-source name) |
| `adapters[].config.allow_write_operations` | `false` | expose `insert_<table>` and `write: true` queries |
| `adapters[].config.timeout_seconds` | `15` | connection timeout |
| `adapters[].config.tables[].name` / `.schema` | — | table (and optional schema/owner) to allowlist |
| `adapters[].config.tables[].operations` | `[select]` | `select` and/or `insert` |
| `adapters[].config.tables[].columns` | all introspected | column allowlist |
| `adapters[].config.tables[].filterable_columns` | `[]` | columns usable as equality filters on `select_<table>`; a column named `limit` is refused, since `limit` is the row-limit argument (filter on it with a named query) |
| `adapters[].config.tables[].max_rows` | `200` | row cap, written into the query where the dialect supports it and enforced again after it runs |
| `adapters[].config.queries[].name` / `.sql` / `.params` | — | a named query; `sql` uses `:param_name` placeholders |
| `adapters[].config.queries[].write` | `false` | gates this query behind `allow_write_operations` |

**Elasticsearch/OpenSearch adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.backend` | — | required backend: `elasticsearch` or `opensearch` |
| `adapters[].config.hosts` | — | one or more required HTTP(S) backend URLs |
| `adapters[].config.username_env` | unset | env var holding the username for basic authentication; configure with `password_env` |
| `adapters[].config.password_env` | unset | env var holding the password for basic authentication; configure with `username_env` |
| `adapters[].config.api_key_env` | unset | env var holding the API key; use instead of username/password authentication |
| `adapters[].config.timeout_seconds` | `15` | backend request timeout in seconds |
| `adapters[].config.indices` | — | one or more required index allowlist entries |
| `adapters[].config.indices[].name` | — | required concrete index name |
| `adapters[].config.indices[].search_fields` | — | one or more required mapped fields searched by the fixed text query |
| `adapters[].config.indices[].filter_fields` | `[]` | mapped fields available as equality filters |
| `adapters[].config.indices[].return_fields` | unique combination of `search_fields` and `filter_fields` | source fields exposed by search and get responses |
| `adapters[].config.indices[].max_size` | `50` | maximum search results per call (1–1000) |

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
| `adapters[].config.broker` | `rabbitmq` | `rabbitmq` (AMQP, through pika), `ibmmq` (MQI, through pymqi), `kafka` (through confluent-kafka; each queue `name` is a topic) or `sqs` (through boto3; each queue `name` carries its own allowlisted `url`). Each reads only its own connection keys below |
| `adapters[].config.url_env` | — | RabbitMQ and Kafka, required: env var holding the broker URL (`amqp(s)://user:pass@host/vhost`) or the Kafka bootstrap servers (`host:9092[,host2:9092]`) |
| `adapters[].config.region` | unset | SQS only: region; when unset, `AWS_REGION` / the AWS chain decides |
| `adapters[].config.access_key_id_env` / `.secret_access_key_env` | unset | SQS only: env vars for explicit credentials; must be set together. Omit to use the standard AWS chain |
| `adapters[].config.session_token_env` | unset | SQS only: env var for a session token, with the key pair |
| `adapters[].config.queue_manager` | — | IBM MQ only, required: the queue manager to connect to |
| `adapters[].config.channel` | — | IBM MQ only, required: the server-connection channel |
| `adapters[].config.host` | — | IBM MQ only, required: the listener host; `host` + `port` is the MQI connection name `host(port)` |
| `adapters[].config.port` | `1414` | IBM MQ only: the listener port |
| `adapters[].config.user_env` / `.password_env` | unset | IBM MQ and Kafka: env vars holding the user and password, read at call time. Optional on IBM MQ; on Kafka required with a `SASL_*` `security_protocol` and refused without one |
| `adapters[].config.ssl_cipher_spec` | unset | IBM MQ only: the channel's `SSLCIPH`, set on the MQCD; without it the connection is plain TCP |
| `adapters[].config.ssl_key_repository_env` | unset | IBM MQ only: env var naming the client key repository directory |
| `adapters[].config.security_protocol` | `PLAINTEXT` | Kafka only: `PLAINTEXT`, `SSL`, `SASL_PLAINTEXT` or `SASL_SSL` |
| `adapters[].config.sasl_mechanism` | unset | Kafka only, required with `SASL_*`: `PLAIN`, `SCRAM-SHA-256` or `SCRAM-SHA-512` |
| `adapters[].config.allow_write_operations` | `false` | expose the publish (RabbitMQ, Kafka, SQS) or put (IBM MQ) tools |
| `adapters[].config.timeout_seconds` | `5` | connect/socket timeout, the longest a peek or browse runs, how long a Kafka publish waits for its acknowledgement, and the SQS client connect/read timeout |
| `adapters[].config.max_body_bytes` | `65536` | largest body a write sends; longer read bodies are cut short |
| `adapters[].config.queues[].name` / `.description` | — | one allowlisted queue (on Kafka, a topic) |
| `adapters[].config.queues[].url` | — | SQS only, required: the queue URL (`https://`; `http://` only for localhost; no credentials). No `ListQueues` |
| `adapters[].config.queues[].direction` | `both` | `read` (depth/peek/browse tools), `write` (publish/put tool), or `both` |
| `adapters[].config.queues[].max_messages` | `10` | most messages one peek or browse returns; at most 10 for SQS |
| `adapters[].config.queues[].peek` | `true` | `false` drops this queue's read tool (on RabbitMQ a peek requeues, which sets `redelivered` and counts toward a quorum queue's `delivery-limit`; an IBM MQ browse and a Kafka peek change nothing; SQS counts the receive toward `maxReceiveCount`) |
| `adapters[].config.queues[].allow_redrive_peek` | `false` | SQS only: allow peeking a queue with a redrive policy, which can move messages to its dead-letter queue |
| `adapters[].config.queues[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the publish tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

**JMS adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url_env` | — | env var holding the `stomp://` or `stomp+ssl://` URL |
| `adapters[].config.allow_write_operations` | `false` | expose the send tools |
| `adapters[].config.timeout_seconds` | `5` | STOMP connect handshake, browse wait, and send receipt wait |
| `adapters[].config.max_body_bytes` | `65536` | largest body a send publishes; longer browsed bodies are cut short |
| `adapters[].config.destinations[].name` / `.description` | — | one allowlisted destination |
| `adapters[].config.destinations[].kind` | `queue` | `queue` or `topic`; topics are send-only |
| `adapters[].config.destinations[].direction` | `both` | `read` (browse tool), `write` (send tool), or `both`; topics require `write` |
| `adapters[].config.destinations[].max_messages` | `10` | most messages one browse returns |
| `adapters[].config.destinations[].browse` | `true` | `false` drops this destination's browse tool (browsing requeues unacknowledged messages) |
| `adapters[].config.destinations[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the send tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

**MQTT adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url_env` | — | env var holding the `mqtt://` or `mqtts://` URL (default ports 1883 / 8883) |
| `adapters[].config.tls_ca_file_env` | unset | `mqtts` only: env var holding the path of a CA bundle; unset trusts the system CAs |
| `adapters[].config.tls_client_cert_env` / `.tls_client_key_env` | unset | `mqtts` only: env vars holding a client certificate and key path for mutual TLS; set both or neither |
| `adapters[].config.allow_write_operations` | `false` | expose the publish tools |
| `adapters[].config.timeout_seconds` | `5` | connecting, and waiting for `SUBACK` and a QoS 1 `PUBACK` |
| `adapters[].config.wait_seconds` | `2` | how long a latest call listens after subscribing (at most 60) |
| `adapters[].config.max_payload_bytes` | `65536` | largest payload a publish sends; longer received payloads are cut short |
| `adapters[].config.topics[].name` / `.description` | — | one allowlisted topic; `name` (letters, digits, `_`, `-`) is the tool-name suffix |
| `adapters[].config.topics[].topic` | — | the MQTT topic; `+` or `#` needs `wildcard: true` |
| `adapters[].config.topics[].direction` | `read` | `read` (latest tool), `write` (publish tool), or `both` |
| `adapters[].config.topics[].wildcard` | `false` | must be `true` for a topic with `+` or `#`; such a topic can only be read |
| `adapters[].config.topics[].qos` | `0` | `0` or `1`, for the subscription and for publishing |
| `adapters[].config.topics[].max_messages` | `1` | most messages one latest call returns (at most 100) |
| `adapters[].config.topics[].retain` | `false` | publish as the topic's retained value |
| `adapters[].config.topics[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the publish tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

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

**MongoDB adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.dsn_env` | — | env var holding the connection string (`mongodb(+srv)://user:pass@host/...`) |
| `adapters[].config.database` | — | database the allowlisted collections live in |
| `adapters[].config.allow_write_operations` | `false` | reserved; no write tools exist yet |
| `adapters[].config.timeout_seconds` | `15` | connect/server-selection timeout and each query's `max_time_ms` |
| `adapters[].config.collections[].name` / `.description` | — | one allowlisted collection (no `$`, no `system.*`) |
| `adapters[].config.collections[].max_rows` | `50` | most documents one find returns (1–1000) |
| `adapters[].config.collections[].fields[].name` | — | a top-level field to project; letters, digits and `_` only |
| `adapters[].config.collections[].fields[].type` | `string` | `string`, `integer`, `number`, `boolean`, `objectid`, or `datetime` |
| `adapters[].config.collections[].fields[].filter` | `none` | `none`, `equality` (one argument), or `range` (`<name>_gte` / `<name>_lte`; `integer`, `number` and `datetime` only) |
| `adapters[].config.collections[].fields[].description` | empty | shown on the filter arguments |

**gRPC adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.target` | — | `host:port` with no URL scheme (DNS name, IPv4, or bracketed IPv6) |
| `adapters[].config.descriptor_set` | none (server reflection) | path to a `FileDescriptorSet` built with `protoc --include_imports`; a relative path resolves against the config file's folder |
| `adapters[].config.insecure` | `false` | use a plaintext channel (logs a warning); can't be combined with `token_env` |
| `adapters[].config.token_env` | none | env var holding a bearer token, sent on reflection and every call |
| `adapters[].config.ca_bundle_env` | none (system roots) | env var holding the path of a PEM CA bundle used to verify the server |
| `adapters[].config.timeout_seconds` | `15` | deadline for each call, and for all of reflection together; more than 0, at most 300 |
| `adapters[].config.max_response_bytes` | `4194304` (4 MiB) | largest response (or reflection answer) accepted; 1 to 67108864 (64 MiB) |
| `adapters[].config.allow_write_operations` | `false` | expose methods classified as writes |
| `adapters[].config.operations[].service` | — | fully qualified service name, e.g. `banking.AccountService` |
| `adapters[].config.operations[].method` | — | a unary method of that service; the tool is `<adapter_id>_<method>`, so method names must be unique |
| `adapters[].config.operations[].read_only` | `false` | treat as a read even without a read verb; bypasses the write gate |
| `adapters[].config.operations[].write` | `false` | treat as a write even with a read verb; can't be combined with `read_only` |

**EDI adapter config:**

The EDI adapter uses a built-in X12 / UN/EDIFACT parser with no extra package dependencies. `list_documents` scans newest files first (by modification time), capped by `max_scan_files`.

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.max_file_bytes` | `1048576` | per-file size limit enforced before reading |
| `adapters[].config.max_list_results` | `100` | maximum matching documents returned by `list_documents` |
| `adapters[].config.max_scan_files` | `500` | maximum candidate files read and parsed per `list_documents` call |
| `adapters[].config.folders[].name` | — | logical folder name shown in the tool schema `enum` |
| `adapters[].config.folders[].path` | — | allowlisted inbound directory on disk; symlink and traversal escapes are rejected |
| `adapters[].config.folders[].format` | `auto` | `auto`, `x12`, or `edifact` |
| `adapters[].config.folders[].encoding` | `auto` (`utf-8` -> `latin-1`) | optional explicit text encoding for files in the folder; by default tries UTF-8 and falls back to `latin-1` |
| `adapters[].config.folders[].transaction_sets` | `[]` (all) | optional allowlist of X12 transaction sets (`850`, `810`, `856`) or EDIFACT messages (`ORDERS`, `INVOIC`) |
| `adapters[].config.folders[].file_extensions` | `[".edi", ".x12", ".edifact", ".txt"]` | allowed file extensions inside the folder |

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
queue's `publish_*` tool while writes are off (or `put_*` on IBM MQ). A hidden
tool is left out of `tools/list` and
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
