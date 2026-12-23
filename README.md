<!-- mcp-name: io.github.OWASP/legacy2mcp -->

<p align="center">
  <a href="https://owasp.org/projects/legacy2mcp">
    <img src="assets/banner-analyze.svg" alt="OWASP legacy2mcp: analyze a codebase, label every business flow by risk, and turn the approved flows into safe MCP tools" width="100%" />
  </a>
</p>

<div align="center">

# OWASP legacy2mcp

**Built for insurance and regulated enterprises: legacy2mcp helps insurers, third-party
administrators (TPAs), claims operations and compliance teams safely connect AI agents
to the policy, claims and payment systems they already run. It is read-only by default,
every call is audit-logged, and nothing writes until you allow it.**

**Understand any codebase, then turn the flows you approve into a safe MCP server.**<br/>
Python, JavaScript/TypeScript, Java, Kotlin, Scala, Elixir, Ruby, Perl, ColdFusion and Oracle PL/SQL.
Offline, no API key, nothing executed or uploaded.

<p>
  <a href="https://owasp.org/projects/legacy2mcp"><img src="https://img.shields.io/badge/level-incubator-2f80ed?style=for-the-badge" alt="Level: Incubator" /></a>
  <a href="https://owasp.org/projects/legacy2mcp"><img src="https://img.shields.io/badge/type-code-2f80ed?style=for-the-badge" alt="Type: Code" /></a>
  <a href="https://owasp.org/slack/invite"><img src="https://img.shields.io/badge/slack-%23project--legacy2mcp-2f80ed?style=for-the-badge" alt="Slack: #project-legacy2mcp" /></a>
  <a href="https://github.com/OWASP/legacy2mcp/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/OWASP/legacy2mcp/ci.yml?branch=main&label=build&style=for-the-badge" alt="Build status" /></a>
</p>

<p>
  <a href="https://github.com/OWASP/legacy2mcp/blob/main/LICENSE"><img src="https://img.shields.io/github/license/OWASP/legacy2mcp?color=2f80ed&style=for-the-badge" alt="License" /></a>
  <a href="https://github.com/OWASP/legacy2mcp/commits/main"><img src="https://img.shields.io/github/last-commit/OWASP/legacy2mcp?color=2f80ed&style=for-the-badge" alt="Last commit" /></a>
  <a href="https://github.com/OWASP/legacy2mcp/graphs/contributors"><img src="https://img.shields.io/github/contributors/OWASP/legacy2mcp?color=2f80ed&style=for-the-badge" alt="Contributors" /></a>
</p>

<p>
  <a href="https://github.com/OWASP/legacy2mcp/fork"><img src="https://img.shields.io/github/forks/OWASP/legacy2mcp?color=2f80ed&label=forks&style=for-the-badge" alt="Forks" /></a>
  <a href="https://github.com/OWASP/legacy2mcp/stargazers"><img src="https://img.shields.io/github/stars/OWASP/legacy2mcp?color=2f80ed&label=stars&style=for-the-badge" alt="Stars" /></a>
  <a href="https://pepy.tech/project/legacy2mcp"><img src="https://img.shields.io/pepy/dt/legacy2mcp?color=2f80ed&label=downloads&style=for-the-badge" alt="Downloads" /></a>
</p>

<p>
  <a href="https://github.com/OWASP/legacy2mcp/issues"><img src="https://img.shields.io/github/issues/OWASP/legacy2mcp?color=2f80ed&label=issues&style=for-the-badge" alt="Issues" /></a>
  <a href="https://github.com/OWASP/legacy2mcp/pulls"><img src="https://img.shields.io/github/issues-pr/OWASP/legacy2mcp?color=2f80ed&label=pull%20requests&style=for-the-badge" alt="Pull requests" /></a>
</p>

