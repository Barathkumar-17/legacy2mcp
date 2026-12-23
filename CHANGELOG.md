# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- **A filterable column named `limit` is refused at startup** (#311): `limit` is
  also the row-limit argument of `select_<table>`, so the filter was ignored and
  the tool returned unfiltered rows. Listing it in a table's `filterable_columns`
  now raises an `AdapterError` naming the table. The column can still be read and
  inserted, and a named query can filter on it.

## [0.11.0] - 2026-12-22

### Added
- **Read-only HL7 v2 (MLLP) adapter**: `type: hl7` gives each allowlisted QBP or QRY
  query under `queries:` a `query_<name>` tool that sends one query message to the
  configured endpoint and returns the reply as parsed segments, plus a
  `parse_message` tool for HL7 text the caller already holds. The model supplies
  only parameter values, one per field, and a value with an HL7 separator or
  control character is refused. ADT, ORM and every other message type are rejected
  at config load, so v1 sends nothing that changes data. Replies are bounded
  (time, bytes, segments), and a reply that rejects the query (`AE`/`AR`/`CE`/`CR`
  acknowledgement, `AE`/`AR` query status), has no valid MSA or answers another
  message raises an `AdapterError` that never quotes message content; "no data
  found" (`NF`) is an empty result. Social security number fields (`PID-19`,
  `NK1-37`, `GT1-12`, `IN2-2`) are returned as `[masked]` by default (`mask_ssn`),
  and `mask_fields` adds others by path, such as `PID-11`; every other field is
  visible to the AI client. `tls: true` verifies the server, with the CA bundle and
  optional client certificate and key paths read from environment variables; plain
  TCP is allowed, with a warning in `inspect` and `run`. Tools treat
  their arguments as PHI: the audit log keeps argument names but not values, apart
  from `limit` (`redact_audit_arguments`, on by default), through a new
  `audit_log_arguments` tool-metadata hook any adapter can use: it names the only
  values that may be logged, and only while they fit the tool's schema. The `hl7`
  parser is lazy and optional: `pip install "legacy2mcp[hl7]"`. Tested against a
  fake MLLP endpoint only, not a real HL7 engine (Mirth, Rhapsody, Cloverleaf).
