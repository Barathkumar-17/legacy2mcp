# Examples

Prefer to watch it instead of reading? [`../demo/legacy2mcp.gif`](../demo/legacy2mcp.gif)
is a terminal recording of `legacy2mcp init` against the REST demo below.

## SOAP / WSDL

| File | What it shows |
|------|---------------|
| [`soap/config.calculator.yaml`](soap/config.calculator.yaml) | Minimal config against the bundled demo Calculator service (localhost) |
| [`soap/config.calculator.docker.yaml`](soap/config.calculator.docker.yaml) | Same, but wired for `docker compose` service names |
| [`soap/config.template.yaml`](soap/config.template.yaml) | **Production-shaped template**: a legacy SOAP service with basic auth, mutual TLS, WS-Security UsernameToken and XML Signature, an explicit operation allowlist, and audit logging |
| [`soap/run_mock_calculator.py`](soap/run_mock_calculator.py) | Starts the in-process demo SOAP service on `http://127.0.0.1:8123/calculator` |
| [`soap/orders.wsdl`](soap/orders.wsdl) + [`soap/mock_orders_service.py`](soap/mock_orders_service.py) | Sample "Orders" service with read (`GetOrder`, `ListOrders`, `GetInventory`) and write (`CreateOrder`, `CancelOrder`) operations, for seeing the write-gate in action |
| [`soap/config.orders.yaml`](soap/config.orders.yaml) | Points at the local mock Orders service above |
| [`soap/config.orders.public-wsdl.yaml`](soap/config.orders.public-wsdl.yaml) | Points at `orders.wsdl` by its raw GitHub URL -- `inspect` with no cloning (can't call tools, since the WSDL's bound address is local) |

### Try the demo end to end (no external network)

```bash
pip install -e ".[dev]"

# terminal 1 - start the demo SOAP service
python examples/soap/run_mock_calculator.py

# terminal 2 - discover the tools generated from its WSDL
legacy2mcp inspect --config examples/soap/config.calculator.yaml
```

Or with Docker:

```bash
docker compose up demo-soap-service -d
docker compose run --rm legacy2mcp legacy2mcp inspect \
  --config examples/soap/config.calculator.docker.yaml
```

### Try the WSDL-by-URL variant (no cloning)

`inspect` only needs the WSDL itself, so you can point it at this repo's raw
GitHub URL instead of cloning. It can list tools but not call them, since
the WSDL's bound address is local:

```bash
curl -O https://raw.githubusercontent.com/OWASP/legacy2mcp/main/examples/soap/config.orders.public-wsdl.yaml
legacy2mcp inspect --config config.orders.public-wsdl.yaml
```

### Point it at your own WSDL

1. Copy `soap/config.template.yaml` to `config.yaml`.
2. Set `wsdl_url`, `auth`, and the operation allow/deny lists.
3. `export <YOUR_PASSWORD_ENV>=...`
4. `legacy2mcp inspect --config config.yaml` to review the generated tools.
5. `legacy2mcp run --config config.yaml` to start the MCP server, or wire it
   into an MCP client (see the root README).

## REST / JSON APIs

| File | What it shows |
|------|---------------|
| [`rest/config.template.yaml`](rest/config.template.yaml) | **Production-shaped template**: a REST API with bearer auth, an explicit endpoint allowlist, and audit logging |
| [`rest/config.petstore.yaml`](rest/config.petstore.yaml) | Zero-setup demo against the public Swagger Petstore -- no API key, nothing to run locally |

There's no live schema to introspect a plain REST API from the way there is
a WSDL or a DB catalog, so either write `rest/config.template.yaml` by hand,
or let `legacy2mcp init` generate a starting point. It asks what to point at
-- a WSDL URL, a REST API URL (tries OpenAPI/Swagger discovery against it),
a website with no API docs (`--webpage-url` crawls it), or a GitHub
repo/local path (scans Flask/FastAPI route decorators) -- either
interactively or via a flag:

```bash
legacy2mcp init --rest-url https://api.example.com --out config.yaml
# or: --wsdl-url ... / --webpage-url ... / --github-url ... --scan-only (skip AI assist)
# review config.yaml -- especially base_url, auth, and any TODOs it left
legacy2mcp inspect --config config.yaml
```