<p>
  <a href="https://pypi.org/project/legacy2mcp/"><img src="https://img.shields.io/pypi/v/legacy2mcp?color=2f80ed&label=pypi&style=for-the-badge" alt="PyPI version" /></a>
  <a href="https://pypi.org/project/legacy2mcp/"><img src="https://img.shields.io/pypi/pyversions/legacy2mcp?color=2f80ed&label=python&style=for-the-badge" alt="Python versions" /></a>
  <a href="https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.OWASP/legacy2mcp"><img src="https://img.shields.io/badge/mcp%20registry-io.github.OWASP%2Flegacy2mcp-2f80ed?style=for-the-badge" alt="MCP Registry" /></a>
</p>

<p>
  <a href="https://github.com/OWASP/legacy2mcp"><img src="https://img.shields.io/badge/created-sep%2C%202026-2f80ed?style=for-the-badge" alt="Created: Sep 2026" /></a>
</p>

</div>

## What is legacy2mcp?

**Make your existing app AI-ready in seconds. No rewrite, no risk.**

legacy2mcp is an OWASP Incubator Project that gives AI agents safe access to the applications you already have. Point it at a Python, JavaScript/TypeScript, Java, Kotlin, Scala, Elixir, Ruby, Perl, ColdFusion or Oracle PL/SQL codebase and it generates an MCP server, with guardrails built in, for just the parts you approve.

### How it works

```mermaid
flowchart LR
  A["Your codebase<br/>Python · JS/TS · Java · Kotlin · Scala · Elixir · Ruby · Perl · CFML · PL/SQL"] --> B["analyze<br/>entry points, flows,<br/>side effects"]
  B --> C{"Risk per flow"}
  C -->|read-only| D["report.html<br/>you tick the tools"]
  C -->|low-risk write| D
  C -->|high-risk| D
  D -->|selections.json| E["generate<br/>config.yaml"]
  E --> F["MCP server<br/>schema-validated,<br/>audit-logged"]
  F --> G["AI agent /<br/>MCP client"]
```

1. **Map**: finds every entry point (HTTP routes, CLI commands, scheduled jobs, queue consumers) and the business flow behind it.
2. **Rate**: labels each flow read-only, low-risk write, or high-risk, with the file and line behind every reason.
3. **Report**: proposes MCP tools, an agent setup with approval points, and a phased roadmap.
4. **Generate**: builds a server for only the flows you approve. Read-only by default, every call schema-validated and audit-logged.

### Why teams use it

- No hand-written MCP adapters for every endpoint
- No dangerous operations slipping through unnoticed
- Works with the code you already have

> **Private by design.** Everything runs locally. Your code is parsed, never imported or executed, and nothing is uploaded. Optional AI enrichment is off unless you provide a key, and it only runs after you confirm. See [Data flow and privacy](https://github.com/OWASP/legacy2mcp/blob/main/docs/security.md#data-flow-and-privacy) and the [analyze guide](https://github.com/OWASP/legacy2mcp/blob/main/docs/analyze.md).

## Quick start

**New here?** Run `legacy2mcp start`. It asks what you have and runs the right command. If something doesn't work, `legacy2mcp doctor` checks your install and prints the exact fix.

| You have | Run |
|---|---|
| A codebase on your computer (Python, JS/TS, Java, Kotlin, Scala, Elixir, Ruby, Perl, CFML, PL/SQL) | `legacy2mcp analyze ./my-app` |
| A SOAP service (WSDL URL) | `legacy2mcp init --wsdl-url <url>` |
| A REST API | `legacy2mcp init --rest-url <url>` |
| A website or web app | `legacy2mcp init --webpage-url <url>` |
| A database | `legacy2mcp init --db-dialect <dialect> --db-dsn-env <ENV_VAR>` |
| No idea yet | `legacy2mcp start` |

No install? `uvx legacy2mcp start` runs it without installing anything.

You need Python 3.10+ and a local Python, JavaScript/TypeScript, Java, Kotlin, Scala, Elixir, Ruby,
Perl, ColdFusion or Oracle PL/SQL project.
No API key. Nothing in your project is run or uploaded.

**1. Install**

```bash
pip install "legacy2mcp[analyze]"
```

**2. Analyze your project**

```bash
legacy2mcp analyze ./my-app --no-ai
```

This creates a `legacy2mcp-analysis/` folder with `report.html` in it.

**3. Review the report**

Open `legacy2mcp-analysis/report.html` in your browser. Every business flow is
labelled **read-only**, **low-risk write** or **high-risk**, with the file and
line behind each label. Under **Proposed MCP tools**, tick the tools you want
(read-only tools are ticked for you) and click **Export selections.json**.

**4. Generate the server config**

```bash
legacy2mcp generate ./legacy2mcp-analysis \
  --selections ~/Downloads/selections.json \
  --base-url https://staging.my-app.example
```

- `--selections`: the file you exported in step 3. Leave it out to use the
  read-only tools only.
- `--base-url`: where your app is running, so the tools can call it.

This writes `config.yaml`. Write tools stay hidden unless you add `--allow-writes`.

**5. Connect it to your AI client**

Check the tools, then add this to your MCP client's config (Claude Desktop,
Cursor, VS Code, Claude Code):

