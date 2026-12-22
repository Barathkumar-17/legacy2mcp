# Security model

This document says plainly which protections exist today and which
do not, so you can make an informed decision about where to point
this.

## DB adapter (v0.2)

1. **No arbitrary SQL from the LLM, ever.** This is a hard design
   constraint, not a configurable option. The LLM can only call
   `select_<table>` / `insert_<table>` for tables explicitly
   allowlisted in config, or a named `query_<name>` tool whose SQL
   text was written by whoever owns the config file -- the LLM only
   ever supplies the placeholder *values* a named query declares in
   `params`, never SQL text.
2. **Columns are introspected from the live schema**, not
   hand-maintained in config, so a tool's JSON Schema can't silently
   drift from what the table actually looks like.
3. **Inserts and write-marked named queries require
   `allow_write_operations: true`** on top of being explicitly listed
   -- the same "read-only by default, explicit opt-in for writes"
   posture as the SOAP adapter's `allow_write_operations` flag.
4. **Connection strings never live in the config file.** They're read
   from an environment variable named in `dsn_env`.
5. **Row counts are capped** (`max_rows` per table/query) and enforced
   in the adapter after the query runs, as a safety cap against an
   unexpectedly huge result set -- not a pagination feature. Table
   selects also send the cap to the database (`LIMIT`, `TOP`, `FIRST`
   or `FETCH FIRST`) on every dialect except Oracle, which doesn't
   yet.