See [the CLI guide](../docs/cli.md#generate-a-config-automatically) for the
full `legacy2mcp init` flags.

## Queues (RabbitMQ)

| File | What it shows |
|------|---------------|
| [`queue/config.template.yaml`](queue/config.template.yaml) | **Production-shaped template**: RabbitMQ queues with read-only peek tools, publish tools kept off until `allow_write_operations: true`, and audit logging |

```bash
pip install "legacy2mcp[queue]"
docker run -d --rm -p 5672:5672 rabbitmq:3-alpine   # a local broker to try it on
export ORDERS_AMQP_URL=amqp://guest:guest@localhost:5672/
legacy2mcp inspect --config examples/queue/config.template.yaml
```

The adapter never creates a queue, so declare `order-events` on the broker
first (for example from the RabbitMQ management UI) before calling a tool.

## Queues and topics (JMS)

| File | What it shows |
|------|---------------|
| [`jms/config.template.yaml`](jms/config.template.yaml) | **Production-shaped template**: allowlisted JMS queues and topics over STOMP, read-only browse tools, send tools kept off until `allow_write_operations: true`, and audit logging |

```bash
pip install "legacy2mcp[jms]"
export ORDERS_JMS_URL=stomp://user:***@localhost:61613
legacy2mcp inspect --config examples/jms/config.template.yaml
```

The adapter does not create destinations; declare `order-events` and the
others on the broker first. Topics are send-only.

## Telemetry (MQTT)

| File | What it shows |
|------|---------------|
| [`mqtt/config.template.yaml`](mqtt/config.template.yaml) | **Production-shaped template**: allowlisted MQTT topics, read-only `latest_` tools for retained or recent values, a wildcard topic marked on purpose, a publish tool kept off until `allow_write_operations: true`, and audit logging |

```bash
pip install "legacy2mcp[mqtt]"
export PLANT_MQTT_URL=mqtt://user:***@localhost:1883
legacy2mcp inspect --config examples/mqtt/config.template.yaml
```

## Healthcare messages (HL7 v2)

| File | What it shows |
|------|---------------|
| [`hl7/config.template.yaml`](hl7/config.template.yaml) | **Production-shaped template**: allowlisted QBP and QRY queries over MLLP, masked patient fields, TLS files from environment variables, argument values kept out of the audit log, and audit logging |

```bash
pip install "legacy2mcp[hl7]"
legacy2mcp inspect --config examples/hl7/config.template.yaml
```

The adapter's tests use a fake endpoint, not a real HL7 engine.

## Queues (IBM MQ)

| File | What it shows |
|------|---------------|
| [`ibmmq/config.template.yaml`](ibmmq/config.template.yaml) | **Production-shaped template**: IBM MQ queues browsed without removing anything, put tools kept off until `allow_write_operations: true`, credentials from environment variables, and TLS through the channel's SSLCIPH |

```bash
pip install "legacy2mcp[ibmmq]"   # plus IBM's MQ client libraries
export MQ_USER=app MQ_PASSWORD=passw0rd
legacy2mcp inspect --config examples/ibmmq/config.template.yaml
```

The adapter never creates a queue or a queue manager, so define `ORDERS.IN`
on `QM1` first. For a local queue manager to try it against, IBM's developer
container publishes `QM1` with the `DEV.APP.SVRCONN` channel and an `app` user.

## Topics (Kafka)

| File | What it shows |
|------|---------------|
| [`kafka/config.template.yaml`](kafka/config.template.yaml) | **Production-shaped template**: Kafka topics peeked without committing anything, publish tools kept off until `allow_write_operations: true`, and bootstrap servers and SASL credentials from environment variables |

```bash
pip install "legacy2mcp[kafka]"
export ORDERS_KAFKA_BOOTSTRAP=localhost:9092 KAFKA_USER=svc-orders KAFKA_PASSWORD=...
legacy2mcp inspect --config examples/kafka/config.template.yaml
```

The adapter never creates a topic, so create `orders.events` on the cluster
first. A peek moves no consumer group, so it is safe on a topic that live
consumers read.

## Queues (Amazon SQS)

| File | What it shows |
|------|---------------|
| [`sqs/config.template.yaml`](sqs/config.template.yaml) | **Production-shaped template**: allowlisted SQS queue URLs with read-only `depth_`/`peek_` tools, publish tools kept off until `allow_write_operations: true`, a redrive-policy guard, and credentials from the AWS chain or named environment variables |

```bash
pip install "legacy2mcp[queue-sqs]"
export AWS_REGION=us-east-1
legacy2mcp inspect --config examples/sqs/config.template.yaml
```

The adapter never lists or creates queues: every queue needs its own `url` in
the config. A peek uses `VisibilityTimeout=0` and never deletes, but SQS still
counts the receive toward a redrive policy's `maxReceiveCount`, so a queue
with a redrive policy refuses peeks unless `allow_redrive_peek: true` is set.

## Key-value stores (Redis)

| File | What it shows |
|------|---------------|
| [`redis/config.template.yaml`](redis/config.template.yaml) | **Production-shaped template**: allowlisted key patterns with read-only `get_`/`ttl_` tools, write tools kept off until `allow_write_operations: true` and the key's own `writes: true`, and audit logging |

```bash
pip install "legacy2mcp[redis]"
docker run -d --rm -p 6379:6379 redis:7-alpine   # a local server to try it on
export APP_REDIS_URL=redis://localhost:6379/0
legacy2mcp inspect --config examples/redis/config.template.yaml
```

The adapter never scans for keys: only the patterns listed in the config are
reachable, and the model only ever fills their `{placeholders}`.

## gRPC

| File | What it shows |
|------|---------------|
| [`grpc/config.template.yaml`](grpc/config.template.yaml) | **Production-shaped template**: allowlisted unary RPCs over TLS with a bearer token from the environment, message types from server reflection or a descriptor set, a `read_only` and a `write` override, writes kept off until `allow_write_operations: true`, and audit logging |

Before running `inspect`, replace `banking.example.com:443` with your endpoint
and review the service names, methods and write overrides. By default,
`inspect` contacts the server's reflection service.

```bash
pip install "legacy2mcp[grpc]"
export BANKING_GRPC_TOKEN='...'
legacy2mcp inspect --config examples/grpc/config.template.yaml
```

Without server reflection on the backend, build a descriptor set with
`protoc --include_imports --descriptor_set_out=banking.protoset banking.proto`
and place `banking.protoset` beside the YAML file. Uncomment
`descriptor_set: ./banking.protoset` in the template. Streaming RPCs aren't supported.

## SAP RFC / BAPI

| File | What it shows |
|------|---------------|
| [`sap-rfc/config.template.yaml`](sap-rfc/config.template.yaml) | Read-only SAP connection settings, environment-based credentials, and an explicit BAPI allowlist |

The SAP adapter needs SAP's NW RFC SDK and a user-provided module exposing the
`pyrfc.Connection` API. It has not yet been tested against a live SAP system.
See [the configuration guide](../docs/configuration.md#sap-rfc--bapi) before
using the template.