```bash
legacy2mcp inspect --config config.yaml
```

```json
{
  "mcpServers": {
    "legacy2mcp": {
      "command": "legacy2mcp",
      "args": ["run", "--config", "/absolute/path/to/config.yaml"]
    }
  }
}
```

Per-client setup: [docs/clients.md](docs/clients.md).

## What the report shows

<p align="center">
  <img src="assets/report-summary.png" alt="legacy2mcp report: executive summary with KPIs, recommended first steps and flow-risk breakdown" width="820">
</p>

- Every entry point (HTTP routes, CLI commands, scheduled jobs, queue
  consumers), what it calls, and its side effects: database writes, outbound
  HTTP, email, payments, queues, auth changes.
- A risk label and reasons for every flow, linked to the source line.
- The proposed MCP tools, an agent setup with approval points on every
  write, and a phased roadmap.

<p align="center">
  <img src="assets/report-topology.png" alt="Proposed agent topology: a coordinator, specialist agents per domain, and approval gates in front of write tools" width="760">
</p>

See a [sample report from a real open-source app](docs/sample-report/).

## Supported frameworks

- **Python:** Flask, FastAPI, Django, click/typer, argparse, Celery, APScheduler
- **JavaScript / TypeScript:** Express, Fastify, NestJS, Next.js API routes, commander,
  node-cron, BullMQ, amqplib, kafkajs
- **Java:** Spring Boot (`@RestController`, `@Controller`, `@RequestMapping`),
  Java Servlets (`@WebServlet`, `WEB-INF/web.xml`), JAX-RS (`@Path`)
- **Kotlin:** Spring Boot (`@RestController`, `@Controller`, `@RequestMapping`,
  `@GetMapping`/…), `@Scheduled` jobs, Ktor (`routing { }` with `route(…)`,
  `method(…)`, `authenticate { }`, the `get`/`post`/… verbs
  and same-file `fun Route.x()` groups)
- **Scala:** Play's `conf/routes` table (verbs, `:id`/`*file`/`$id<regex>`
  paths, `->` route-table includes, `@` injected controllers) and the Akka
  HTTP / Pekko directive DSL (`path`, `pathPrefix`, `concat`, `~`, `&`
  conjunctions, the `get`/`post`/… verbs, `authenticateBasic`/
  `authenticateOAuth2`/`authorize`); Play action builders as authentication.
  Slick, Anorm, Doobie and Quill, Play WS / sttp / `Http().singleRequest`,
  play-mailer, Stripe and Kafka producers
- **Elixir:** Phoenix router scopes, HTTP verbs and `resources`; Ecto `Repo`
  operations and SQL queries; HTTPoison, Req, Tesla, Swoosh, Bamboo, Stripe,
  File mutations and Oban worker modules. Install the optional parser with
  `pip install "legacy2mcp[analyze]"`. Broadway `handle_message/3` and
  `handle_batch/4` callbacks are recognized. Quantum recognizes literal
  `config ..., Scheduler, jobs: [{cron, {Module, :function, args}}]` entries;
  dynamic job lists and callback closures are not inferred.