- **MQTT adapter** (#110): a new `type: mqtt` adapter for telemetry. Each
  topic listed in config gets a read-only `latest_<topic>` tool, which
  connects with a clean session, subscribes, returns the retained value or up
  to `max_messages` messages published within `wait_seconds`, and
  disconnects, so nothing stays subscribed between calls. A
  `publish_<topic>` tool exists only for topics marked `direction: write` or
  `both` when `allow_write_operations: true`; topics are read-only by
  default. No tool takes a topic, a topic with `+` or `#` needs
  `wildcard: true` and can only be read, and unknown config keys are errors.
  The broker URL and TLS CA, certificate and key paths come from environment
  variables, payloads are capped by `max_payload_bytes`, and failures are
  `AdapterError`s that never show the password. Install with
  `pip install "legacy2mcp[mqtt]"`.
- **FHIR CapabilityStatement discovery** (#174): `legacy2mcp discover` now
  accepts a live `--fhir-url` or offline `--fhir-metadata-file`, validates a
  REST server CapabilityStatement, and emits only advertised resource reads
  and searches. Simple search parameters and `_count` become typed inputs;
  unsupported FHIR shapes are omitted and flagged for review. Writes, custom
  operations, history, vread, referenced definitions, and Bundle link
  traversal are never emitted. Live discovery fetches only `/metadata`, and
  generated REST configs use `application/fhir+json` while keeping writes off.
- **Perl analyzer** (#72): `legacy2mcp analyze` reads Perl codebases offline with
  `tree-sitter-perl`. Entry points come from CGI scripts (one route at the
  file's own path, `POST` when it reads form data), Mojolicious::Lite routes,
  Mojolicious route tables including `$r->under('/admin')` bridges whose prefix
  and auth check the routes under them inherit, Dancer/Dancer2 routes with
  `prefix`, and Catalyst `:Path`/`:Local`/`:Global`/`:Chained` actions whose
  chained path is built from their ancestors and whose captures are named after
  the parameters they fill. Side effects cover DBI `do`/`prepare`/`execute` with
  the table and verb taken from the SQL string (heredocs included), DBIx::Class
  `create`/`update`/`delete` against the result class named in
  `->model('DB::Order')`, LWP::UserAgent/HTTP::Tiny/Mojo::UserAgent/WWW::Mechanize,
  Net::SMTP/Email::Sender/MIME::Lite and `open` pipes to `sendmail`, `open`
  writes, `unlink`/`rename`, File::Path, File::Slurp, Path::Tiny, and
  `authenticate`/`login`/password changes. A bridge counts as authentication
  only when its target action is an auth check, and `:Action` alone is a
  callable rather than a route. Nothing in the scanned repo is executed and no
  Perl toolchain is needed.
- **gRPC adapter** (#117): `type: grpc` turns each allowed unary RPC
  into one tool, `<adapter_id>_<method>`, whose input schema is built from the
  request message (protobuf JSON names, closed objects, enums, repeated and
  nested fields, typed map keys, at most one member per `oneof`). Message types come
  from a `FileDescriptorSet` (`descriptor_set`, relative paths resolved against
  the config file) or from server reflection (`grpc.reflection.v1alpha`), loaded
  into an isolated descriptor pool. Methods without a read verb are writes,
  hidden unless `allow_write_operations: true`; per-operation `write: true` and
  `read_only: true` overrides. TLS by default with an optional CA bundle and
  bearer token from environment variables; plaintext needs `insecure: true` and
  can't carry a token. Each call has a `timeout_seconds` deadline, responses are
  capped by `max_response_bytes`, retries are off, and backend error details are
  never returned or logged. Streaming RPCs, mutual TLS and `init --grpc-target`
  are not included. Install with `pip install "legacy2mcp[grpc]"`.

- **ColdFusion (CFML) analyzer** (#73): `legacy2mcp analyze` reads `.cfm` and
  `.cfc` files offline with a built-in tag and script scanner, so there is no
  parser to install. Every `.cfm` page is a route at its own path, CFC methods
  with `access="remote"` and ColdBox / FW/1 controller actions are entry
  points, and `<cfquery>`/`queryExecute()`, `<cfstoredproc>`, `<cfhttp>`,
  `<cfmail>`, `<cffile>` and `file*()` calls are side effects. A login check in
  `Application.cfc` `onRequestStart`/`onRequest` covers the pages under it.
- **redis-py writes as side effects** (#305): `set`, `setnx`, `hset`, `hmset`,
  `lpush` and `rpush` on a redis client are `db` writes and `publish` is a
  `queue` write, so a route that only writes to Redis is no longer read-only.
  Only calls on a client whose type is visible in the same file are tagged.
- **Elasticsearch / OpenSearch operations as side effects** (#308): `index`,
  `create`, `update`, `delete`, `delete_by_query` and `bulk` are `db` writes
  and `search`, `get`, `mget`, `count`, `exists` and `scroll` are `db` reads,
  with the index name as the detail. Only calls on a client whose type is
  visible in the same file are tagged.

### Fixed
- **`analyze` names click and typer commands with their group** (#184):
  a command on `@cli.group("apps")` is now reported as `cli apps list`
  instead of `cli list`, nested groups add every level (`cli hosting apps
  list`), and typer sub-apps added with `app.add_typer(sub, name="apps")` or
  `typer.Typer(name="apps")` do the same. Commands on two groups usually no
  longer share a name or need a `-2` flow id. Where the group's name can't
  be known for sure from the file, its commands keep today's `cli <name>`: a
  name from a variable or `**kwargs`, a module-level name bound more than
  once, a group attached by hand (`add_command`, a loop, `commands=[...]`),
  a group that a same-named sibling may replace, a group whose parent isn't
  a decorated group or typer app in the file (an imported `cli`,
  `click.Group()`), a group named from a function that a non-click decorator
  wraps, or a name that click or typer versions spell differently (a
  function ending in `_cmd`, `_command`, `_group` or `_grp`). A file that
  uses `.commands` or `.registered_groups` (or `setattr` on them or on a
  name), a star import, the call form `cli.command("x")(fn)`, a `**` splat
  or a `cls=` alias in a group call, a `group_class` that isn't a class in
  the file, or defines a group class with its own `__init__`,
  `command`/`group` method, `self.name` or renaming `add_command`, keeps
  today's names for all its groups. Only one file is read for now: a group
  that another file re-attaches or renames keeps the name it has in its own
  file. Flow ids for grouped commands change; re-export selections after
  re-running `analyze`.

## [0.10.0] - 2026-12-21

### Added
- **Fastify routes in `legacy2mcp analyze`** (#293): `fastify.get(...)` and the
  other verbs on an instance made by `fastify()` / `Fastify()` (including
  `require("fastify")()`), `fastify.route({ method, url, handler })`, and
  `fastify.register(plugin, { prefix })` as a mount. A route's
  `(request, reply)` handler arguments are not tool inputs.
- **"How risk is decided" table in `docs/analyze.md`** (#289): one row per
  side-effect kind and op, checked against `analysis/risk/rules.py` by a test
  so the docs can't drift from the rules.
- **IBM Informix database dialect** (#89): `dialect: informix` reads user
  tables, columns (with `coltype` decoded to type names) and primary keys from
  the Informix system catalog over optional `pyodbc`
  (`pip install "legacy2mcp[db-informix]"`), translates `:name` parameters to
  ordered `?` placeholders, caps table selects with `SELECT FIRST n`, and
  double-quotes identifiers with `DELIMIDENT=y` set on the connection. The IBM
  Informix ODBC driver must be installed separately; SPL routines aren't read yet.
- **Amazon SQS queues in the queue adapter** (#277): `broker: sqs` gives each
  configured queue its own allowlisted `url` (`https://`, or `http://` only for
  localhost; `ListQueues` is never called) and a read-only `depth_<queue>` tool
  with approximate visible, in-flight and delayed counts from
  `GetQueueAttributes`. `peek_<queue>` calls `ReceiveMessage` with
  `VisibilityTimeout=0`, never `DeleteMessage`, and refuses queues with a
  redrive policy unless `allow_redrive_peek: true` (SQS counts the receive
  toward `maxReceiveCount`); `max_messages` is capped at 10. `publish_<queue>`
  keeps the existing `allow_write_operations` opt-in. Region and optional
  credential env var names come from config, otherwise the standard AWS chain
  is used; `boto3` is imported lazily from the new `queue-sqs` extra.
- **ColdFusion (CFML) analyzer** (#73): `legacy2mcp analyze` reads `.cfm` pages and
  `.cfc` components offline, with a built-in tag scanner and a separate scanner for
  the script dialect, so there is no parser to install and nothing is compiled or
  run. Entry points: every page at its own path (`index.cfm` is its directory,
  `Application.cfm` is not a URL), `<cffunction access="remote">` at
  `/path/File.cfc?method=name`, ColdBox handler actions at `/{handler}/{action}`
  under the framework's default route, and FW/1 controller actions at
  `/index.cfm?action={section}.{item}`. Side effects: `<cfquery>` and
  `queryExecute()` with the SQL verb and table read from the literal text of the
  statement, so a `#variables#` hole does not hide the read, and an
  unparameterized hole is reported as the injection risk it is;
  `<cfstoredproc>`, `<cfhttp>`, `<cfmail>`, `<cffile>`/`<cfdirectory>` and the
  `file*()` functions, including their CFScript forms and `new http(...).send()`;
  and `<cflogin>`/`<cfloginuser>`/`<cflogout>`/`getAuthUser()`. Inputs come from
  `url.`/`form.` reads, `<cfparam>`, `<cfargument>`, ColdBox's `event.getValue()`
  and FW/1's `rc`. `createObject`, `new`, `getInstance()`, `<cfobject>`,
  `<cfinvoke>`, `<cfinclude>`, `<cfmodule>` and custom tags are followed, so a
  refund behind a service object or a write in an included template or custom tag
  still makes its page high-risk. A login check in the closest
  `Application.cfc`'s `onRequestStart` counts as auth for the pages it covers,
  and a file saved as Windows-1252 is decoded as such. A fixture app
  (`cf_registrations`) and its golden file, 48 snippet tests, and the limits
  written down in `docs/analyze.md`.
- **Kafka topics in the queue adapter** (#9): `broker: kafka` gives each listed
  topic a `peek_<topic>` and, with `allow_write_operations: true`, a
  `publish_<topic>` tool. Peek returns the newest `max_messages` messages
  across partitions with their partition, offset, timestamp and key. It uses
  `assign` with a throwaway group id and never commits, so no consumer group's
  position moves. Publish waits for `acks=all` and returns `<partition>:<offset>`.
  Neither creates a topic. Bootstrap servers and optional SASL credentials
  come from environment variables. `confluent-kafka` is lazy and optional:
  `pip install "legacy2mcp[kafka]"`.

- **MongoDB adapter, read-only** (#97): a new `type: mongodb` adapter. Each
  collection listed in config becomes one `find_<collection>` tool whose
  arguments are the fields marked `filter: equality` (one scalar each) or
  `filter: range` (`<name>_gte` / `<name>_lte`), plus a `limit` capped at
  `max_rows`. The adapter builds the filter itself, so no query document,
  `$where`, pipeline or other operator ever comes from the model; dict/list
  values and `$` keys are refused. The projection is always the field
  allowlist, queries carry `max_time_ms`, `ObjectId`/`datetime` arguments are
  converted, and BSON values come back JSON-safe. The connection string comes
  from `dsn_env` and never appears in errors. `pymongo` is an optional extra
  (`legacy2mcp[mongodb]`). Writes and drafting fields from sampled documents
  at `init` are a follow-up.
- **NestJS global route prefixes** (#235): the JavaScript/TypeScript
  analyzer now detects static prefixes configured using
  `app.setGlobalPrefix()` and applies them to NestJS controller routes
  across files. Global prefixes and controller paths are combined,
  with leading and trailing slashes normalized. Prefixes are applied
  unconditionally, including when a controller path already contains
  the same prefix. Static excluded routes are respected, including ones
  written with route params (`users/:id`); dynamic, wildcard or regex
  prefix/exclusion configurations leave the prefix unapplied rather than
  guessed.
- **Oracle stored procedures** (#10): `procedures:` now works on `dialect: oracle` for
  standalone procedures and functions. A call is an anonymous PL/SQL block with named
  notation and every value bound, so a defaulted `IN` parameter can be left out; `OUT` and
  `IN OUT` values come back in the result through typed bind variables, and a function's
  return value comes back as one column named after it. A `read_only` call runs in a
  read-only transaction, so Oracle refuses any DML the routine attempts.
- **Scala analyzer** (#68): `legacy2mcp analyze` reads Play, Akka HTTP and
  Pekko HTTP applications offline, with no Scala toolchain and nothing
  compiled or run. Play's `conf/routes` table is parsed line by line (verbs,
  `:id`/`*file`/`$id<regex>` paths, `->  /api  api.Routes` includes, `@`
  injected controllers, `+` modifiers), and the Akka/Pekko directive DSL is
  read from source (`path`, `pathPrefix`, `pathEnd`, `concat`, `~`, `&`
  conjunctions, the `get`/`post`/… verbs) with one entry point per route and
  a handler holding only that route's body. Play action builders
  (`SecuredAction`, `AuthenticatedAction`, …) and the Akka auth directives
  become the route's middleware, so an unauthenticated write is flagged.
  Side effects: Slick (`+=`, `.update`, `.delete`, `.result`), Anorm, Doobie
  and Slick plain SQL strings, Quill, JDBC statement calls, Play WS, sttp,
  `Http().singleRequest`, play-mailer, Stripe and Kafka producers. Calls are
  resolved through the types the file already spells out, including through a
  wildcard import, so a write behind a repository or service layer is not
  reported as read-only. `.scala` and `.sbt` are walked as Scala;
  `conf/routes` and `conf/*.routes` as a route table. Two fixture apps
  (`play_shop`, `akka_shop`) and their golden files, 21 snippet tests, and
  the limits written down in `docs/analyze.md`.
- **Ruby analyzer** (#64): `legacy2mcp analyze` reads Rails and Sinatra codebases
  offline with `tree-sitter-ruby`. Rails routes come from `config/routes.rb`
  (`resources`/`resource` with `only:`/`except:`, `namespace`/`scope` prefixes,
  nested resources, `member`/`collection`, and routes inside `if`/`case`), Sinatra
  routes from `get "/x" do … end` blocks, plus ActiveJob/Sidekiq `perform`, Rake
  tasks and `whenever` schedules. Side effects cover ActiveRecord reads and writes,
  raw SQL, `Net::HTTP`/Faraday/HTTParty/RestClient, Stripe/Braintree, ActionMailer,
  queue hand-offs, file writes, ActiveStorage `attach` and Devise auth, and a refund
  inside a service object still makes its route high-risk. `before_action` and
  `skip_before_action` filters become the route's middleware, so the
  "no authentication detected" note follows what the controller actually applies.
  No Ruby toolchain is needed and nothing in the scanned repo is executed.

## [0.9.0] - 2026-12-20

### Added
- **`legacy2mcp start` and `legacy2mcp doctor`**: `start` asks what you have
  (a codebase, a WSDL, a REST API or a website) and runs the matching
  `analyze` or `init` command, printing it so the real command is learnt
  along the way. `doctor` checks Python, the core packages, the analyze
  extra and database drivers, prints the exact install command for anything
  missing, and with `--config` checks that a config loads. It exits 1 only
  for problems that stop legacy2mcp working; missing optional extras are
  warnings.
- **SQL Server stored procedures** (#10): `procedures:` now works on `dialect: mssql`.
  A procedure runs through `EXEC` with every value bound, its `OUTPUT` parameters come back
  in the result through declared variables (even when the procedure `SELECT`s rows of its
  own), and table-valued and scalar functions return rows. SQL Server has no read-only
  transaction, so a `read_only` call is rolled back instead of committed.
- **JMS adapter** (#108): `type: jms` reaches ActiveMQ and Artemis over STOMP,
  with one fixed `browse_<name>` and/or `send_<name>` tool per allowlisted
  queue or topic. Sending needs `allow_write_operations: true`; browsing
  subscribes with client acknowledgement and closes without ACKing, which the
  tool description explains. Topics are send-only. `stomp.py` is lazy and
  lives in the optional `jms` extra.
- **IBM MQ queue adapter** (#107): `type: queue` with `broker: ibmmq` browses
  allowlisted queues through `pymqi` (`MQGMO_BROWSE_FIRST` /
  `MQGMO_BROWSE_NEXT`, so nothing is removed, requeued or marked redelivered)
  and puts to them only with `allow_write_operations: true` and a queue whose
  `direction` allows writes. Its tools are `browse_<queue>` and `put_<queue>`,
  and every browsed message carries its MQMD metadata in `headers`. The queue
  manager, channel and listener come from config; the user, password and client
  key repository come from environment variables named there; TLS is the
  channel's `SSLCIPH` set on the MQCD. `pymqi` and IBM's MQ client libraries are
  an optional extra: `pip install "legacy2mcp[ibmmq]"`.
- **Elixir / Phoenix analysis** (#75): optional Tree-sitter support extracts
  Elixir modules and functions, Phoenix routes and scoped auth pipeline usage,
  Ecto/SQL and selected HTTP, email, payment, file, Oban and Broadway callback
  patterns. Install with `pip install "legacy2mcp[analyze]"`. Literal Quantum
  `jobs` MFA tuples are resolved; dynamic job lists and callbacks are skipped.
- **SOAP service address override** (#240): `service_address` on a SOAP adapter
  replaces the endpoint address declared in the WSDL without editing the WSDL.
  The override follows the PasswordText HTTPS rule, and `legacy2mcp inspect`
  shows the effective address in each tool's metadata.
- **SAP ASE (Sybase) database dialect** (#88): `dialect: sybase` reads tables,
  columns, primary keys, and stored-procedure parameters from the SAP ASE
  catalogs over optional `pyodbc` (`pip install "legacy2mcp[db-sybase]"`),
  translates `:name` parameters to ordered `?` placeholders, caps table
  selects with `SELECT TOP n`, and quotes identifiers with brackets. The SAP
  ASE ODBC driver (or FreeTDS) must be installed separately.
- **Elasticsearch and OpenSearch adapters** (#252): configurable read-only
  index search and document retrieval with allowlisted returned fields.
- **Read-only EDI X12 and UN/EDIFACT adapter** (#114): `type: edi` exposes
  `list_documents` and `get_document` over allowlisted inbound folders with
  built-in X12/EDIFACT parsing, newest-first bounded directory scans,
  configurable `encoding` with UTF-8/Latin-1 fallback, and symlink/traversal
  and transaction-set allowlist enforcement.
- **Oracle PL/SQL source analyzer** (#80): detects public package
  procedures and functions, ORDS REST handlers, `DBMS_SCHEDULER`
  and `DBMS_JOB` jobs. Resolves calls across package files and traces
  database, HTTP, email, queue and filesystem side effects with
  source locations. Dynamic SQL and database row locks are flagged
  for review. Includes regression tests and a PL/SQL billing fixture;
  requires no Oracle connection or additional parser dependency.
- **Microsoft Access database dialect** (#93): `dialect: access` supports
  `.mdb` and `.accdb` table metadata and parameterized queries through optional
  pyodbc. It requests read-only access by default and does not treat saved
  queries as stored procedures; the Microsoft Access ODBC driver is required.
- **Next.js server actions** (#243): the JavaScript/TypeScript analyzer now
  treats a module whose leading directive prologue contains `"use server"` as a
  server-action module and emits one entry point per exported async function,
  kind `http_route` with method `POST`. A server action has no URL, so the
  entry point's `path` stays unset and the action is named
  `POST action <qualname>`: `generate` reports it for review instead of wiring
  a route that doesn't exist, and the proposed tool is named after the exported
  function (`add_item`) with a `server action has no URL` note, so two actions
  in one module stay distinguishable. `"use client"` modules, exported
  synchronous helpers and the directive inside a function are left alone.
- **NestJS parameter decorators** (#237): the JavaScript/TypeScript
  analyzer now extracts HTTP parameters declared using `@Param()`,
  `@Query()`, and `@Body()`, including parameter names, types, and
  requiredness. Supports aliased and namespace imports.
- **Apache Cassandra / ScyllaDB adapter** (#100): `type: cassandra` exposes one
  `select_<table>` tool per allowlisted table, with its columns, partition key and
  clustering columns read from `system_schema` at startup. Every partition-key column
  is a required argument, the first clustering column takes an optional
  `<column>_min` / `<column>_max` range, and results are capped by `max_rows`. The
  statement text is assembled from introspected identifiers and executed as a
  prepared statement only, so no CQL text ever comes from the model, and the adapter
  generates no write tools at all. Bound values are converted from their JSON form into
  the Python types the driver's serializers need (`uuid`/`timeuuid`, `timestamp`, `date`,
  `time`, `blob`, `decimal`, `inet`), an unparseable value is an `AdapterError` before
  any CQL runs, prepare/execute run off the event loop, and keyspace and table names are
  looked up case-insensitively. `cassandra-driver` is a lazy optional extra:
  `pip install "legacy2mcp[cassandra]"`.
- **NestJS controller route detection** (#193): the JavaScript/TypeScript
  analyzer now detects HTTP routes declared using `@Controller` and
  `@Get`, `@Post`, `@Put`, `@Patch`, `@Delete`, `@Head`, `@Options`,
  and `@All` decorators imported from `@nestjs/common`. Controller
  prefixes and method paths are combined, with Express-style route
  parameters normalized to `{param}`. Both string-form
  `@Controller("orders")` and object-form
  `@Controller({ path: "orders" })` declarations are supported.
  Object-form paths must be statically known string literals; dynamic
  paths and decorators from unrelated packages are ignored.

- **`legacy2mcp analyze` reads Kotlin** via `tree-sitter-kotlin`. It detects Spring
  Boot (`@RestController`, `@Controller`, `@RequestMapping`, `@GetMapping`/…,
  `@PreAuthorize`/`@Secured`) routes and `@Scheduled` jobs, resolves typed receiver
  calls across classes (constructor- and property-injected collaborators, including
  same-file nested and companion types), and classifies Spring Data JPA,
  `JdbcTemplate`, raw SQL, Exposed, `RestTemplate`/`WebClient`, `JavaMailSender`,
  Stripe, Kafka/JMS/RabbitMQ side effects. `.kt` and `.kts` files are scanned; a file
  the parser cannot fully read is flagged, and entry points it could not reach
  (`@*Mapping` and `@Scheduled`, up to five lines) are reported by line.
- **`legacy2mcp analyze` reads Ktor routes in Kotlin files**: the analyzer
  now walks the `routing { }` builder — nesting through `route(…)`,
  `method(…)` and `authenticate { }` — and reports `get`/`post`/… routes
  with resolved handlers, authentication and inputs, including same-file
  `fun Route.x()` groups mounted at a literal prefix. Ktor `HttpClient`
  calls (`get` reads; `post`/`put`/… and `submitForm` writes;
  `send`/`exchange` with an unknown operation and no URL) are classified
  as effects. Routes in the plugin and type-safe authentication builders
  (`rateLimit(…)`, `resource<T>`, `port(…)`, `authenticateWith(…)` and its
  variants) are not found. Dynamic paths (`GET /<LEGACY_ORDERS>`), optional
  or tailcard segments, a wildcard segment, `HEAD`, `OPTIONS` and `QUERY`
  routes and `handle { }` routes without an `HttpMethod.X` method
  (shown as `ANY`) are listed for review and never made exposable;
  optional-authentication-only routes are reported as not authenticated, and
  on a parse-error file, visible literal-path verb lines without reported
  routes may be listed by line as a coverage warning, not an inventory.
- **IBM Db2 LUW database dialect** (#66): the database adapter can connect
  through the optional `ibm_db` driver, introspect tables, columns and stored
  procedures from `SYSCAT`, and bind named query values positionally. DSNs
  remain environment-only, and the core install does not import the driver.
- **Teradata database dialect** (#90): the database adapter can connect
  through the optional `teradatasql` driver, introspect tables (including
  NoPI tables), columns and SQL and external stored procedures from the `DBC`
  views (primary keys from the primary index, partitioned or not, for now),
  and bind named query values positionally. Catalog reads use the
  access-restricted `VX` views.
  External procedures are untested against a live system. Table selects
  send `max_rows` as `TOP n`, and the docs and the example config still
  advise a low cap (50) on large tables. DSNs remain environment-only, and
  the core install does not import the driver.
- **Firebird database dialect** (#92): the database adapter can connect
  through the optional `firebird-driver`, introspect user tables, columns,
  primary keys and stored procedures from the `RDB$` catalogs, and bind
  named query values positionally while keeping DSNs environment-only.
- **SAP SQL Anywhere database dialect** (#96): `dialect: sqlanywhere`
  exposes owner-scoped base tables through the existing explicit table and
  column allowlists and named parameterized queries. It reads columns,
  generated/default/identity values, primary keys, procedures, and functions
  from SQL Anywhere's `SYS` catalog and translates repeated named parameters
  to ordered `?` binds. The `sqlanydb` driver is lazy and optional; install it
  with `pip install "legacy2mcp[db-sqlanywhere]"`. `init --db-dialect
  sqlanywhere` remains select-only with writes off.
- **Progress OpenEdge dialect for the DB adapter** (#95): a new
  `dialect: openedge` connects to Progress OpenEdge SQL92 databases over
  ODBC (`pip install "legacy2mcp[db-openedge]"` with the Progress DataDirect
  OpenEdge ODBC driver installed separately). Metadata is read from
  `SYSPROGRESS.SYSTABLES` and `SYSPROGRESS.SYSCOLUMNS` (default owner
  `PUB`), double-quote identifier quoting handles hyphenated names such as
  `cust-num`, `:param` placeholders are rewritten positionally for `pyodbc`,
  `recid`/`logical` types map cleanly, and `discover --stored-procs`
  isn't supported. Tests run offline with a mocked `pyodbc` connection.
- **Redis adapter** (#99): an allowlisted key space becomes `get_` and `ttl_`
  tools (`GET`, `HGETALL`, capped `LRANGE`, capped `SMEMBERS`). `set_` (string
  keys) and `delete_` (any key) exist only when `allow_write_operations: true`
  and that key's `writes: true`.
  The model only ever fills a pattern's `{placeholders}`; `KEYS`, `SCAN`, `EVAL`,
  `CONFIG` and `FLUSH*` are not implemented, list and set reads are capped, the
  URL comes from an environment variable, and the `redis` client is a lazy
  optional extra (`legacy2mcp[redis]`).
- **SOAP WS-Security XML Signature** (#127): the SOAP adapter can sign each
  request Body and Timestamp with RSA-SHA256/SHA-256 and verify responses
  against a separate service certificate. Signing material is referenced only
  through environment variables, `xmlsec` is a lazy optional extra, and
  PasswordText now refuses plain-HTTP WSDL and service URLs. Signing material
  is validated before discovery, signed response Timestamps are checked for
  freshness across common fractional-second formats, and unsigned SOAP Faults
  are clearly reported as unauthenticated. A present but unsigned Timestamp is
  rejected even when Timestamp presence is optional.
- **SOAP mutual TLS and WS-Security UsernameToken** (#127): the existing
  `soap` adapter can use environment-named client certificate, unencrypted
  private-key, and CA-bundle paths on the same Requests session that fetches
  the WSDL and invokes operations. It can also add a PasswordText or
  PasswordDigest UsernameToken whose password comes from an environment
  variable. This first slice adds no dependency.
- **Per-role tool patterns** (#17): an adapter's `authorization` block takes
  a `roles` map from a role to the globs that role may use. It narrows what
  the allow/deny patterns left, per caller, on every request: `tools/list`
  and `describe_capabilities` show a caller only its role's tools, and
  calling another of that adapter's tools answers `Unknown tool`. Once an
  adapter has a `roles` map, a role it doesn't list gets none of its tools,
  and so does a caller with no role, including one that sent
  `server.token_env`'s token. Adapters without a `roles` map are unchanged.
  A role pattern that matches no tool, a role that no caller can have, and
  an empty map log a warning at startup. A `roles` key under an adapter's
  `authorization` no longer fails to load.
- **GraphQL adapter** (#126): a new `type: graphql` adapter. Each operation
  listed in config stores its whole GraphQL document and becomes one tool
  whose arguments are that document's variables, so the model never sends
  query text. graphql-core parses each document when the config loads: a
  `mutation` is a write and stays hidden unless `allow_write_operations:
  true`, a `subscription` is rejected, and a document with several
  operations must name one in `operation_name`. Variables map from GraphQL's
  built-in scalars, lists, and custom scalars listed under `scalars:`; input
  objects and enums fail validation instead of becoming unchecked objects.
  A response with any `errors` is an error, even with partial `data`. Auth
  is the REST adapter's `basic`/`bearer` block. Introspection is not needed.
  Install with `pip install "legacy2mcp[graphql]"`. `init --graphql-url` is
  next.
- **Read-only SAP RFC / BAPI adapter** (#103): a new `type: sap_rfc`
  adapter exposes only explicitly allowlisted `write: false` function modules.
  Schemas are introspected from PyRFC function metadata, including closed
  nested structures and tables, and SAP decimals, NUMC values, dates, times,
  and binary data keep lossless JSON representations. Credentials come from
  named environment variables, every call uses its own connection and timeout,
  and BAPI `RETURN` errors surface as `AdapterError`. `RFC_READ_TABLE` and all
  writes remain unavailable. Tests use hand-written recorded metadata and a
  fake connection, with no PyRFC package, NW RFC SDK, or SAP system required.
- **A repo scan flags two different server databases**: an app on Postgres
  plus an ETL or migration script with `create_engine("mssql+pyodbc://...")`
  (or a driver import) for the old system used to give whichever the scan saw
  last, with no TODO. When the scan finds more than one server dialect, the
  config now gets a TODO naming each one and the file it came from, and the
  dialect that was picked.
- **Configured REST media type** (#176): optional adapter-level `accept`
  sends a reviewed `Accept` header without exposing headers as tool arguments.
  Rejects empty or malformed values and CR/LF; existing defaults and basic
  or bearer authentication are unchanged. The FHIR guide uses it instead of
  requiring `_format=json` in each tool call.
- **Queue adapter for RabbitMQ** (#9, #147): a new `type: queue` adapter.
  Each queue listed in config gets a read-only `peek_<queue>` tool, which
  returns up to N waiting messages and puts every one back, and a
  `publish_<queue>` tool, which is a write and only exists with
  `allow_write_operations: true`. No tool takes a queue name, so only queues
  in config are reachable. The broker URL is read from the environment
  variable in `url_env` and never echoed in errors. Peek requeues messages,
  which marks them `redelivered` and counts toward a quorum queue's
  `delivery-limit`; the tool's description says so, and `peek: false` turns
  it off for a queue. Queue tools take the same `authorization` patterns as
  other adapters. `init --from-contract` turns a `discover --queue-config`
  contract into this config. Install with `pip install "legacy2mcp[queue]"`.
  Kafka and SQS are next.
- **SQLite dialect for the database adapter** (#87): `dialect: sqlite`
  exposes a SQLite file through the same table allowlist and named queries
  as the other databases, and `init --db-dialect sqlite` builds a starter
  config from the file's tables. The DSN is the file's path and the driver
  is the standard library's `sqlite3`, so there is no extra to install. The
  file is opened read-only unless `allow_write_operations: true`: with
  writes off SQLite itself refuses a statement that would change it, and a
  path that doesn't exist is an error instead of a new empty database. A
  repo scan (`init --local-path` / `--github-url`) that finds ORM models
  and `import sqlite3` now writes `dialect: sqlite` instead of defaulting
  to `postgres`, with a TODO naming the file the import came from; a server
  driver imported anywhere in the repo still wins.
- **A repo scan reads the dialect from `create_engine()`**: most SQLAlchemy
  apps never import their driver, so a scan that found ORM models and only
  `create_engine("postgresql://...")` or `create_engine("mssql+pyodbc://...")`
  fell back to `postgres` with a TODO. The scheme of a literal URL passed to
  `create_engine()` or `create_async_engine()` (positional or `url=`) now
  sets `postgres`, `mssql`, `oracle` or `sqlite`, and wins over a driver
  import, except that a `sqlite` URL doesn't replace a server driver, and a
  `sqlite` dialect from a URL gets the same review TODO naming the file as
  one from `import sqlite3`. A URL
  read from a variable or the environment, or one for a database without a
  dialect yet, keeps the `postgres` default and its TODO.
- **MySQL / MariaDB dialect for the database adapter** (#86): `dialect:
  mysql` exposes a MySQL or MariaDB database through the same table
  allowlist and named queries, `init --db-dialect mysql` builds a starter
  config from its tables, and `discover --stored-procs --db-dialect mysql`
  reads its procedures and functions. The driver is PyMySQL, installed with
  `pip install "legacy2mcp[db-mysql]"`, and the DSN is a
  `mysql://user:password@host:3306/database` URL (`ssl_ca`, `ssl_cert`,
  `ssl_key` and `ssl_verify_identity` in its query string; with `ssl_ca` the
  server's certificate and host name are both checked unless
  `ssl_verify_identity=false`, and the other three options are refused without
  `ssl_ca`). Unless
  `allow_write_operations: true`, the session is set `READ ONLY`, so the
  server refuses a statement that would change anything.
  A repo scan also recognises MySQL now: a `pymysql`, `MySQLdb` or
  `mysql.connector` import, or a `mysql://` / `mariadb://` URL in
  `create_engine()`, sets `dialect: mysql`.

### Changed
- **`analyze`: an unresolved write route is no longer read-only** (#272): a
  `POST`/`PUT`/`PATCH` route whose handler can't be resolved rates as a
  low-risk write and a `DELETE` as high risk, in every language, with a note
  that its effects are unverified. Before, it counted as read-only.

- **Table selects send the row cap to the database** (#248): `select_<table>`
  tools now write `min(limit, max_rows)` into the query through a new
  per-dialect `DbDialect.limit_select()` hook, so the database stops early
  instead of returning every matching row: `LIMIT n` on Postgres, MySQL and
  SQLite, `FETCH FIRST n ROWS ONLY` on Db2, `TOP (n)` on SQL Server, `TOP n`
  on Access, Teradata, SQL Anywhere and OpenEdge, and `FIRST n` on
  Firebird. Oracle keeps the SQL unchanged for now. Rows are still capped in
  Python afterwards, and named queries are not rewritten.
- **`analyze` reads argparse `add_argument()` calls**: a sub-command's
  params are now its own arguments (`config`, `log_level`, ...) with their
  type and whether they're required, instead of the handler's `args`. This
  includes argument groups, `parents=[...]`, and arguments added by a helper
  function or a literal `for p in (a, b)` loop in the same file. Options on
  the top-level parser are not repeated on every sub-command. Image and
  document suggestions, and roadmap estimates, can change because they match
  on param names; a `bool`, `int` or `float` param no longer counts, so a
  flag like `--scan-only` doesn't suggest images. A sub-command whose
  variable is also a parameter of another function or lambda is no longer
  lost, so new entry points can appear and flow ids can change; re-export
  selections after re-running `analyze`.

### Fixed
- **`web.xml` from a scanned repository is parsed as untrusted input**: a
  document that declares entities (billion laughs, XXE) or isn't UTF-8 is
  skipped, and `defusedxml` (now in the `analyze` extra) parses the rest
  when installed. Without it the standard library parser is used, so an
  older install keeps its servlet mappings.
- **Table selects re-check filter names** against the table's allowlisted
  columns before they reach the SQL text, instead of relying on the tool's
  input schema alone.
- **Keyword route paths in `analyze`** (#261): `@app.route(rule="/orders")` and
  `@router.get(path="/orders")` are now detected like their positional forms;
  a non-literal value is still skipped.
- **REST path parameters stay in their segment** (#203): values are
  percent-encoded, and empty, `.` or `..` values are rejected with an
  `AdapterError`.
- **Postgres named queries with a literal `%`**: a `LIKE 'rush%'` in a
  `queries:` entry is now doubled before psycopg sees it, instead of failing
  as a bad placeholder.

- **REST endpoints with a non-GET method and no `write: true`** were exposed
  even with `allow_write_operations: false`. A POST, PUT, PATCH or DELETE
  endpoint now counts as a write however it was written.

- **`legacy2mcp generate` on a route that reads an HTTP header or cookie**:
  a generated REST endpoint takes path, query and JSON body inputs only, so
  a handler input such as `@RequestHeader("X-Api-Key")` failed config
  validation and stopped `generate`. Such inputs are now left out of the
  generated endpoint, listed as a TODO comment in the generated config, and
  the endpoint is marked `needs_review`.
- **Oracle table tools against a real Oracle**: the catalog lookup for a
  table's columns bound a variable named `:table`, which Oracle rejects
  (ORA-01745), so `init --db-dialect oracle` and a server with an Oracle
  table failed at that lookup. `select_<table>` and `insert_<table>` now
  also upper-case the configured table and schema the way the lookup
  does: `name: orders` with `schema: sales` targets `SALES.ORDERS`.
- **analyze: Flask `add_url_rule()` and `MethodView` routes** (#214): routes
  registered with `app.add_url_rule(rule, view_func=...)` (positional or
  keyword, with Blueprint prefixes and `methods=`) and class-based views via
  `Class.as_view(...)`, inline or through a variable, are now entry points.
  A class route with explicit methods resolves to just those verbs' methods.
- **analyze: template-string SQL in Python `execute()`** (#208): SQL written
  as an f-string or `.format()` call is now classified as a read or write
  like a plain string, instead of `db unknown`.
- **OpenAPI discovery keeps a nullable enum**: a parameter or body field
  whose `enum` lists `null` next to its values (OpenAPI 3.0
  `nullable: true`, or 3.1 `type: [string, "null"]`) lost the whole enum,
  so the generated tool accepted any value. The `null` entry is now left
  out and the other values are kept.
- **OpenAPI discovery reads a JSON body declared with media type
  parameters**: a request body listed under `application/json;charset=UTF-8`
  (what Spring's `APPLICATION_JSON_UTF8_VALUE` produces) or another casing
  such as `Application/JSON` was not recognised as JSON, so the operation
  came out with no body fields. Both `discover --openapi-file` and
  `init --rest-url` now match the media type case-insensitively and ignore
  its parameters.
- **OpenAPI discovery resolves a `$ref` request body**: a `requestBody`
  given as `$ref: '#/components/requestBodies/Order'` has no `content` of
  its own, so the operation came out with no body fields and the generated
  tool could not send any. Both `discover --openapi-file` and
  `init --rest-url` now resolve the local ref before reading the JSON
  schema.
- **OpenAPI discovery resolves `$ref` parameters**: a parameter given as
  `$ref: '#/components/parameters/UserId'` has no `name` or `in` of its own,
  so it was skipped and a ref'd path param never reached the contract or
  the generated endpoint. Both `discover --openapi-file` and
  `init --rest-url` now resolve local refs first, so the parameter is kept
  and an operation can still override it by `name` and `in`.
- **`analyze` applies FastAPI `include_router(..., prefix=...)`**: a route on
  a router included with a literal prefix now gets it, also through nested
  routers and when the router lives in another module. Before, every route
  of a router included as `app.include_router(items.router, prefix="/items")`
  lost the prefix, so many came out as `GET /`. Only routes on that router
  get the prefix, even when one module defines several. Flow ids for those
  routes change; re-export selections after re-running `analyze`.
- **OpenAPI discovery reads parameters declared on the path item**:
  parameters listed once under a path (`/users/{userId}: parameters:`)
  apply to every operation there, but only the operation's own list was
  read, so `userId` was missing from the contract and the generated
  endpoint could never fill in its path. Both `discover --openapi-file` and
  `init --rest-url` now include them; an operation that declares the
  same `name` and `in` again overrides the path item's.
- **REST OpenAPI discovery** (#175): probe `/api-docs` and `/v3/api-docs`,
  parse JSON or YAML through the file loader's shared validation boundary,
  and close streamed downloads at a 25 MiB limit, preserving normal redirects;
  warn when `init` discovers more than 200 operations so the generated
  endpoint list is reviewed and reduced before use.
- **`discover --postman-file` reads string URLs without a scheme**: a
  request URL such as `{{baseUrl}}/users/:id` or `api.example.com/users`
  kept the host as the first path segment (`/{{baseUrl}}/users/{id}`), so
  the generated REST endpoint could never be reached. The host is now
  dropped the way Postman reads these URLs.
- **`analyze` reads `name=` on click and typer commands**: a command
  declared as `@cli.command(name="scan")` is now reported as `cli scan`
  instead of being named after its function (`cli scan-command`). Flow ids
  for click/typer commands can change; re-export selections after
  re-running `analyze`.
- **`discover --postman-file` keeps requests saved as a URL string**: the
  v2.1 schema lets a collection item store its `request` as just the URL
  (`"request": "https://api.example.com/users"`), which Postman sends as a
  GET. Those items were dropped from the contract without a word; they
  now become GET operations.
- **REST params with an `enum` and a non-string `type` can be called
  again**: `init --from-contract` writes enum values as strings (an
  integer OpenAPI enum `[10, 50]` becomes `["10", "50"]`), so the tool
  schema asked for an integer that was also one of those strings, and every
  call failed validation. The rest adapter now converts enum values to the
  param's `integer`/`number`/`boolean` type. Values that are not exactly
  of that type, such as `1_000` or a non-finite `nan`/`inf`, stay strings,
  so `tools/list` remains valid JSON.
- **`discover --postman-file` reads a repeated query key as one param**: a
  key saved more than once (`?tag=a&tag=b`, or twice in `url.query`) gave
  one contract field per occurrence, so `init --from-contract` wrote the
  same param twice, possibly with two types (`limit` as both `integer` and
  `string`). It is now one field, typed from all its values the way
  `discover --har-file` does it.
- **`discover --har-file` types a field from every sample**: a query
  param's type came from one arbitrary observed value, so `q=10` and
  `q=shoes` could come out as `integer` on some runs, and a body field
  took the type of its last sample (`2.5` then `1` gave `integer`). Values
  of both kinds now give `string`, integers mixed with decimals give
  `number`, and `null` samples are ignored (a field only ever `null` is
  a `string`).
- **`discover --har-file` counts a field once per request**: a key repeated
  in one request (`?tag=a&tag=b`, or the same name in the query and the
  JSON body) was counted once per occurrence, so a field sent in every
  request came out as not required ("Observed in 3/2 sampled request(s)"),
  and a single request with a key repeated three times was enough to pass
  the three-sample enum threshold and persist its values.
- **`discover --postman-file` reads every `url.path` shape of the v2.1
  schema**: a path saved as a string (`"users/:id"`) was split into single
  characters (`/u/s/e/r/s///:/i/d`), and a path segment saved as a
  `{"type", "value"}` object stopped the whole import with a `TypeError`.
  Both now give `/users/{id}` with an `id` path param.
- **`discover --postman-file` keeps query keys saved without a value**: in
  a string URL, `?q=` and `?debug` were dropped, while the same keys in
  `url.query` with an empty value were kept. Postman sends them in both
  cases, so both now give a `string` query param.
- **`discover --har-file` keeps query keys sent without a value**: `?q=`
  and `?debug` were dropped, so a flag sent on every request never became a
  param, and a key left empty in one request was counted as missing from it
  (`required: false`). They now count as present; like a null body value,
  an empty value doesn't decide the field's type or its enum.
- **OpenAPI discovery reads Swagger 2.0 parameter types**: Swagger 2.0
  specs (what `/swagger.json` usually serves) put `type` and `enum` on the
  parameter itself, not under `schema`, so every path and query param came
  out as a `string` flagged for review and lost its enum. Both
  `discover --openapi-file` and `init --rest-url` now read them from
  wherever the spec puts them.
- **OpenAPI discovery reads OpenAPI 3.1 nullable types**: 3.1 specs write
  a nullable value as a type list, `type: [integer, "null"]`, so those
  params and body fields came out as `string` flagged for review. A list
  with one type besides `null` now maps to that type; a list of two or
  more real types is still flagged.
- **More SOAP operations are treated as writes** (#254): the shared
  write-verb list now covers `send`, `reset`, `merge`, `upsert`, `undelete`,
  `empty`, `invalidate`, `process` and `convert`, so a config with
  `allow_write_operations: false` no longer exposes `sendEmail`,
  `resetPassword`, `merge`, `upsert`, `undelete`, `emptyRecycleBin`,
  `invalidateSessions`, `process` or `convertLead`. This changes which tools an
  existing SOAP config exposes: against Salesforce's Partner WSDL, `inspect`
  lists 19 operations instead of 28. The check is a name prefix, so a read-only
  operation such as `ConvertTemperature` is hidden too; `include_operations`
  does not override it, and a per-operation override is tracked in #241.
  The same name check also feeds `analyze`'s risk rules and the REST, OpenAPI
  and Postman generators, so an operation named `processX` or `convertX` now
  rates as a write in `analyze` reports too.

## [0.8.0] - 2026-11-30

### Added

- **Tool authorization patterns** (#17): an adapter's new `authorization`
  block takes `allowed_tool_patterns` and `denied_tool_patterns`, globs over
  its tool names without the `<adapter_id>_` prefix. Deny wins. They apply
  after discovery, so `allow_write_operations` and the operation filters
  stay the ceiling. A hidden tool is left out of `tools/list` and
  `describe_capabilities` and answers `Unknown tool`.
- **Caller roles** (#17): a top-level `authorization` block with
  `stdio_role` and per-role HTTP bearer tokens (`roles.<name>.token_env`).
  The role is recorded in every audit line (`"stdio:operator"`,
  `"http:reader"`). `server.token_env` keeps working alongside role tokens.
- **The `db` adapter calls stored procedures (Postgres)**: each entry under a
  new `procedures:` list becomes a `proc_<name>` tool. Parameters and their
  `IN`/`OUT`/`INOUT` modes come from the live catalog; `IN`/`INOUT` values
  are the tool's arguments, a procedure's `OUT`/`INOUT` values come back as
  one object, and a function's result set as rows. Every procedure counts
  as a write unless marked `read_only: true`, which runs it in a read-only
  transaction. SQL Server and Oracle are follow-ups (#10).
- **New look for the `analyze` report** (#145): a dark glass design by
  default, with bright text, rounded cards, numbered sections, risk-colored
  flow edges and glowing KPI tiles. The light theme is still one click away,
  and printing (or Save as PDF) always uses light colors.

### Changed

- The check that a non-loopback HTTP host has a token moved from
  `ServerConfig` to `Legacy2McpConfig`, so `authorization.roles` tokens
  satisfy it too.
- **SECURITY.md points to the OWASP Vulnerability Disclosure Program**
  (#152) as the preferred way to report a vulnerability, next to GitHub
  private vulnerability reporting. Each advisory will name the affected
  versions, the fixed version and any workaround.
- **CI runs `ruff check`** (#142): pyflakes errors, statement-level
  pycodestyle errors and import order. See CONTRIBUTING.md.
- **The MCP Inspector check passes with a warning when the public Petstore
  demo is down** (#156), instead of failing every build. A successful call
  is now checked more strictly: content, no `isError`, and audit-logged as a
  success.
- README report screenshots and the sample report use the new design (#155).
- Unit tests for `legacy2mcp run` (stdio and HTTP) and `main()` subcommand
  dispatch (#146).

### Fixed

- **`analyze` resolves a bare argparse handler in a class body**:
  `set_defaults(func=serve)` directly inside `class App:` now maps to
  `App.serve` when the class defines it above that line, not to a
  top-level `serve`. A bare name that only matches a method elsewhere no
  longer becomes a handler that doesn't exist.

## [0.7.0] - 2026-11-29

### Added

- **`legacy2mcp analyze` reads Java** via `tree-sitter-java`. It detects
  Spring Boot (`@RestController`, `@RequestMapping`, `@GetMapping`/...,
  `@PreAuthorize`/`@Secured`, `@Async`), Java Servlets (`@WebServlet` and
  `WEB-INF/web.xml` mappings), and JAX-RS (`@Path`, `@GET`/`@POST`/...)
  entry points, resolves typed receiver calls across classes, and classifies
  Spring Data JPA, `JdbcTemplate`, `EntityManager`, raw SQL,
  `RestTemplate`/`WebClient`, `JavaMailSender`, Stripe/PayPal,
  Kafka/JMS/RabbitMQ, `Files`, and `PasswordEncoder` side effects.
- **`analyze` finds argparse sub-commands**: each `add_parser("name")`
  whose `set_defaults(func=handler)` names a handler becomes a CLI entry
  point (`cli name`, or `cli db migrate` for nested sub-commands), so a
  tool built on plain argparse no longer reports zero entry points.

### Changed

- `--html-file`: operation descriptions name the saved file without its directory (`Discovered from a <form> in page.html.`), so a local path no longer appears in each tool's description. The `# Source:` header still records the path as you passed it, like `--openapi-file`. Follow-up to #46.

## [0.6.1] - 2026-11-28

### Added

- **`--html-file` on `discover` and `init`** (#7): the `--webpage-url`
  form and content extraction, run on one saved HTML page (for example, a
  page behind a login) instead of a live URL. Nothing is fetched or
  crawled. Relative form actions resolve against `/` with a note, and
  `base_url` stays `REPLACE_ME_BASE_URL`. Passing `--max-pages` or
  `--max-depth` with it is an error.
- **`legacy2mcp init --db-dialect`** (#11): a starter `type: db` config
  straight from a live Postgres, SQL Server or Oracle database. It reads
  the schema's base tables and columns from the system catalog (a new
  `list_tables()` on each dialect), with the DSN taken from the
  environment variable named by `--db-dsn-env` and never written. Every
  table is select-only with writes off; `--db-tables` picks tables, and a
  schema with more than `--db-max-tables` (25) tables needs that list.
- **`legacy2mcp run` over HTTP** (#12): `server.transport: http` serves
  the same tools over the MCP SDK's Streamable HTTP transport, at
  `server.host` / `server.port` / `server.path` (default
  `127.0.0.1:8000/mcp`). `server.token_env` names the environment variable
  holding a bearer token every request must send; a non-loopback host
  without it is a config error. On localhost the SDK's DNS-rebinding
  protection is on. `server.host` now defaults to `127.0.0.1`.

## [0.6.0] - 2026-11-28

### Added

- **`legacy2mcp analyze <path>` (preview, milestone 1 of the v2 plan)**: a
  local, static, whole-codebase scan written to `analysis.json`. It records
  languages, frameworks, entry points (Flask/FastAPI/Django routes,
  click/typer and Django management commands, Celery tasks,
  APScheduler/`schedule` jobs, pika consumers), and every function's calls
  and side effects (db, http_out, email, payment, queue, file, auth). The
  scan respects nested `.gitignore` files, `.legacy2mcpignore` and
  `--exclude`, and skips tests/migrations unless `--include-tests` is
  passed. It needs the new `legacy2mcp[analyze]` extra (`pathspec`). No
  existing command changes.
- **`analyze` reads JavaScript and TypeScript (milestone 2)** via
  tree-sitter. It finds Express routes, `router.route()` chains and
  `app.use()` mounts, Next.js pages- and app-router API routes, node-cron
  jobs, BullMQ workers, amqplib/kafkajs consumers and commander commands,
  plus Prisma, Mongoose/Sequelize, raw SQL, Stripe, nodemailer/Resend,
  axios/fetch and fs side effects. Entry points now record their middleware
  and decorators. `analysis.json` gains a `graph` section: internal call
  edges (including Celery `.delay()` as async edges), module dependencies,
  and function-to-resource data-access edges. The `analyze` extra now also
  installs `tree-sitter` with its JavaScript and TypeScript grammars. Without
  them, JS/TS files are still counted and the run says so.
- **`analyze` traces business flows and labels their risk (milestone 3)**.
  Every entry point becomes a flow: its handler, each internal call
  (depth-first, in source order, including Celery/queue hand-offs marked as
  background), and every side effect along the way. Rules label each step
  and flow read-only, low-risk write or high-risk (payments, deletes,
  external HTTP sends, email, credential/token changes, HTTP DELETE), and
  record each reason with its file and line. A flow notes when a write has
  no visible authentication middleware or check. Handlers that branch on
  the request method (`if request.method == "POST"`, `switch (req.method)`)
  are traced per method, so a GET doesn't inherit its DELETE branch.
- **Interactive HTML report (milestone 4)**: `analyze` now writes
  `report.html` next to `analysis.json` (`--format html,json`, both by
  default), and `legacy2mcp report <analysis.json|dir>` regenerates it. It
  is a single self-contained file with Cytoscape.js 3.30.2 (MIT) vendored
  inline and a Content-Security-Policy that blocks network access. It has
  an executive summary, a codebase map, call-graph and data-flow views,
  business flows, proposed MCP tools with include toggles and a
  `selections.json` export, and a methodology appendix. It supports search,
  risk filters, light/dark themes, print-to-PDF and `#flow=<id>` deep
  links.
- **Offline MCP tool proposals**: one per HTTP flow, with a name, a
  description listing what the flow reads and changes, and a JSON Schema
  built from path/query/body params. Read-only tools start included; writes
  start excluded.
- **Optional AI enrichment for `analyze` (milestone 5)**, bring your own
  key. It sits behind a provider interface: `anthropic` (official SDK, in the
  `legacy2mcp[ai]` extra; `claude-opus-5-5` by default, structured JSON output,
  server-side refusal fallbacks) and `openai` (any OpenAI-compatible
  endpoint over `requests`). Before sending, it shows the request count,
  estimated tokens and cost, and the redaction count, and asks to confirm
  (`--yes`, `--ai-dry-run` writes the exact payloads). It sends structure
  only by default; source code only with `--ai-snippets`. Every payload is
  scanned for secrets by content (API keys, tokens, JWTs, private keys,
  credentials in connection strings, secret assignments) and redacted.
  `--max-tokens-budget` is enforced per request. AI may rename and describe
  flows and tools and add review notes, but never changes risk levels or
  selections. Any failure falls back to the offline result.
- **Orchestration blueprint, multimodal opportunities and roadmap
  (milestone 6)**. Rules build a coordinator with one specialist agent per
  business domain and an operations agent for background flows, and put an
  approval point on every write tool (human for high-risk, policy for
  low-risk). Document, image and voice opportunities are inferred from code
  names, each with its evidence. A three-phase roadmap (read-only tools →
  low-risk writes with approval → orchestration) gives effort (S/M/L, days),
  risk, prerequisites and exit criteria per phase. The report gains agent
  topology, multimodal and roadmap sections. With AI enabled, an extra
  request names and describes agents, adds evidence-tied multimodal ideas
  and writes orchestration notes.
- **`legacy2mcp generate <analysis>` (milestone 7)** turns approved tools
  into a runnable `type: rest` config for the existing server. Selection
  comes from `--flows` (flow ids or tool names), `--selections` (the
  report's export) or each tool's default (read-only only). The config is
  validated against the runtime schema before it's written. Write tools are
  included but hidden until `allow_write_operations: true`
  (`--allow-writes`); high-risk tools are labelled. TODOs cover structured
  bodies, form fields, missing auth, base URL and the approval step.
  `--auth-token-env` configures bearer auth. It prints the MCP client
  connection snippet. `render_yaml()` gained an optional `generator` label;
  existing callers are unchanged.
- **Docs and launch material (milestone 8)**: a README quickstart for the
  new flow, the [`analyze` guide](docs/analyze.md), a
  [sample report](docs/sample-report/) generated from the open-source
  microblog app, docs-site pages and two blog posts (`docs/site/`), an
  MCP-ready badge (`docs/badge.md`, with the snippet in the report
  appendix), a VHS demo script (`demo/analyze.tape`), a launch kit, a
  CONTRIBUTING section on the analyzer, and a list of good first issues.
  `install-skill` now teaches assistants `analyze` and `generate`.

### Changed: project moved to the OWASP GitHub org

- The repository moved from `bvenkata/legacy2mcp` to
  [`OWASP/legacy2mcp`](https://github.com/OWASP/legacy2mcp). Old GitHub URLs
  redirect.
- **MCP Registry name changed** from `io.github.bvenkata/legacy2mcp` to
  `io.github.OWASP/legacy2mcp`. Registry publishing uses GitHub OIDC, which
  only authorizes the repo owner's namespace. The old entry stays listed at
  0.5.1 and gets no further updates. The PyPI package name `legacy2mcp` is
  unchanged.

### Changed (found by running `analyze` on a real codebase)

- `form.validate_on_submit()` is treated as a POST-only branch (Flask-WTF),
  so GET flows don't inherit form-submit writes.
- A credential check (`check_password`, `bcrypt.compare`) no longer counts
  as an authenticated caller; token/session verification does. Sign-in,
  sign-up and password-reset routes are public by design and are not
  flagged for missing auth.
- RQ `enqueue()` is a queue write; f-string and `str.format()` URLs keep
  their host; deleting local files is low-risk (deleting records stays high).
- At most 8 specialist agents: when path segments give more domains, flows
  are grouped by handler module (e.g. Flask blueprints).
- `analysis.json`/`report.html` no longer record the absolute path of the
  analyzed repo (`meta.root`), which exposed the local username when a
  report was shared.

- **`legacy2mcp --version` / `-V`**: prints the installed package version and
  exits without needing a subcommand. The version comes from the installed
  distribution metadata, so it can't drift from `pyproject.toml`.

### Fixed

- AI enrichment: secrets in double quotes inside handler snippets
  (`SECRET_KEY = "..."`) were not redacted, because redaction ran on the
  JSON-encoded payload, where the quotes are escaped. Fields are now redacted
  before encoding, with a second pass over the encoded payload.
- AI enrichment: tokens billed by failed requests now count against
  `--max-tokens-budget`, and the orchestration request uses the AI flow names.
- Risk: decorators that turn auth *off* (`@permission_classes([AllowAny])`,
  `@login_not_required`, `@csrf_exempt`), or that just live in a module named
  `auth`, no longer count as authentication.
- `generate`: a `flow:<id>` selection wins over a stale tool name;
  `--server-name` is used as given; REST endpoint settings are validated at
  generate time.
- Flow ids can no longer collide (`/a/b`, `/a-b` and `/a-b-2`); an unreadable
  file is counted as excluded instead of aborting the analysis.

- **Oracle `discover --stored-procs` finds procedures and functions inside
  a package**: they show up as `PACKAGE.ROUTINE` (with `#<overload>` when
  the package overloads the name), so the contract's `db_object` says which
  package each one lives in. A standalone procedure no longer picks up the
  arguments of a packaged routine that has the same name.
- **A bad `--config` no longer dumps a traceback**: `run`, `inspect` and
  `demo --config` now print one `error: ...` line and exit 1 when the
  config file is missing, isn't valid YAML, or fails schema validation.
  `load_config()` raises a new `ConfigError` for all three, naming the
  path (and the YAML line or the failing field).

## [0.5.1] - 2026-10-23

### Added

- **`legacy2mcp init --webpage-url`**: a website now goes straight to a
  runnable config, same as `--wsdl-url`/`--rest-url` already did --
  `init` runs the identical crawl `discovery/webpage.py` does for
  `discover --webpage-url` (same `--max-pages`/`--max-depth` bounds),
  then skips straight to `classify.build_config_from_contract()` instead
  of stopping at a `contract.yaml` for a separate review step. Every
  operation still lands at `confidence: low` / `needs_review: true` in
  the generated TODOs -- going straight to `init` skips a file, not the
  review. `discover --webpage-url` is still there for anyone who wants
  to review the contract before anything gets built. Added to the
  interactive `legacy2mcp init` prompt as option 3 (bumping the repo
  option to 4).

## [0.5.0] - 2026-10-23

### Added

- **`legacy2mcp discover` now auto-launches the demo too**, not just
  `init`. In an interactive terminal, once the contract is written, if it
  has anything invocable in it, `discover` also writes a runnable
  `config.yaml` (`--write-config`/`--no-write-config`), starts the same
  no-API-key test-chat server `init` can auto-launch, and prints the same
  MCP client connection snippet (see below) -- `--no-chat` opts out (the
  default already, in non-interactive/CI runs). A contract with nothing
  invocable (stored-procs/queue-only) skips the demo with a clear message
  instead of failing the command -- the contract is still written either
  way.
- **A ready-to-paste MCP client connection snippet** (`legacy2mcp/
  client_snippet.py`), printed by `init` and `demo` (and now `discover`,
  above) right after a runnable `config.yaml` exists: the exact JSON
  shown in README.md's "Client support" section (Claude Desktop/Cursor,
  VS Code) plus the Claude Code `claude mcp add` one-liner, with the
  real absolute path already filled in -- connecting it to an AI client
  for real is a copy-paste, not a separate trip to the README.
- **`legacy2mcp demo --from-contract` now also writes a real
  `config.yaml`** alongside the chat page (`--write-config`/
  `--no-write-config`) -- previously the config it built only existed
  in memory for the demo server, so there was nothing on disk for an MCP
  client (or a later `legacy2mcp run`) to actually point at once the
  demo was done.

## [0.4.1] - 2026-10-22

### Fixed

- **`legacy2mcp init --out <path>.html` no longer silently corrupts the
  config it just wrote.** `--out` always has to be a loadable YAML
  config (`run`/`inspect`/`demo --config` all read it as one) -- an
  `.html`/`.htm` path there is now a clear error before anything is
  written, rather than being accepted and then clobbered: the
  auto-generated plain-English report defaults to the same `*.html`
  name as `--out` when `--out` already ends in `.html`, so the report
  write used to silently overwrite the just-written config with its own
  (non-YAML) content -- the next `inspect`/chat-launch step would then
  fail with a confusing YAML parse error pointing at the HTML markup.
  Also guarded the same collision defensively for an explicit
  `--html-out` that happens to match `--out`.

## [0.4.0] - 2026-10-22

### Added

- **`legacy2mcp demo`**: starts the same no-API-key test-chat server
  `init` can auto-launch, directly from a `--from-contract` contract or
  an existing `--config`, and saves a standalone `chat.html` pointing at
  it (opened automatically unless `--no-open`). The server still has to
  keep running (`Ctrl+C` to stop) for that page's `fetch()` calls to
  work -- it's a thin client page with no backend of its own, same
  reason `webui.py`'s existing same-origin page needed a server too; see
  `webui.render_page()`'s docstring. The server now also sends
  `Access-Control-Allow-Origin: *` on its JSON endpoints, since a saved
  `chat.html` opened as a `file://...` page is a different origin than
  the server and the browser enforces CORS even for localhost.
- **`legacy2mcp discover --out contract.html`**: writes a human-readable
  HTML report of the discovered contract instead of plain YAML (pick it
  by the `.html`/`.htm` extension on `--out`). It's still a valid
  `--from-contract`/`demo --from-contract` input, not just something to
  read -- the full contract is embedded in the page as JSON (escaped so
  a literal `</script>` inside any field value, e.g. a crawled page's
  text, can't be mistaken for the real closing tag).

## [0.3.2] - 2026-10-21

### Fixed

- **`init --from-contract` now fills in `base_url` automatically for a
  webpage-sourced contract.** A contract from `discover --webpage-url`
  already carries the live URL it fetched as its `source_label` -- that
  host is the real `base_url`, so there's no reason to leave
  `REPLACE_ME_BASE_URL` for a human to fill in by hand. Every other
  `discover` source (a local file, a database) is unaffected -- they
  still leave the placeholder, since there's no live host to infer it
  from. Practical effect: the generated config is immediately runnable,
  so `legacy2mcp init`'s no-API-key test-chat page now opens right away
  for a webpage-discovered server instead of requiring a manual edit
  first.

## [0.3.1] - 2026-10-21

### Changed

- **`--webpage-url` now crawls, instead of reading a single page.**
  Starting from the URL given, it follows same-site `<a href>` links
  (bounded by new `--max-pages`/`--max-depth` flags, default 25/2) and,
  for every page with no `<form>` but real text content, adds a
  read-only "get this page" operation whose tool returns the page's
  extracted text -- so a plain content site (no forms anywhere) now
  produces a usable contract instead of erroring with "no `<form>`
  elements found". Off-site links are never followed.
- **`adapters/rest_adapter.py`** now strips HTML down to plain text
  (`legacy2mcp/htmltext.py`) when a REST endpoint's response isn't JSON
  but is HTML, instead of returning the raw markup -- matters for the
  "get this page" tools above, and for any legacy REST endpoint that
  happens to answer with an HTML page.

## [0.3.0] - 2026-10-21

### Added

- **`legacy2mcp discover`**: an explicit "figure out what's there before
  generating a server" step, for sources `init` can't read directly --
  a Postman Collection (`--postman-file`), a local OpenAPI/Swagger spec
  file (`--openapi-file`), a database's live stored-procedure/function
  catalog (`--stored-procs`), a HAR traffic capture (`--har-file` -- from
  browser devtools, Postman, or mitmproxy's built-in HAR exporter;
  legacy2mcp never drives a capture proxy itself), a hand-written queue
  description (`--queue-config`), or a plain webpage with no API docs at
  all (`--webpage-url` -- fetches the page and turns every `<form>` in its
  static HTML into a REST operation, one field per input/select/textarea;
  no JavaScript executed, nothing ever submitted). Writes a Legacy
  Interface Contract (`contract.yaml`): every operation's inputs, outputs,
  enums, error codes, read/write side effect, and a confidence level, for
  human review.
- **`legacy2mcp init --from-contract`**: turns a reviewed contract into the
  same `config.yaml` every other `init` path produces. Stored-procedure
  and queue findings are documented in the contract but skipped (with a
  clear TODO) when building the runnable config, since no adapter can call
  either yet.
- **`describe_capabilities`**: every generated MCP server now exposes one
  extra, always-on, read-only meta-tool so a connected agent can ask
  "what can this system do?" (every tool's description, side effect,
  confidence, required fields, known error codes) before calling anything
  for real. Built from the live tool list, never a separate file read at
  serve time, so it can't drift out of sync with what's actually exposed.
- No raw secret or sampled value is ever persisted into a contract --
  only inferred shape. The one gated exception (a small, non-sensitive,
  sufficiently-repeated observed value set becoming an `enum`) is real
  JSON Schema enforcement when it reaches `config.yaml`, not just
  description. See [docs/security.md](docs/security.md)'s new
  `legacy2mcp discover` section for the full redaction policy.

## [0.2.6] - 2026-10-14

### Added

- `skill/legacy2mcp/` -- a [SKILL.md](https://www.agensi.io/learn/what-is-skill-md)
  for AI coding agents (Claude Code, Cursor, Copilot, etc.): teaches an
  agent when and how to use `legacy2mcp` itself -- picking the right
  `init` flag per source type, reviewing the generated config before
  trusting it, and carrying the read-only/audit-logged safety posture into
  its recommendations. `references/sources.md` has the per-source-type
  detail (SOAP/WSDL, REST, GitHub-repo scan, database).
- `legacy2mcp install-skill`: writes/updates legacy2mcp usage instructions
  directly into a project's own AI-assistant context files -- a Claude Code
  slash command (`.claude/commands/legacy2mcp.md`), a Cursor rule
  (`.cursor/rules/legacy2mcp.mdc`), and a `## legacy2mcp` section in
  `AGENTS.md` / `GEMINI.md` / `.github/copilot-instructions.md`. Idempotent
  (re-running updates its own section in place rather than duplicating it),
  same pattern other CLI tools (e.g. DockSec) use so an assistant already
  working in a repo picks up how to drive the tool without a separate
  marketplace lookup.

### Changed

- Upgraded `mcp` 1.29.1 -> 2.3.0. The SDK dropped the `@server.list_tools()`/
  `@server.call_tool()` decorators the server was built on in favor of
  constructor-registered `on_list_tools`/`on_call_tool` handlers that return
  `types.ListToolsResult`/`types.CallToolResult` directly; `server.py` is
  ported accordingly, including explicitly converting a failed tool call
  into an error *result* (`isError: true`) rather than letting it surface
  as a raw exception, which the old decorator used to do implicitly.
  Verified against a real `ClientSession` over the SDK's in-memory
  transport (a gap no prior test covered -- every other test called
  `Legacy2McpApp._dispatch()` directly, bypassing this wiring) and against
  a real `legacy2mcp run` process via the actual MCP Inspector CLI.
- Also bumped `oracledb`'s allowed range (`<3` -> `<27`, matching its real
  versioning scheme) and `actions/checkout`/`actions/setup-python` to v7 in
  CI.

## [0.2.5] - 2026-10-13

### Added

- The test chat page now shows a clickable "Try: ..." example question
  under each discovered tool, generated from that tool's own name/schema
  (e.g. `getPetById` with a required integer `petId` -> "get pet by id 4"),
  so it's obvious what to type for any API, not just the ones in the docs.

## [0.2.4] - 2026-10-13

### Added

- `legacy2mcp init`, run from a real terminal against a config that's
  already usable, now opens a local "try it" chat page in your browser --
  no AI/API key needed, since it's local keyword matching against the
  discovered tools' names/descriptions (not an LLM) that calls the real
  adapter and shows the real response. Skipped for configs that still have
  TODOs to fill in, and never triggered in non-interactive/scripted runs.
  `--no-chat` opts out.

## [0.2.3] - 2026-10-13

### Added

- `legacy2mcp init` now also writes a plain-English HTML report next to the
  generated config (e.g. `config.yaml` -> `config.html`) summarizing, in
  sentences rather than YAML, what tools the server will expose -- every
  REST endpoint / DB table / SOAP target found, which ones can change data
  and are gated behind `allow_write_operations`, and the review TODOs.
  `--html-out` changes where it's written; `--no-html-report` skips it.

### Fixed

- SOAP adapter: a WSDL exposing the same operation on more than one port of
  a service (the common ASMX/WCF pattern of a SOAP 1.1 port and a SOAP 1.2
  port with identical operations -- e.g. the public dneonline Calculator
  WSDL) crashed `legacy2mcp inspect`/`run` with "Duplicate tool name". The
  duplicate port's copy of an already-exposed operation is now skipped
  instead.

## [0.2.2] - 2026-10-13

- Demo GIF and banner/social-preview assets regenerated to show the REST
  adapter and `legacy2mcp init`, not just the original SOAP-only flow.
- Checked-in MCP client configs (`.mcp.json`, `.cursor/mcp.json`,
  `.vscode/mcp.json`), pointed at the bundled Petstore REST demo.
- `llms.txt` at the repo root.
- `.github/dependabot.yml` (pip + github-actions) and a committed `uv.lock`
  for the full dependency graph.
- A client-support badge row backed by `.github/workflows/mcp-compatibility.yml`,
  which re-runs a real `tools/list` / `tools/call` / audit-log check through
  MCP Inspector's `--cli` mode on every push.
- README: Quick start simplified to one copyable 3-command block, a "Why not
  just write an adapter by hand?" comparison section, and various accuracy
  fixes (numbering, stale labels, literal project name in the H1 and opening
  sentence for discoverability).
- No functional code changes since 0.2.1 -- cut purely to refresh the PyPI
  project page's rendered README/metadata.

## [0.2.1] - 2026-10-10

- Fixed: `server.json`'s description exceeded the MCP Registry's 100-character
  limit, so the registry publish step of the 0.2.0 release failed (PyPI
  publish had already succeeded). No code changes -- metadata-only patch so
  both channels ended up in sync.

## [0.2.0] - 2026-10-10

### Added

- **Database adapter** (`type: db`): introspects a live Postgres / SQL Server
  / Oracle schema and exposes `select_<table>` / `insert_<table>` tools for
  an explicit table/operation allowlist, plus named parameterized queries.
  No arbitrary SQL from the LLM, ever.
- **REST adapter** (`type: rest`): endpoint allowlist (method, path, typed
  params) from config, with bearer/basic/none auth. Needed because there's
  no live schema to introspect a plain REST API from the way there is for
  SOAP/DB.
- **`legacy2mcp init`**: generates a starting `config.yaml` from a WSDL URL
  (points a `soap` adapter at it directly), a REST API URL (tries
  OpenAPI/Swagger discovery), or a GitHub repo / local path (static AST scan
  for a SOAP client, an ORM model, or Flask/FastAPI routes). Optional
  OpenAI-compatible LLM assist refines only the ambiguous bits the scan
  flagged -- never a dump of the source -- and is skippable entirely with
  `--scan-only`.

## [0.1.0] - 2026-09-06

### Added

- Initial release: SOAP/WSDL adapter. Introspects any WSDL via `zeep`,
  generates one typed MCP tool per operation with a JSON Schema built from
  the WSDL's own XSD types, validates every call against that schema before
  it reaches the SOAP endpoint.
- Write-like operations (name-heuristic: `Create*`, `Update*`, `Delete*`, ...)
  excluded by default, opt-in via `allow_write_operations: true`.
  `include_operations` / `exclude_operations` allowlist/denylist on top.
- Basic auth support for the WSDL endpoint.
- Audit log: one JSON line per call (tool, arguments, timestamp, outcome).
- CLI: `legacy2mcp run --config ...` and `legacy2mcp inspect --config ...`.
- `stdio` transport.

[Unreleased]: https://github.com/OWASP/legacy2mcp/compare/v0.2.6...HEAD
[0.2.6]: https://github.com/OWASP/legacy2mcp/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/OWASP/legacy2mcp/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/OWASP/legacy2mcp/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/OWASP/legacy2mcp/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/OWASP/legacy2mcp/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/OWASP/legacy2mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/OWASP/legacy2mcp/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/OWASP/legacy2mcp/releases/tag/v0.1.0