6. **Stored procedures are allowlisted by name in config, and the LLM
   never names one** (Postgres, SQL Server and Oracle so far). Each entry under
   `procedures:` is a fixed `proc_<name>` tool. Its name must be a plain
   identifier, must match exactly one routine in the live catalog (an
   overloaded name is refused), and is quoted and schema-qualified in the
   call. Every argument is a bound parameter, keyed by a generated
   placeholder, never SQL text. Since the catalog can't say what a
   procedure does, each one counts as a write and needs
   `allow_write_operations: true` unless config marks it `read_only:
   true`. A `read_only` call runs in a read-only transaction, so Postgres
   and Oracle refuse any table write the procedure attempts anyway -- though not
   every side effect (a sequence's `nextval()`, calls to other systems),
   so mark a procedure `read_only` only when you know what it does.
   SQL Server has no read-only transaction, so a `read_only` call there
   is rolled back instead of committed; a procedure that issues its own
   `COMMIT` or reaches outside the database (linked servers, mail) can
   still make a change stick. On SQL Server a parameter name goes into
   the `EXEC` text unquoted (T-SQL can't delimit one), so only names made
   of letters, digits and `_` are accepted. Oracle parameter names go into
   the call's named notation unquoted for the same reason, with the same
   rule. On Oracle too, a routine that issues its own `COMMIT` (which
   ends the read-only transaction) or uses an autonomous transaction can
   still make a change stick from a `read_only` call.
7. **A SQLite file is opened read-only unless `allow_write_operations:
   true`.** With writes off, SQLite itself refuses any statement that
   would change the file, so a named query that writes without being
   marked `write: true` fails instead of running. The file is never
   created: a path that doesn't exist is an error.
8. **A MySQL/MariaDB session is read-only unless
   `allow_write_operations: true`.** It is set `READ ONLY` when it
   opens, so the server refuses writes, DDL and temporary tables alike,
   and a named query that writes without being marked `write: true`
   fails instead of running. That is a session setting, so SQL that
   switches it back would get past it: the guard is against a
   mislabelled query, and the SQL itself stays yours to review. PyMySQL
   sends one statement per call, so a query can't chain a second one
   with `;`. Each statement commits on its own, so a failed one never
   holds locks on the cached connection.
9. **Access opens in read-only mode by default.** The dialect requests
   ODBC `SQL_MODE_READ_ONLY` and sets the Microsoft Access driver's
   `READONLY=TRUE` option. Microsoft's Access driver documentation says
   `SQL_MODE_READ_ONLY` alone does not prevent updates, so enforce file
   permissions (and the driver's file read-only setting) when writes must
   be impossible. `allow_write_operations: true` opts into a writable
   connection. Keep DSNs and credentials in the environment variable named
   by `dsn_env`; pyodbc and the Microsoft Access ODBC driver are optional,
   and the Microsoft driver is primarily available on Windows.

What it does *not* do yet: no column-level data masking (if a column
is allowlisted, its values are returned as-is), no query timeout
enforcement beyond the driver's own connect timeout, and the
SQL Server / Oracle dialects have less real-world testing than
Postgres (see `src/legacy2mcp/adapters/db_dialects.py`) -- review the
generated `inspect` output against your actual schema before trusting
it in production.

## Cassandra / ScyllaDB adapter

1. **No arbitrary CQL from the LLM, ever.** One `select_<table>` tool per allowlisted
   table. The statement text is assembled from identifiers read out of
   `system_schema`, and it is executed as a prepared statement, so the model
   contributes bound values only -- never CQL text, a table name or a column name.
2. **The whole partition key is required.** A read that leaves out a partition-key
   column would need `ALLOW FILTERING` and a cluster-wide scan, so the tool's JSON
   Schema rejects it before the adapter runs anything. The optional range is limited to
   the first clustering column, the one shape CQL always accepts.
3. **Read-only.** The adapter generates no write tools. `allow_write_operations` is
   accepted for config consistency and has no effect: nothing in this adapter can
   change state.
4. **The password never lives in the config file.** `username` may sit in YAML; the
   password is read from the environment variable named in `password_env`, handed to
   the driver's auth provider, and never logged.
5. **Row counts are capped** by `max_rows`, as the statement's `LIMIT` and again in the
   adapter after the rows come back.

What it does not do yet: no column-level data masking (an allowlisted column is
returned as-is), no pagination state between calls, and no write support at all.

## Queue adapter (RabbitMQ)

1. **The LLM never names a queue.** Each queue listed under `queues:`
   gets fixed `peek_<queue>` / `publish_<queue>` tools, and no tool takes
   a queue, exchange or routing key as an argument, so a queue that isn't
   in config can't be reached. Tool inputs use `additionalProperties:
   false`.
2. **Publishing is a write.** A publish tool only exists when the
   adapter sets `allow_write_operations: true`, and only for queues with
   `direction: write` or `both`. The body is the tool's arguments as one
   JSON object, checked against the queue's `fields` and capped at
   `max_body_bytes`. It goes through the default exchange with the queue
   name as the routing key, using publisher confirms and `mandatory`, so
   a message for a queue that doesn't exist on the broker is reported as
   an error rather than dropped. The adapter never declares (creates) a
   queue.
3. **Peek doesn't consume, but it isn't invisible.** A peek takes up to
   `max_messages` messages with `basic_get(auto_ack=False)` and then
   returns all of them with `basic_nack(multiple=True, requeue=True)`
   (closing the connection would requeue them too, if the call fails
   partway). The queue keeps the same messages in the same order, but:
   - while a peek runs (at most `timeout_seconds`), those messages are
     hidden from live consumers;
   - every peeked message is marked `redelivered`, which a consumer may
     read as "this may have been processed before";
   - on a quorum queue with a `delivery-limit`, a requeue can count as
     a delivery, so repeated peeks could dead-letter a message.

   The peek tool's own description says it requeues, sets `redelivered`
   and can count toward a `delivery-limit`, so the model and whoever
   reviews `tools/list` see it, not only readers of this page. Set
   `peek: false` on a queue where any of this matters: it keeps the
   publish tool (if any) and drops the peek tool. An adapter's
   `authorization` patterns can also hide peek tools
   (`denied_tool_patterns: ["peek_*"]`).
   Consuming for real (acking a message off the queue) is not offered.
4. **Every call is bounded.** It opens its own connection, does one
   operation, and closes it. Connect, socket and peek time are limited
   by `timeout_seconds`; there are no background consumers.
5. **The broker URL never lives in the config file.** It's read from the
   environment variable named in `url_env` when a call is made, and error
   messages name that variable, never the URL (which carries the
   password).

What it does *not* do yet: named exchanges, message
properties beyond `content_type`, `message_id` and persistence, and TLS
options beyond what an `amqps://` URL gives pika by default. IBM MQ, Kafka and
Amazon SQS are the other brokers the adapter speaks: see
[Queue adapter (IBM MQ)](#queue-adapter-ibm-mq),
[Queue adapter (Kafka)](#queue-adapter-kafka) and
[Queue adapter (Amazon SQS)](#queue-adapter-amazon-sqs).

## Queue adapter (IBM MQ)

The same `queue` adapter speaks MQI to IBM MQ through `pymqi`
(`broker: ibmmq`, `pip install "legacy2mcp[ibmmq]"`, plus IBM's MQ client
libraries). The rules have the same shape as the RabbitMQ ones:

1. **The model never names a queue or a queue manager.** Each queue listed
   under `queues:` gets fixed `browse_<queue>` / `put_<queue>` tools, and the
   queue manager, channel and listener come from config only, so no tool call
   can reach anything else. Tool inputs use `additionalProperties: false`.
2. **Putting is a write.** A put tool only exists when the adapter sets
   `allow_write_operations: true`, and only for queues with `direction: write`
   or `both`. The body is the tool's arguments as one JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`. It goes out with
   `MQPMO_NO_SYNCPOINT` and `MQFMT_STRING` at CCSID 1208 (UTF-8), so nothing is
   left in an uncommitted unit of work. The adapter never creates a queue or a
   queue manager.
3. **Browse neither consumes nor redelivers.** The read tool opens the queue
   with `MQOO_BROWSE` and reads with `MQGMO_BROWSE_FIRST` / `MQGMO_BROWSE_NEXT`.
   No `MQGET` removes a message, no `MQGMO_SYNCPOINT` is set so no unit of work
   starts, and no message is marked redelivered or has its backout count
   changed. The messages come back as a snapshot: a live consumer can still take
   one the instant after the browse reads it.
4. **Credentials come from the environment.** `user_env` and `password_env`
   name the variables; the values are read when a call is made and never appear
   in config, logs or error messages. An error names the queue manager, the
   listener and the channel, never the password.
5. **TLS is per channel, not a URL.** `ssl_cipher_spec` sets the channel's
   `SSLCIPH` on the MQCD; `ssl_key_repository_env` names the environment
   variable holding the client key repository directory. The key repository's
   own password, if it has one, stays MQ's to hold (its stash file or
   `mqclient.ini`), not this adapter's. Certificate subject checking (`SSLPEER`)
   is not exposed yet: the client validates the queue manager's certificate
   against the key repository and nothing more.
6. **Every call is bounded and closes what it opened.** One connection, one
   operation, then the queue is closed and the connection disconnected, in a
   worker thread so the event loop is never blocked. The first browse of a call
   waits at most `timeout_seconds`; the TCP connect timeout is the MQ client's
   own (`mqclient.ini`), not this adapter's.
7. **Bodies are decoded as UTF-8.** The adapter does not ask for
   `MQGMO_CONVERT`, so a message another application put in a different CCSID
   comes back with replacement characters rather than being converted. Put JSON
   as UTF-8 (which this adapter does) and this doesn't arise. Consuming for real
   (a destructive get) is not offered.

## Queue adapter (Kafka)

The same `queue` adapter reads and writes Kafka topics through
`confluent-kafka` (`broker: kafka`, `pip install "legacy2mcp[kafka]"`). Each
queue `name` is a topic. The rules have the same shape as the RabbitMQ ones:

1. **The model never names a topic.** Each topic listed under `queues:` gets
   fixed `peek_<topic>` / `publish_<topic>` tools, and the brokers come from
   config only, so no tool call can reach anything else. Tool inputs use
   `additionalProperties: false`.
2. **Publishing is a write.** A publish tool only exists when the adapter sets
   `allow_write_operations: true`, and only for topics with `direction: write`
   or `both`. The body is the tool's arguments as one JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`. It is sent with
   `acks=all` and waits at most `timeout_seconds` for the acknowledgement; a
   delivery error or a timeout is an error, and on a timeout the unsent message
   is purged so it doesn't go out after the call returns. The adapter checks the
   topic exists first and sets `allow.auto.create.topics=false`, so it never
   creates a topic.
3. **Peek commits nothing and moves no consumer group.** The peek consumer gets
   a fresh random `group.id` (`legacy2mcp-peek-<random>`), with auto commit and
   offset storing off. It never calls `subscribe`, so it never joins a group and
   no rebalance happens; it is `assign`ed each partition at
   `max(low, high - max_messages)` and never calls `commit`. No group offsets are
   stored, so real consumer groups keep their positions and their lag. A peek
   removes nothing: Kafka messages stay until retention deletes them.
4. **Every call is bounded.** It creates one client, does one operation, and
   closes it, in a worker thread. Metadata, watermark reads and polling share
   one `timeout_seconds` deadline, and a peek stops at the high watermarks it
   read at the start, so a busy topic can't keep it reading.
5. **Bootstrap servers and SASL secrets come from the environment.** `url_env`
   names the variable holding the bootstrap servers; with a `SASL_*`
   `security_protocol`, `user_env` and `password_env` name the variables
   holding the user and password. The values are read when a call is made and
   never appear in config. Error messages name the variable and the Kafka error
   code, never the servers or the password, and librdkafka's own log lines go to
   the `legacy2mcp.queue` logger at debug level with the bootstrap servers
   replaced by `<bootstrap>`, not to stderr.

What it does not do yet: keys or headers on a publish, a chosen partition,
OAUTHBEARER or GSSAPI (Kerberos) login, custom CA or client certificate paths
for `SSL` (librdkafka's defaults apply), and consuming for real (a committing
consumer group).

## Queue adapter (Amazon SQS)

The same `queue` adapter reads and writes Amazon SQS through `boto3`
(`broker: sqs`, `pip install "legacy2mcp[queue-sqs]"`). Each queue `name` is an
allowlisted SQS queue with its own `url`. The rules have the same shape as the
RabbitMQ ones:

1. **Queue URLs are allowlisted in config.** Each queue entry carries its
   `url` (`https://`; `http://` only for localhost), required and without
   embedded credentials, query or fragment. `ListQueues` is never called, and
   no tool takes a queue name or URL, so no call can reach a queue that isn't
   listed. Tool inputs use `additionalProperties: false`.
2. **`depth_<queue>` only reads counts.** It calls `GetQueueAttributes` for
   the approximate visible, in-flight and delayed counts; no message is read
   or removed, and the result is marked `"approximate": true`.
3. **Peek doesn't delete, but SQS still counts the receive.** A peek calls
   `ReceiveMessage` with `VisibilityTimeout=0` and never calls
   `DeleteMessage`, so messages return to the queue immediately. However, SQS
   counts every receive toward a redrive policy's `maxReceiveCount`, so
   peeking a queue with a redrive policy can eventually move messages to its
   dead-letter queue. Such a queue refuses peeks unless its config sets
   `allow_redrive_peek: true`; the tool's description says so too, and
   `peek: false` drops the tool entirely. `ReceiveMessage` returns at most 10
   messages, so `max_messages` is capped at 10. Message bodies are decoded as
   UTF-8, cut at `max_body_bytes` and flagged `body_truncated`; message
   attributes come back in `headers`, and a message already received before
   comes back marked `redelivered`.
4. **Publishing is the same write opt-in.** `publish_<queue>` exists only when
   `allow_write_operations: true` and the queue's direction is `write` or
   `both`. The body is the tool's arguments as one UTF-8 JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`, sent with
   `SendMessage`.
5. **Credentials never live in the config file.** `region` and optional
   credential env var names (`access_key_id_env`, `secret_access_key_env`,
   `session_token_env`) are config; the values come from the standard AWS
   chain or those env vars at call time, and error messages name the variable
   or AWS error code, never a credential value. `boto3` is imported lazily from
   the optional `queue-sqs` extra.
6. **Every call is bounded.** One client per call, with connect/read timeouts
   from `timeout_seconds` and no retries beyond one attempt. Consuming for
   real (deleting a message off the queue) is not offered.

## JMS adapter

The `jms` adapter reaches ActiveMQ and Artemis over STOMP. The model never
supplies a queue or topic name: each destination in config gets fixed
`browse_<name>` / `send_<name>` tools.

1. **Allowlisted destinations only.** A destination name cannot come from a
   tool argument, and tool inputs use `additionalProperties: false`. The
   adapter builds `/queue/<name>` or `/topic/<name>` from config.
2. **Sending is a write.** A send tool exists only when
   `allow_write_operations: true` and the destination has `direction: write`
   or `both`. Bodies are one JSON object checked against the destination's
   `fields` and capped at `max_body_bytes`.
3. **Browsing requeues.** `browse_` subscribes with `ack: client`, collects
   up to `max_messages`, and disconnects without acknowledging. The broker
   requeues unacknowledged messages, which can mark them `redelivered` and
   count toward a delivery limit. The browse tool description says this; set
   `browse: false` to drop the tool. Browsing topics is not offered because a
   plain topic subscription only sees messages published after subscribing.
4. **Bounded calls.** Each call opens its own STOMP connection, performs one
   operation, and closes it. The connect handshake, browse wait, and send
   receipt wait are each bounded by `timeout_seconds`; there are no
   background consumers. A send reports success only after the broker's
   `RECEIPT`, and surfaces a broker `ERROR` as `AdapterError`.
5. **Credentials stay in the environment.** The STOMP URL, including any
   username and password, is read from the variable named by `url_env` at
   call time. Error messages name the variable and host, never the URL or
   password. `stomp.py` is imported lazily and only installed with the `jms`
   extra.

## MQTT adapter

The `mqtt` adapter reads telemetry from an MQTT 3.1.1 broker through
paho-mqtt. The model never supplies a topic: each topic in config gets fixed
`latest_<name>` / `publish_<name>` tools.

1. **Allowlisted topics only.** A topic cannot come from a tool argument, and
   tool inputs use `additionalProperties: false`. Unknown config keys are an
   error, so a typo can't silently change what is exposed.
2. **No wildcard subscription by accident.** A topic containing `+` or `#` is
   rejected unless its entry sets `wildcard: true`, and the filter must be
   well formed. A wildcard topic can only be read, never published to.
3. **Publishing is a write, twice opted in.** Topics are `direction: read`
   unless they say otherwise, and a publish tool exists only for a `write` or
   `both` topic when the adapter also sets `allow_write_operations: true`. A
   control topic is therefore read-only by default. The payload is one JSON
   object checked against the topic's `fields` and capped at
   `max_payload_bytes`; with QoS 1 a publish succeeds only after `PUBACK`.
   `retain` is off unless the topic sets it.
4. **Reads hold nothing open.** Each call connects with a random client id
   and a clean session, subscribes to the one topic, collects up to
   `max_messages` messages or waits `wait_seconds` (at most 60), then
   disconnects. The broker keeps no session for the adapter and there are no
   background subscriptions. Reading does not change a retained value.
   Received payloads over `max_payload_bytes` are cut short and flagged.
5. **Credentials stay in the environment.** The broker URL, including any
   username and password, is read from the variable named by `url_env` at
   call time, and TLS CA, certificate and key paths from their own variables.
   Error messages name the variable and host, never the URL or password.
   paho-mqtt is imported lazily and only installed with the `mqtt` extra.

What it does *not* do yet: MQTT 5 properties, QoS 2, persistent sessions,
and WebSocket transport.

## Redis adapter

The `redis` adapter turns an allowlisted set of Redis keys into MCP tools. The
model never supplies a key name: a key's `key_pattern` placeholders are the only
arguments its tools accept, so `user:{id}:profile` can read `user:42:profile`
and nothing else.

- **Read-only by default.** `SET` and `DEL` exist only when the adapter has
  `allow_write_operations: true` *and* that key has `writes: true`; `set_` is
  only offered for `string` keys, `delete_` for any write-enabled key.
- **No escape hatches.** `KEYS`, `SCAN`, `EVAL`, `CONFIG` and `FLUSH*` are not
  implemented. Wildcards in a key pattern are rejected when the config loads,
  because they could only ever match a literal key name here.
- **Bounded reads.** A list or set read returns at most `max_items` (a key's own
  cap can only lower the adapter's), a hash read returns at most `max_items`
  fields, and every string, hash value, or list/set element is cut at
  `max_value_bytes` with `truncated: true`. `SMEMBERS` and `HGETALL` still read
  the whole set or hash server-side before the output is capped, so a very large
  set or hash costs Redis work; prefer `list` keys where that matters.
- **Secrets.** The URL comes from the environment variable named by `url_env`,
  never from the YAML, and connection errors never echo it.
- **Failures** surface as `AdapterError` with the Redis exception class name, not
  a stack trace, and every call is audit-logged by the server core like any other
  adapter's.

## HL7 v2 (MLLP) adapter

The `hl7` adapter sends allowlisted query messages to an MLLP endpoint and parses
what comes back. Everything it handles is protected health information (PHI).

1. **Read-only, and no way to send anything else.** Only the query message types
   QBP and QRY can be configured; ADT, ORM and every other type is rejected when
   the config loads. A query message asks for data and changes nothing on the
   receiving system. v1 has no write tool, so `allow_write_operations` is
   accepted but turns nothing on. A write would be a new tool behind that flag
   *and* its own allowlist entry.
2. **The model never writes message text.** Each query is a fixed template from
   config. The model supplies parameter values only, one per field, and a value
   containing an HL7 separator (`| ^ ~ \ &`) or a control character (including
   the segment terminator and the MLLP framing bytes) is refused, so a value
   cannot add a field, segment or second message. The adapter checks this again
   where the message is built, after the schema check, and a parameter's
   `pattern` must match the whole value.
3. **The endpoint is the one in config.** Each call opens one connection to
   `host:port`, sends one message, reads one reply and closes. The reply must
   carry an MSA segment accepting the query (`AA` or `CA`) with this query's
   control id in MSA-2, so a reply without one, or to another message, is
   refused rather than returned. The time for the whole exchange
   (`timeout_seconds`) and the reply size (`max_response_bytes`) are bounded, and
   segments returned are capped by `max_segments`. MLLP has no login, so there is
   no credential to hold.
4. **Encryption is opt-in, and its absence is loud.** MLLP is plaintext. With
   `tls: true` the server's certificate and host name are verified before the query
   is sent, and there is no setting to skip that. The paths of a private CA bundle
   and of a client certificate and key come from environment variables. Without
   TLS, `inspect` and `run` warn that patient data travels unencrypted: keep such a
   link on a trusted network.
5. **Masked fields, and everything else is visible.** The social security number
   fields (`PID-19`, `NK1-37`, `GT1-12`, `IN2-2`) are returned as `[masked]` unless
   `mask_ssn: false`, and `mask_fields` adds paths such as `PID-11`. **Every field
   that is not masked is visible to the AI client**, and to the model and whatever
   that client keeps: name, date of birth, address and results included, by default.
   Masking goes by segment and field number, so text in which those cannot be
   trusted is refused: line feeds mixed with carriage-return segment ends, or a
   line that starts with neither a standard segment name nor a `Z` one, or an
   `ADD` segment, which continues the one before it. That
   catches most stray line breaks inside a segment, but not one where the rest of
   the line happens to start with a valid segment name (or a `Z` word such as
   `ZIP`).
   It does not search values: a social security number sent somewhere
   else, such as an `SS` identifier in `PID-3`, free text in `NTE-3`, or a query
   parameter the reply repeats in `QPD`, is not recognised, so mask those fields
   if your system does that.
6. **Audit log.** The server logs each call's tool, identity, time and outcome.
   By default (`redact_audit_arguments: true`) the argument *names* are logged and
   the *values* are replaced with `[redacted]`: patient identifiers in a query,
   and the whole message given to `parse_message`. Only a valid
   `limit` is logged as-is. The call is logged before the schema check rejects it,
   so a `limit` that is not one is redacted, and arguments the tool does not
   declare are only counted, under `[undeclared]`. A schema-validation failure is
   logged without the message text, which would quote the value. Error messages
   never contain message content. With `redact_audit_arguments: false` the
   values are logged as-is, like any other adapter.
7. **What is not covered.** The audit log is still an unencrypted local file, so
   keep it access-controlled. The tests use a fake MLLP endpoint: no real HL7
   engine (Mirth, Rhapsody, Cloverleaf or any other) has been tested, so try it
   against a test system of your own first. Replies must be
   valid UTF-8: anything else fails with an error rather than being returned with
   altered text, so an endpoint using another character set in MSH-18 is not
   supported. Query messages go out as UTF-8 with MSH-18 left empty, which a
   receiver may read as ASCII: give a parameter a `pattern` such as
   `[A-Za-z0-9 -]+` when the endpoint expects plain ASCII. An encrypted client
   key is not supported.

## GraphQL adapter

1. **The LLM never sends query text.** Each operation under `operations:`
   stores its whole GraphQL document in config. A tool call supplies only
   values for the variables that document declares, checked against a
   schema built from its variable definitions (`additionalProperties:
   false`), so a model can't add fields, run introspection, or reach an
   operation that isn't in config.
2. **The document is parsed, not pattern-matched.** graphql-core parses
   each document once when the config is loaded. The operation type
   decides read vs write: a `mutation` is a write even if nothing in the
   config says so, and a `subscription` is rejected. A document with more
   than one operation must name the one to run in `operation_name`, and
   only that operation and the document's fragments are sent: anything
   else stored beside it, such as a mutation, never reaches the server,
   whether or not the server honours `operationName`. Unknown config keys
   are an error, so a typo or a `write:` flag can't be silently ignored.
3. **Mutations are hidden by default.** A mutation's tool only exists with
   `allow_write_operations: true` on the adapter.
4. **No free-form inputs.** Variables map from GraphQL's built-in scalars
   (`Int` keeps its 32-bit range) and lists of them. A custom scalar must
   be mapped to a JSON type under `scalars:`; an input object or enum
   variable fails config validation rather than becoming an unchecked
   `object`.
5. **Any GraphQL error fails the call.** A response with an `errors` array
   is an error even when it also carries partial `data`, so a half-answer
   is never returned as a success. Error text is cut to the first few
   messages.
6. **Secrets stay in the environment.** `auth` is the REST adapter's block
   (`basic` with `password_env`, `bearer` with `token_env`).

What it does *not* do yet: input-object and enum variables, OAuth2,
`init --graphql-url` (drafting operations from introspection), and
subscriptions.

## MongoDB adapter

1. **The LLM never sends a query document.** Each collection under
   `collections:` becomes one fixed `find_<collection>` tool. Its arguments
   are the fields marked `filter: equality` (one scalar each) and
   `filter: range` (`<name>_gte` / `<name>_lte`), plus `limit`, with
   `additionalProperties: false`. The adapter builds the filter itself and
   picks the operator (`$eq` by value, `$gte`, `$lte`); there is no way to
   pass `$where`, `$expr`, `$function`, an aggregation pipeline or any
   other operator.
2. **Operator injection is refused twice.** The schema only admits scalar
   types, and the adapter checks again before querying: a dict or list
   value (such as `{"$ne": null}`) or a `$`-prefixed key is an error, never
   part of a query. Field names in config are plain top-level identifiers
   (no `$`, no dotted paths), and unknown config keys are an error.
3. **Only allowlisted fields come back.** The projection is always the
   field allowlist (`_id` is excluded unless listed), and each returned
   document is filtered against it again, so a field missing from config
   is never returned, even if the server ignored the projection.
4. **Every query is bounded.** `limit` is capped at the collection's
   `max_rows` in the adapter as well as in the schema, and each query
   carries `max_time_ms` from `timeout_seconds`, which also bounds
   connect and server selection.
5. **Read-only.** There are no insert, update or delete tools in this
   release; `allow_write_operations` is reserved for a later,
   allowlisted write path. `system.*` collections can't be listed.
6. **The connection string never lives in the config file.** It's read
   from the environment variable named in `dsn_env` on the first call.
   Error messages name that variable and the driver's error type, never
   the URI or the driver's message, which can carry credentials.

What it does *not* do yet: writes, nested (dotted) fields, `$in` / list
filters, sorting, and drafting the field list from sampled documents at
`init`.

## gRPC adapter

1. **Only listed methods can become tools.** Each entry under `operations:`
   names a service and a method. An empty list exposes no tools. Without a
   `descriptor_set`, discovery calls the server's reflection service to look up
   listed methods. Every listed method must exist and be unary at startup,
   even if the write gate hides it.
2. **Writes are hidden by default.** A method whose name doesn't start with a
   read verb as a whole word (`Get`, `List`, `Read`, `Fetch`, `Find`,
   `Search`, `Describe`) is a write, and its tool exists only with
   `allow_write_operations: true`. A hidden write is never registered, so it
   can't be called through the server or by calling the adapter directly.
   `write: true` forces a read-named method like `GetAndResetBalance` to be a
   write.
3. **`read_only: true` bypasses the write gate.** It is a human assertion that
   a method changes nothing, and the adapter can't check it. Review a
   `read_only` entry the way you'd review enabling a write: the method is
   exposed even with `allow_write_operations: false`. A warning is logged when
   the method's name looks like a write.
4. **Arguments are checked against the real message type.** The input schema
   is built from the method's request descriptor, with every object closed by
   `additionalProperties: false`, at most one member per `oneof`, typed map keys
   and bounded integers. For exposed methods, recursive messages, groups and
   well-known types other than `google.protobuf.Empty` in the request cause
   startup to fail. Hidden writes skip request schema generation.
   Types are loaded into a descriptor pool of the adapter's own, so one
   adapter's types can't affect another's.
5. **TLS by default; a token needs TLS.** The channel uses TLS verified
   against the system roots or `ca_bundle_env`. Plaintext needs
   `insecure: true` and logs a warning at startup. `token_env` with
   `insecure: true` is a config error, so a bearer token is never sent in the
   clear. The token and CA bundle are read from the environment at startup;
   an error names the variable, never its value or the file's path.
6. **Every call is bounded and sent once.** Each call has a deadline of
   `timeout_seconds`, and server reflection has one deadline for all of its
   requests. Responses and reflection answers over `max_response_bytes` are
   refused. Retries are off at the channel level, so neither the adapter nor
   a service config sent by the server can repeat a write.
7. **Backend error details are never returned or logged.** A gRPC status
   error gives a fixed message with the status code name, such as
   `banking_GetAccount: backend returned PERMISSION_DENIED.`. Local conversion
   failures have no gRPC status code. The server's status details,
   `debug_error_string`, the peer address, metadata, and
   protobuf conversion errors are not put in the error, the audit log or the
   application log at any level, and the original exception isn't chained.
   `RESOURCE_EXHAUSTED` names no cause, since it can come from the server's
   own quota or from `max_response_bytes`. Under server reflection, error
   messages don't echo type or field names from the server.
8. **Arguments are audit-logged before they are validated.** As with every
   adapter, the call's arguments are written to the audit log before schema
   validation. If a request message carries sensitive business fields
   (account numbers, personal data), review the audit log's handling
   separately; the adapter doesn't redact fields.
9. **Authorization is the server's job.** `adapters[].authorization` patterns
   are applied by the server's dispatch to the tools the adapter returns.
   They can only narrow what the write gate exposes; the adapter itself does
   no per-caller checks.

What it does *not* do yet: streaming RPCs, mutual TLS, servers that offer
only `grpc.reflection.v1` (use `descriptor_set`), and `init --grpc-target`.

## SAP RFC / BAPI adapter

1. **Only explicitly named function modules are reachable.** Every tool is
   bound to one `functions[].name` entry. There is no generic tool that takes
   an RFC name. A defense-in-depth blocklist refuses known arbitrary-code,
   OS-command, generic-table-read, and transaction-helper functions even when
   configured. That list is only a backstop: you still have to review every
   function in the allowlist and confirm that it is safe for agent use.
2. **The first release is read only.** Every function must declare `write`
   explicitly. A `write: true` entry is accepted but never exposed, even if
   `allow_write_operations: true`. Commit and rollback support is deferred
   until it can be tested against a live SAP system. The adapter never calls
   `BAPI_TRANSACTION_COMMIT`, so uncommitted changes from a mislabeled BAPI
   are discarded when its per-call connection closes. A custom function
   module that runs `COMMIT WORK` internally can still persist changes, so
   `write: false` remains a promise made by the config author, not something
   the adapter can verify.
3. **Schemas come from SAP metadata.** Import, changing, export, structure,
   and table metadata is turned into closed JSON schemas. Namespaced SAP
   names are made MCP safe, and config is rejected when two names would
   collide after that mapping.
4. **Connections are isolated.** Discovery and each call use a fresh PyRFC
   connection and close it afterward. Tool calls pass `timeout_seconds` to
   the RFC call timeout. A connection is never shared across concurrent
   calls.
5. **Credentials stay out of YAML and errors.** User, password, client,
   application host, and system number come from environment variables named
   in config. Backend exceptions become clean `AdapterError` messages without
   connection details.
6. **BAPI return errors are failures.** A read BAPI that reports `A`, `E`, or
   `X` in `RETURN` raises `AdapterError`. Warning, information, and success
   messages remain in the result.

The adapter has not yet been tested against a live SAP system. Its fixtures
are hand written from the function metadata shapes documented by SAP's
archived PyRFC project. PyRFC is archived and the NW RFC SDK must be installed
separately by the user; review the dependency and generated schemas before
using this adapter in production.

## REST adapter + `legacy2mcp init`

1. **There is no live schema for a plain REST API** the way there is a
   WSDL or a database catalog -- the `rest` adapter trusts its config's
   endpoint list, method, path, and param shapes as-is. Nothing about a
   hand-written or `legacy2mcp init`-generated `config.yaml` is verified
   against the real backend until you actually call it.
2. **`legacy2mcp init`'s read/write classification is a heuristic, not
   semantic analysis**, same caveat as the SOAP adapter's write-verb
   check: it defaults to "non-`GET` is a write", optionally refined by an
   LLM's best guess from the route name/path/params. A `GET` endpoint
   that mutates state, or a `POST` that's actually a search, would not be
   caught. Review every `write:` flag in the generated file -- it only
   ever controls what *could* be exposed; `allow_write_operations` always
   generates as `false`.
3. **Parameter types the scanner couldn't confidently infer default to
   `string`** and are left as a `# TODO` in the generated file, not
   silently guessed as something more specific.
4. **The LLM step, when enabled, sends only the already-detected
   endpoint names/paths/params it flagged as ambiguous** to the
   configured OpenAI-compatible API -- never a dump of the repo's
   source. It's still a third-party API call; use `--scan-only` if that
   repo's structure itself shouldn't leave your machine.
5. **The LLM API key and any GitHub token are read from an environment
   variable name, or typed at a hidden interactive prompt** -- never as
   a plain CLI argument, and never written to the generated config or
   to disk.
6. **`legacy2mcp init` clones the target repo and parses it with `ast`
   only** -- it never executes any code from the scanned repo.

## `legacy2mcp discover`

1. **No raw sampled or curated value is ever written into a contract.**
   A Postman collection's saved bearer token, a HAR capture's
   `Authorization`/`Cookie` header values, any other field value read from
   a real request/response -- none of it is persisted. Only *inferred*
   shape (type, required-ness, location) is kept, plus a note when auth was
   detected (e.g. "source declared bearer auth -- configure
   RestAdapterSettings.auth yourself"), never the credential itself.
2. **The one deliberate exception is `enum`**, and it's narrowly gated
   (`src/legacy2mcp/discovery/redact.py::enum_eligible`): a field's observed
   values are only ever recorded as an enum if its name doesn't match a
   sensitive-name pattern (`password`, `secret`, `token`, `api_key`,
   `ssn`, `credit_card`, ...) **and** there were few enough distinct values
   to plausibly be a real closed set (≤10). For `--har-file` specifically,
   there's an additional minimum-sample gate (`_MIN_SAMPLES_FOR_ENUM` in
   `discovery/har.py`) -- with only 1-2 sampled requests, *every* field
   trivially has "few distinct values", which doesn't mean anything; a
   candidate enum is only considered once enough samples have actually
   repeated a small set of values.
3. **`--har-file` never reads header values at all**, only header *names*
   (to produce the auth note) -- so there's no redaction-correctness
   dependency on legacy2mcp's own sensitive-header list catching every
   possible secret-carrying header name; the value is simply never looked
   at in the first place.
4. **Every HAR-derived operation is unconditionally `confidence="low"` and
   `needs_review=True`**, regardless of how confident any individual
   heuristic feels -- it's inferred from whatever traffic happened to be
   sampled, never treated as a declared contract.
5. **Stored-procedure introspection connects to the live database** the
   same way the `db` adapter does (driver imported lazily, DSN read from
   an environment variable named by `--db-dsn-env`, never written to
   disk) -- but only to read the procedure/function catalog; no procedure
   is ever invoked by `discover`.
6. **`--webpage-url` crawls same-site pages only, bounded, and never
   executes anything.** Starting from the URL you give it, it follows
   `<a href>` links found in each page's static HTML, up to `--max-pages`
   (default 25) and `--max-depth` (default 2) -- both bounds exist
   specifically so this stays a small, deliberate crawl and never an
   open-ended one. A link is only ever followed if it resolves to the
   *same host* as the URL you gave (`www.`-prefix differences are treated
   as the same host; a different host entirely, including a form's own
   `action`, is never fetched) -- it cannot wander off to crawl a
   different site. No JavaScript is executed on any page, and no `<form>`
   it finds is ever submitted. A hidden input's *value* is never
   persisted (it may be a per-request token such as CSRF, which a static
   scan can't resolve anyway) -- only its field name, flagged
   `needs_review`. A page with no form becomes a read-only "get this
   page" operation whose only output is that page's extracted text (see
   `legacy2mcp/htmltext.py`) -- never anything beyond what the page's own
   static HTML already made public. Like `--rest-url`'s OpenAPI probe,
   this does fetch URLs you point it at, so the same caution that applies
   to pointing `legacy2mcp` at any live endpoint applies here too -- only
   point it at a site you're authorized to crawl.
7. **`--html-file` reads one local file and makes no network request.** It
   runs the same extraction as `--webpage-url` on a page you saved, with
   the same rules: nothing is executed or submitted, and a hidden input's
   value is never persisted, only its name. Links in the file are not
   followed. The page's URL isn't known, so nothing is inferred from the
   file's location: relative form actions resolve against `/` (never a
   `file://` URL or the local path), `base_url` stays
   `REPLACE_ME_BASE_URL`, and the contract's `source_label` is the file
   path you passed. A page saved while you were signed in can contain
   personal data or a session-bound value in its text; the content
   preview note on a form-less page quotes up to 160 characters of it, so
   review the contract before sharing it.

What it does *not* do yet: path-templating for `--har-file` and
`--webpage-url` is a simple per-entry heuristic (numeric/UUID-shaped
segments become a path param) with no cross-sample agreement -- two
genuinely different endpoints that happen to template to the same path
get merged into one operation; review the result. `--webpage-url` also
can't see a form that client-side JavaScript builds or modifies after
load -- only what's in the page's static HTML.

## What v0.1 actually does

1. **Every tool call is validated against a JSON Schema before it
   reaches the SOAP endpoint.** The schema is derived from the WSDL's
   own XSD types (see `src/legacy2mcp/schema/xsd_to_jsonschema.py`),
   so an LLM can't send a string where the WSDL declares an integer,
   can't omit a required field, and (schemas are generated with
   `additionalProperties: false`) can't smuggle in extra fields the
   operation doesn't expect.
2. **Write-like operations are excluded by default.** Operation names
   are checked against a list of write-suggesting verb prefixes
   (`Create`, `Update`, `Delete`, `Cancel`, `Submit`, `Void`, `Pay`,
   ...) at discovery time. An adapter only exposes those tools if you
   set `allow_write_operations: true` on it explicitly. This is a
   heuristic, not a guarantee -- see "What this does NOT do" below.
3. **Every call is audit-logged.** Tool name, arguments, identity (the
   caller's role when `authorization` sets one, else `"unknown"`),
   timestamp, and success/failure are written as one JSON
   line per event to the path in `security.audit.path`. Good enough to
   answer "who called what, with what arguments, and did it succeed"
   during an incident review.
4. **Credentials never live in the config file.** Basic auth passwords
   are read from an environment variable named in `password_env`, and OAuth2
   credentials are read from `auth.json` (or `client_secret_env`), never written into YAML.
   Since `auth.json` contains plaintext secrets, always add it to `.gitignore`.
5. **SOAP faults don't leak raw stack traces to the caller.** They're
   caught and re-raised as a plain error message.
6. **Mutual TLS protects the WSDL fetch and calls.** The same Requests
   session downloads the WSDL and invokes operations. It presents the client
   certificate and key named by environment variables, and verifies the
   server certificate against `ca_bundle_env` or the system trust store. The
   private key must be unencrypted because Requests cannot load a
   password-protected key; protect it with filesystem permissions or decrypt
   it only into a protected runtime secret.
7. **UsernameToken is message authentication, not encryption.** Its password
   comes from an environment variable and is never a tool argument or audit
   field. `digest: false` sends PasswordText inside the TLS-protected SOAP
   envelope; `digest: true` sends Zeep's digest, nonce, and timestamp. Neither
   mode signs or encrypts the SOAP body. Confidentiality comes from TLS.
8. **XML Signature uses separate client and service certificates.** The
   adapter signs the outgoing Body and a fresh Timestamp with the client key
   and RSA-SHA256/SHA-256. When response verification is enabled, the service
   certificate in `response_cert_env` is required and is the only trust anchor
   for the response signature. A response signed with the client key is
   rejected. Verification requires the signature to cover the exact unique
   SOAP Body consumed by Zeep and permits only RSA-SHA256, SHA-256 digests,
   and exclusive canonicalization. This is direct certificate pinning, not
   X.509 chain or revocation validation. The signing key and certificate are
   cryptographically matched while the client is built, so a wrong key
   password or mismatched pair fails during inspection instead of on the
   first call. The UsernameToken is not signed in this slice.
9. **Response verification fails closed by default.** Unsigned, changed, or
   incorrectly signed responses raise a clean adapter error. A service that
   never signs responses needs the explicit
   `verify_response_signature: false` compatibility setting; those responses
   are then not authenticated by WS-Security. Empty HTTP 201/202 responses are
   also rejected while verification is enabled because they carry no
   signature. An unsigned SOAP Fault is rejected but identified as
   unauthenticated with its bounded fault reason, rather than being mistaken
   for an authenticated service response.
10. **Signed response Timestamps are checked for freshness when present.** A
    Timestamp must be unique, signed, timezone-aware, and contain one
    `Created` and one `Expires`. Responses outside that interval are rejected
    with a 60 second clock skew allowance by default. Body-only signatures
    remain compatible; `require_response_timestamp: true` makes Timestamp
    presence mandatory when replay age enforcement is required for every
    response. If a Timestamp is present, it must be signed even when presence
    is optional; an unsigned Timestamp next to a signed Body is rejected.
11. **Signature is not encryption.** Signing authenticates the selected XML
    elements but does not hide the request or response. TLS still supplies
    confidentiality and verifies the HTTPS server identity. PasswordText is
    rejected for plain-HTTP WSDL and service URLs, including redirects that
    would downgrade HTTPS to HTTP. Non-SOAP WSDL bindings are hidden whenever
    WS-Security is configured because Zeep does not run WS-Security hooks for
    its HTTP bindings.

## The HTTP transport

Over stdio the only caller is the local process that started the server.
Over HTTP (`server.transport: http`) anything that can reach the port can
call the tools, so:

- **It listens on `127.0.0.1` by default.** On a loopback host the MCP
  SDK's DNS-rebinding protection is on: a request whose `Host` or
  `Origin` isn't local is refused (`421`), so a web page in the user's
  browser can't reach the server through a rebound domain name.
- **Beyond localhost, a bearer token is required.** A config with
  `transport: http`, a non-loopback `host` (such as `0.0.0.0`) and
  neither `server.token_env` nor `authorization.roles` fails to load,
  and `run` refuses to start if a token variable is unset. Tokens are
  read from those variables only, never written to the config. Every
  HTTP request must carry `Authorization: Bearer <token>`, compared in
  constant time against every accepted token; anything else gets `401`.
- **On localhost the token is optional**, the same trust as a stdio
  caller: `run` warns that any process on the machine can call the
  tools. Set `token_env` there too if other users share the machine.
- **A token names a role.** With `authorization.roles`, each role has its
  own token, and the audit log records which role made each call
  (`"http:reader"`). `server.token_env`'s token keeps working next to
  them and is logged as `"http:server.token_env"`; with no roles it is
  logged as `"unknown"`, as before. Serve it over TLS (a reverse proxy)
  when a token crosses a network.

## Tool authorization

An adapter's `authorization` block can hide some of its tools with
allow/deny glob patterns, for every caller or per role (see
[configuration](configuration.md#authorization)):

- **It only narrows.** Patterns are applied to the tools the adapter
  discovered, so the write gate (`allow_write_operations`), the
  operation filters and the DB/REST/SAP `write` flags stay the ceiling. A
  pattern can never expose a write tool that the gate hid.
- **Deny wins** over allow.
- **A hidden tool looks like a missing one.** It is left out of
  `tools/list` and `describe_capabilities`, and calling it answers
  `Unknown tool`, word for word the error for a tool that doesn't exist,
  so a caller can't learn it is there.
- **The caller's role picks its tools.** Over stdio the role is
  `authorization.stdio_role`, over HTTP the role whose token the request
  carried. It is resolved per request from that request, never from a
  global. An adapter's `authorization.roles` map gives each role its own
  patterns, which narrow the allow/deny patterns further: `["*"]` for a
  role never brings back a denied tool or a write the gate hid.
- **A role the map doesn't name is denied.** Once an adapter has a
  `roles` map, a role it doesn't list gets none of that adapter's tools,
  and so does a caller with no role, including one that sent
  `server.token_env`'s token. Adapters without a `roles` map serve every
  caller. A role or role pattern that matches nothing logs a warning at
  startup.

## What this does NOT do (yet)

- **No attribute-based rules or external principals.** A caller's
  access depends only on its role. Attribute-based rules, OAuth/JWT
  principals and per-role rate limits are [planned](roadmap.md). Over
  stdio, anything that can spawn the server has `stdio_role`; over HTTP,
  anything with a role's token has that role. Don't expose the server to
  untrusted callers.
- **The write-operation filter is a name heuristic, not semantic
  analysis.** A WSDL operation named `archiveRecord` or `purgeRecords`
  that deletes data does not start with a write verb, so
  `_looks_like_write()` does not catch it. The reverse also happens: a
  read-only `ConvertTemperature` starts with `convert` and is hidden
  until `allow_write_operations` is turned on. Review
  `include_operations` / `exclude_operations` explicitly for any adapter
  pointed at a system where a wrong call has real consequences -- don't
  rely on the heuristic alone.
- **No rate limiting.** A misbehaving or malicious caller can call a
  tool as fast as the underlying SOAP service allows.
- **No XML encryption.** WS-Security Signature authenticates the Body and
  Timestamp, but it does not encrypt either message. The UsernameToken itself
  is not included in the signed references in this slice.
- **No encryption at rest for the audit log.** It's a plain JSONL
  file; arguments (which may include business data) are logged as-is, except where
  an adapter marks them sensitive (the HL7 adapter redacts by default).
  Point `security.audit.path` somewhere with appropriate file
  permissions, and don't point it at a WSDL whose arguments contain
  secrets you don't want written to disk.

## Data flow and privacy

- **No telemetry.** legacy2mcp collects no usage data and phones home to nothing. Every network call it makes is one you configured it to make — verified by checking every outbound HTTP call site in the source before writing this sentence.
- **Adapter calls go exactly where you pointed them, nowhere else.** SOAP calls go to your `wsdl_url` for the WSDL and to the service address it declares or your configured `service_address` override, DB calls go to your `dsn_env` connection, REST calls go to your `base_url`, queue and JMS calls go to the broker in your `url_env`, and SAP calls go to the application host in the environment variable named by `ashost_env`.
- **Adapter calls go exactly where you pointed them, nowhere else.** SOAP calls go to your `wsdl_url` for the WSDL and to the service address it declares or your configured `service_address` override, DB calls go to your `dsn_env` connection, REST calls go to your `base_url`, RabbitMQ queue calls go to the broker in your `url_env`, IBM MQ queue calls go to the queue manager, channel and listener in your config, and SAP calls go to the application host in the environment variable named by `ashost_env`.
- **`legacy2mcp init`'s discovery calls are scoped to what you gave it.** The WSDL path only contacts the URL you passed. The REST path probes the usual OpenAPI/Swagger locations under that URL. `--webpage-url` crawls same-site pages from the URL you passed, bounded by `--max-pages` and `--max-depth`; `--html-file` reads the file you passed and makes no network call. `--db-dialect` connects to the DSN in the environment variable named by `--db-dsn-env` and reads only the system catalog (table and column names); it selects no rows, writes nothing, and records the variable's name, never the DSN. Both the REST and webpage paths follow HTTP redirects, so a server that redirects can send a request to another host. The GitHub/source-code path clones the repo you specify and parses it locally with `ast` — nothing from it is ever executed.
- **The optional LLM-assist step sends only already-detected, ambiguous fragments — never your repo.** It only runs on the GitHub/source-code path of `legacy2mcp init`, only if you provide an API key, and only sends the specific route names/paths/params the static scan already flagged as ambiguous, not a dump of your source. Skip it entirely with `--scan-only`.
- **`legacy2mcp discover` reads local files, except `--stored-procs` and `--webpage-url`.** Postman, OpenAPI, HAR, queue and `--html-file` sources never touch the network — they read a file you passed. `--stored-procs` connects to the DSN in the env var you named, the same way the `db` adapter does, only to read the procedure/function catalog. `--webpage-url` fetches the URL you passed and same-site pages linked from it, following HTTP redirects. No raw secret or sampled value is ever written into the resulting `contract.yaml` — see [docs/security.md](security.md).
- **Secrets never live in `config.yaml`.** Passwords, DSNs, broker URLs, MQ user names and passwords, key repository paths and API tokens are all referenced by environment-variable name (`password_env`, `dsn_env`, `url_env`, `token_env`, `user_env`, `ssl_key_repository_env`) and read at runtime — the YAML stays safe to commit.
- **The audit log stays local and is not encrypted at rest.** Every tool call is appended as one JSON line to `security.audit.path`. Arguments are logged as-is, except those a tool marks sensitive (the HL7 adapter does, by default; see [HL7 adapter](#hl7-v2-mllp-adapter)).

## Reporting a vulnerability

Report vulnerabilities privately, not in a public issue. Use the
[OWASP Vulnerability Disclosure Program](https://owasp.org/security) or GitHub
private vulnerability reporting on the
[security advisories page](https://github.com/OWASP/legacy2mcp/security/advisories/new).
See [SECURITY.md](../SECURITY.md) for details and other contacts.