- **Ruby:** Rails `config/routes.rb` (`resources`/`resource` with
  `only:`/`except:`, `namespace`/`scope`, nested resources, `member`/
  `collection`), Sinatra routes, ActiveJob/Sidekiq `perform`, Rake tasks and
  `whenever` schedules; ActiveRecord, raw SQL, `Net::HTTP`/Faraday/HTTParty/
  RestClient, Stripe/Braintree, ActionMailer, `perform_later`/`perform_async`,
  `File` writes and Devise auth. Install the optional parser with
  `pip install "legacy2mcp[analyze]"`.

- **Perl:** CGI scripts (one route at the file's own path), Mojolicious::Lite
  routes and Mojolicious route tables (`$r->get('/x')->to('orders#create')`,
  `$r->under('/admin')` bridges), Dancer/Dancer2 routes with `prefix`, and
  Catalyst `:Path`/`:Local`/`:Global`/`:Chained` actions with `:Args` and
  `:CaptureArgs`; DBI `do`/`prepare`/`execute` with the table and verb from the
  SQL, DBIx::Class, LWP/HTTP::Tiny/Mojo::UserAgent, Net::SMTP/Email::Sender and
  `sendmail` pipes, file writes and auth calls. Install the optional parser with
  `pip install "legacy2mcp[analyze]"`.
- **ColdFusion (CFML):** Every `.cfm` page at its path; CFC methods with
  `access="remote"`; ColdBox handler actions and FW/1 controller actions;
  `<cfquery>`/`queryExecute()`, `<cfstoredproc>`, `<cfhttp>`, `<cfmail>`,
  `<cffile>` and the `file*()` functions, and `<cflogin>` auth. Read with a
  built-in tag scanner plus a separate script scanner, so there is no parser
  to install.

- **Oracle PL/SQL:** Package procedures and functions, ORDS REST
  handlers, Oracle Scheduler and legacy `DBMS_JOB` jobs.

Full list, AI enrichment (optional, bring your own key) and every flag:
[analyze guide](docs/analyze.md).

## Safe by default

- Nothing in the scanned repo is imported, executed or sent anywhere.
- Generated servers are read-only unless you opt in to writes.
- Every tool call is schema-validated before it reaches your backend and
  written to an audit log.
- AI enrichment is off unless you provide a key; it never changes a risk
  level or which tools are selected.

See the [security model](docs/security.md).

> [!TIP]
> Already have a SOAP service, database, REST API or website instead of a
> codebase? `legacy2mcp init` connects to it directly. A page behind a login
> works too: save it from the browser and pass it as `--html-file`. See the
> [CLI guide](docs/cli.md). RabbitMQ, IBM MQ and Amazon SQS queues and Kafka
> topics can be served too, with read-only peek/browse (and, on SQS, depth) and
> opt-in publish/put tools: see
> [Configuration](docs/configuration.md#point-it-at-a-rabbitmq-queue). JMS
> queues and topics (ActiveMQ / Artemis over STOMP) work the same way, with
> allowlisted destinations, read-only browse and opt-in send tools: see
> [Configuration](docs/configuration.md#point-it-at-a-jms-queue-or-topic). MQTT
> telemetry topics get read-only `latest_` tools for retained or recent values
> and opt-in publish tools: see
> [Configuration](docs/configuration.md#point-it-at-mqtt-telemetry). Redis
> keys work the same way: allowlisted patterns, read-only by default, with
> opt-in writes: see
> [Configuration](docs/configuration.md#point-it-at-a-redis-key-space). HL7 v2
> endpoints over MLLP get read-only tools for allowlisted QBP/QRY queries, with
> social security numbers masked by default: see
> [Configuration](docs/configuration.md#query-an-hl7-v2-mllp-endpoint). A
> read-only [SAP RFC / BAPI adapter](docs/configuration.md#sap-rfc--bapi)
> exposes explicitly allowlisted functions when you provide the NW RFC SDK
> and a compatible `pyrfc` module.

## Documentation

- [Analyze guide](docs/analyze.md) · [CLI guide](docs/cli.md) ·
  [Configuration](docs/configuration.md) · [How it works](docs/how-it-works.md)
- [Clients](docs/clients.md) · [Security model](docs/security.md) ·
  [Roadmap](docs/roadmap.md) · [Changelog](CHANGELOG.md)
- [Adding an adapter](docs/adding-an-adapter.md) · [Adding an analyzer](docs/adding-an-analyzer.md)

## Community and contributing

- **OWASP Slack:** [`#project-legacy2mcp`](https://owasp.org/slack/invite)
- **Issues:** https://github.com/OWASP/legacy2mcp/issues ·
  good starting points are labeled [`good first issue`](https://github.com/OWASP/legacy2mcp/labels/good%20first%20issue)
- **Add a legacy technology:** help legacy2mcp reach more systems with a new
  [adapter](docs/adding-an-adapter.md) (mainframe, IBM i, LDAP, MQ, …) or a new
  [language analyzer](docs/adding-an-analyzer.md) (C#, PHP, …). See the
  [`legacy-tech`](https://github.com/OWASP/legacy2mcp/labels/legacy-tech) issues.
- **Contributing:** see [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md)
- **Security issues:** report privately per the [security policy](SECURITY.md)

## Authors & maintainers

- **[Balaji Venkatasubramaniyar](https://github.com/bvenkata)**: Project Creator and Lead Maintainer

### Core team

- **[J Jeffrey Shalom](https://github.com/jeffrey-theog06)**: Core Team Member (Java analyzer)
- **[Rahul Jha](https://github.com/rahulsjha)**: Core Team Member (saved HTML pages, live database configs, HTTP transport)

See [AUTHORS](AUTHORS) and [MAINTAINERS.md](MAINTAINERS.md).

### Contributors

Thank you to everyone who has contributed code, docs and fixes to legacy2mcp:

[@anshgandhi68-sys](https://github.com/anshgandhi68-sys) · [@austinchennn](https://github.com/austinchennn) · [@Barathkumar-17](https://github.com/Barathkumar-17) · [@beartester34](https://github.com/beartester34) · [@dannytungadi5](https://github.com/dannytungadi5) · [@goul4rt](https://github.com/goul4rt) · [@Jass-pvt](https://github.com/Jass-pvt) · [@jeffrey-theog06](https://github.com/jeffrey-theog06) · [@Kakacat-dot](https://github.com/Kakacat-dot) · [@kvithayathil](https://github.com/kvithayathil) · [@Mahnoor-Zaffar](https://github.com/Mahnoor-Zaffar) · [@Mr-Neutr0n](https://github.com/Mr-Neutr0n) · [@NIKHIL2K5](https://github.com/NIKHIL2K5) · [@O1sumitkumar](https://github.com/O1sumitkumar) · [@pantha704](https://github.com/pantha704) · [@prakashsam25](https://github.com/prakashsam25) · [@rahulsjha](https://github.com/rahulsjha) · [@RAZUMHUB](https://github.com/RAZUMHUB) · [@RjyavardhanSingh](https://github.com/RjyavardhanSingh) · [@ShaanGS](https://github.com/ShaanGS) · [@Skeletor-Pirate](https://github.com/Skeletor-Pirate) · [@Surya9918](https://github.com/Surya9918) · [@tyza66](https://github.com/tyza66) · [@Utkaris](https://github.com/Utkaris) · [@Vamsi-2581](https://github.com/Vamsi-2581) · [@VISHNU0906](https://github.com/VISHNU0906) · [@xerxes0001](https://github.com/xerxes0001)

See the full list on the [contributors graph](https://github.com/OWASP/legacy2mcp/graphs/contributors). If legacy2mcp helps you, a ⭐ on the repo helps others find it.

## How to cite

Use GitHub's "Cite this repository" button ([CITATION.cff](CITATION.cff)), or:

```bibtex
@software{legacy2mcp,
  author  = {Venkatasubramaniyar, Balaji},
  title   = {OWASP legacy2mcp: Safe, Typed, Audit-Logged MCP Servers for Legacy Systems},
  url     = {https://github.com/OWASP/legacy2mcp},
  license = {Apache-2.0}
}
```

## License

Apache 2.0. See [LICENSE](LICENSE).

<div align="center"><sub>OWASP legacy2mcp · an <a href="https://owasp.org/projects/legacy2mcp">OWASP Foundation</a> project</sub></div>
