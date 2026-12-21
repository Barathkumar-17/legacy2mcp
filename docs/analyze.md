# `legacy2mcp analyze`, `report` and `generate`

Point legacy2mcp at a local Python, JavaScript/TypeScript, Java, Kotlin, Scala, Elixir, Ruby, Perl, ColdFusion or Oracle PL/SQL codebase and it
tells you what the code does, which business flows exist, how risky each one
is, which MCP tools to build and in what order. It can then generate the MCP
server for the flows you approve.

```bash
pip install "legacy2mcp[analyze]"
legacy2mcp analyze ./my-app --no-ai          # offline, 0 tokens
open legacy2mcp-analysis/report.html          # review, tick tools, export selections.json
legacy2mcp generate legacy2mcp-analysis --selections selections.json \
  --base-url https://staging.my-app.example --out config.yaml
legacy2mcp run --config config.yaml           # or let your MCP client launch it
```

A sample report generated from a public open-source app is in
[`docs/sample-report/`](sample-report/).

## What it finds

|  | Python (stdlib `ast`) | JavaScript / TypeScript (tree-sitter) | Java (tree-sitter) | Kotlin (tree-sitter) | Scala (tree-sitter) | Elixir (tree-sitter) | Ruby (tree-sitter) | Perl (tree-sitter) | ColdFusion (tag scanner) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| HTTP routes | Flask (incl. blueprints), FastAPI (incl. `APIRouter` and `include_router()` prefixes), Django URLconfs (`include()`, class-based views) | Express (`app.get`, `router.route().get()`, `app.use()` mounts), Fastify (`fastify.get`, `fastify.route({…})`, `fastify.register(…, { prefix })` mounts), Next.js pages router and app router, Next.js server actions (`"use server"` files, one `POST` entry point per exported async function) | Spring Boot (`@RestController`, `@RequestMapping`, `@GetMapping`/..., `@PreAuthorize`/`@Secured`), Java Servlets (`@WebServlet`, `WEB-INF/web.xml`), JAX-RS (`@Path`, `@GET`/`@POST`/...) | Spring Boot (`@RestController`, `@Controller`, `@RequestMapping`, `@GetMapping`/…, `@PreAuthorize`/`@Secured`), Ktor (`routing { }`, nesting through `route(…)`, `method(…)` and `authenticate { }`, the `get`/`post`/… verbs, same-file `fun Route.x()` route groups) | Phoenix router `scope`, `pipe_through`, `get`/`post`/`put`/`patch`/`delete` and `resources` | Rails `config/routes.rb` (`get`/`post`/…, `match`, `root`, `resources`/`resource` with `only:`/`except:`, `namespace`/`scope` prefixes, nested resources, `member`/`collection`, and routes inside `if`/`case`), Sinatra `get "/x" do … end` at the top level or in a `Sinatra::Base` subclass | CGI scripts (one route at the file's own path, `POST` when it reads form data), Mojolicious::Lite `get '/x' => sub {}`, Mojolicious route tables (`$r->get('/x')->to('orders#create')`, `$r->under('/admin')` bridges, `->route(...)->via(...)`), Dancer/Dancer2 routes with `prefix`, Catalyst `:Path`/`:Local`/`:Global`/`:Chained` with `:Args`/`:CaptureArgs` | Every `.cfm` page at its own path (`index.cfm` is its directory, `Application.cfm` is not a URL); `<cffunction access="remote">` at `/path/File.cfc?method=name`; ColdBox handler actions at `/{handler}/{action}` (the default `:handler/:action?` route, `index` at `/{handler}`); FW/1 controller actions at `/index.cfm?action={section}.{item}` |
| Other entry points | click / typer commands, argparse sub-commands, Django management commands, Celery tasks, APScheduler and `schedule` jobs, pika consumers | commander commands, node-cron / node-schedule jobs, BullMQ workers, amqplib and kafkajs consumers | `@Async` Spring background methods | `@Scheduled` Spring jobs | None yet: routes are the only entry points a Scala file contributes | Oban worker `perform/1`; Broadway `handle_message/3` and `handle_batch/4`; literal Quantum `config ..., Scheduler, jobs: [{cron, {Module, :function, args}}]` entries. Dynamic job lists and callback closures are skipped. | ActiveJob and Sidekiq `perform`, Rake `task` blocks, `whenever` `every … do runner "Class.method" end` schedules | — no job or CLI convention is detected: a cron-driven script is analyzed for its side effects only | None yet: a scheduled task is configured in the ColdFusion administrator, not in source |
| Side effects | SQLAlchemy, Django ORM, raw SQL (table names), PyMongo, `requests`/`httpx`/`aiohttp`, Stripe/Braintree, `smtplib`/Django mail/SendGrid, Celery/RQ queues, file writes, auth (`login_user`, `set_password`, JWT) | Prisma, Mongoose/Sequelize/TypeORM, raw SQL, `fetch`/axios, Stripe, nodemailer/Resend/SendGrid, BullMQ/amqplib/SQS, `fs` writes, jwt/bcrypt | Spring Data JPA, `JdbcTemplate`, `EntityManager`, raw SQL, `RestTemplate`/`WebClient`/`HttpClient`, Stripe/PayPal, `JavaMailSender`, `KafkaTemplate`/`JmsTemplate`/`RabbitTemplate`, `Files` writes, `PasswordEncoder` | Spring Data JPA (incl. repository interfaces declared in the same file), `JdbcTemplate`, raw SQL, Exposed (`insert`/`update`/`deleteWhere` vs `select`), `RestTemplate`/`WebClient`, Stripe, `JavaMailSender`, `KafkaTemplate`/`RabbitTemplate`, Ktor `HttpClient` (`get`, `post`/`put`/`patch`/`delete`, `submitForm`, `send`/`exchange`) | Ecto `Repo.all`/`get`/`one` and writes/transactions, raw SQL queries, HTTPoison/Req/Tesla, Swoosh/Bamboo, Stripe, `File` mutations, Oban inserts | ActiveRecord (`create`/`save`/`update`/`destroy`/`delete_all`/`update_all` vs `find`/`where`/`pluck`), raw SQL through `execute`/`find_by_sql`, `Net::HTTP`/Faraday/HTTParty/RestClient, Stripe/Braintree, ActionMailer `deliver_now`/`deliver_later`, `perform_later`/`perform_async`/Bunny `publish`, `File`/`FileUtils` writes, ActiveStorage `attach`, Devise `sign_in` and password changes | DBI `do`/`prepare`/`execute` with the table and verb taken from the SQL (heredocs included), DBIx::Class `create`/`update`/`delete` against the result class named in `->model('DB::Order')`, LWP::UserAgent/HTTP::Tiny/Mojo::UserAgent/WWW::Mechanize, Net::SMTP/Email::Sender/MIME::Lite and `open` pipes to `sendmail`, `open` writes/`unlink`/`rename`/File::Path/File::Slurp/Path::Tiny, `authenticate`/`login`/password changes | `<cfquery>` and `queryExecute()` (verb and first table), `<cfstoredproc>`, `<cfhttp>`, `<cfmail>`, `<cffile>`/`<cfdirectory>` and `fileWrite()`/`fileDelete()`, `<cflogin>`/`<cfloginuser>`/`<cflogout>`/`getAuthUser()` |
| Inputs | signature params, `request.args`/`request.form`/`request.GET`/`request.POST`, argparse `add_argument()` | `req.body`/`req.query`/`req.params`, destructuring, `await request.json()`, `searchParams.get()` | `@PathVariable`/`@PathParam`, `@RequestParam`/`@QueryParam`, `@RequestBody`, `@FormParam`, `req.getParameter()` | `@PathVariable`, `@RequestParam` (incl. `required = false` and nullable types), `@RequestBody`, `@RequestHeader`, `@CookieValue`, `@RequestPart` | Phoenix `:id` route parameters are marked as path inputs. Other function parameters, including `params`, keep an unclassified location unless they match a route parameter; underscore-prefixed unused params and `conn` are omitted. | `params[:x]`, `params.require(:x).permit(…)`, `:id` route segments; Devise `before_action`/`skip_before_action` decide the route's `authenticated` flag | `$q->param`, `$c->param`, `route_parameters`/`body_parameters`/`query_parameters`, `$c->req->params->{x}`, `:id` route segments, and Catalyst `:Args(n)`/`:CaptureArgs(n)` captures named after the parameters they fill when the sub names them | `url.x` and `form.x` reads (including inside `<cfqueryparam>`), `<cfparam name="url.x">`, `<cfargument>`, ColdBox `event.getValue()`, FW/1 `rc.x`; a write to one of those scopes is not an input |

**Oracle PL/SQL** uses a lightweight, dependency-free parser:

- Entry points: public package declarations, standalone procedures
  and functions, ORDS REST handlers and Oracle scheduled jobs.
- Public package routines and standalone procedures/functions appear
  as `stored_procedure` entry points in the analysis report.
  `generate` does not wire these entry points into MCP tools.
- Files with `.pks`, `.pkb`, `.prc` and `.fnc` extensions are recognized
  as PL/SQL. Generic `.sql` files are analyzed only when their content
  contains recognizable Oracle-specific syntax. Other SQL files are
  silently skipped.
- Side effects: static DML, SELECT queries, outbound HTTP, email,
  queue operations, file access and dynamic SQL.
- Package specifications and implementations are resolved across
  files, including calls from public routines to private helpers.
- Dynamic SQL and SELECT FOR UPDATE are flagged for review.
- Source is analyzed offline. No Oracle connection is required.



Handlers that branch on the HTTP method (`if request.method == "POST"`,
`form.validate_on_submit()`, `switch (req.method)`) are traced per method,
so a GET flow doesn't inherit its POST branch's writes.

## The pipeline

1. **Discovery** respects every `.gitignore`, a `.legacy2mcpignore` (same
   syntax) and `--exclude PATTERN`, and skips tests and migrations unless you
   pass `--include-tests`. Every exclusion is counted in the report's appendix.
2. **Parsing** happens per language. Nothing is imported, installed or executed.
3. **Graphs**: the call graph (internal calls, plus queue hand-offs as async
   edges), the module graph (imports) and the data-access graph (function → table, host, payment provider, queue, email, file, auth).
4. **Flows**: one per entry point, depth-first in source order, each function
   expanded once.
5. **Risk** is assigned by rules first: *read-only*, *low-risk write*, or *high-risk*
   (payments, database deletes, external HTTP sends, email, credential and
   token changes, HTTP DELETE). Each reason carries its `file:line`. A write
   with no visible authentication middleware or token check is flagged;
   sign-in, sign-up and password-reset routes are public by design and not flagged.
6. **AI enrichment** (optional, see below).
7. **Orchestration blueprint**: a coordinator, one specialist agent per
   business domain (at most 8), an operations agent for background flows, and an approval
   point on every write tool. Multimodal opportunities (documents, images,
   voice) are inferred from names, each with its evidence.
8. **Roadmap**: phase 1 is read-only tools, phase 2 is low-risk writes with
   approval, and phase 3 is orchestration. Each phase has effort, risk,
   prerequisites and exit criteria.
9. **Report**: `report.html`, one self-contained file.
10. **Generate**: approved tools become a `type: rest` config.

### How risk is decided

Each side effect a flow step makes has one row here. A flow's risk is the
highest level any of its steps or its entry point earns, and `info` reasons
never raise it. The table is checked against `analysis/risk/rules.py` by
`tests/test_analysis_risk_table.py`, so a rule change that misses the docs
fails the test.

| Kind | Op | Risk | Rule |
| --- | --- | --- | --- |
| `db` | `read` | read-only | reads never add risk |
| `db` | `write` | low-risk write | writes the target rows; a delete verb (`DELETE`, `DROP`, `TRUNCATE`, `destroy`, `deleteMany`, ...) is high-risk |
| `db` | `unknown` | low-risk write | SQL that couldn't be classified as read or write, including `SELECT FOR UPDATE`, `EXECUTE IMMEDIATE` and unresolved PL/SQL |
| `http_out` | `read` | read-only | reads never add risk |
| `http_out` | `write` | high-risk write | sends data to an external service; a URL that starts with `/` (the app's own API) is low-risk |
| `http_out` | `unknown` | low-risk write | an outbound call whose method couldn't be read |
| `email` | `read` | read-only | reads never add risk |
| `email` | `write` | high-risk write | sends email outside the system |
| `email` | `unknown` | high-risk write | sends email outside the system |
| `payment` | `read` | read-only | reads never add risk |
| `payment` | `write` | high-risk write | moves money through the payment provider |
| `payment` | `unknown` | high-risk write | moves money through the payment provider |
| `queue` | `read` | read-only | reads never add risk |
| `queue` | `write` | low-risk write | enqueues background work |
| `queue` | `unknown` | low-risk write | enqueues background work |
| `file` | `read` | read-only | reads never add risk |
| `file` | `write` | low-risk write | writes or deletes local files |
| `file` | `unknown` | low-risk write | writes or deletes local files |
| `auth` | `read` | read-only | reads never add risk |
| `auth` | `write` | high-risk write | changes credentials or issues tokens |
| `auth` | `unknown` | high-risk write | changes credentials or issues tokens |

The entry point itself adds two rules. An HTTP `DELETE` is a high-risk write,
and a `POST`/`PUT`/`PATCH` whose handler shows no write is a low-risk write
with a "verify" reason. A read-only flow whose handler name suggests a write
gets the same low-risk reason. Authentication is tracked separately: a write
with no visible auth middleware or token check is flagged, but that flag does
not change the risk level.

## The report

`report.html` opens offline from disk. Cytoscape.js is inlined and a
Content-Security-Policy blocks every network request. Sections: executive summary
and recommended first steps, codebase map, call-graph/data-flow view,
business flows, proposed MCP tools (with include toggles and a
**Export selections.json** button), agent topology, multimodal
opportunities, phased roadmap, and a methodology/scope appendix. It has search,
risk filters, light and dark themes, and a print-to-PDF layout. Link to one
flow with `report.html#flow=<flow-id>`.

`legacy2mcp report <analysis.json|dir> [--out file.html]` regenerates the
HTML from a saved `analysis.json`.

## AI enrichment (optional, bring your own key)

The offline result is complete. With a key, an LLM writes plain-English flow
names and descriptions, tool names and descriptions, review notes, agent
descriptions and orchestration advice.

```bash
pip install "legacy2mcp[analyze,ai]"
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY + --provider openai
legacy2mcp analyze ./my-app --ai-dry-run    # writes ai-payload.json, sends nothing
legacy2mcp analyze ./my-app                 # preview, confirm, send
```

| Flag | Meaning |
|---|---|---|
| `--provider anthropic\|openai` | default: whichever key is set (`anthropic` also works with an `ant auth login` profile when named explicitly) |
| `--model` | default `claude-opus-5-5` (Anthropic) / `gpt-4o-mini` (OpenAI) |
| `--max-tokens-budget N` | hard cap on input+output tokens (default 200,000; 0 = none); requests that would exceed it are skipped. Tokens billed by failed requests (refusal, truncation, bad JSON) count too |
| `--ai-snippets` | also send up to 40 lines of each handler's source (redacted). Default: structure only |
| `--ai-dry-run` | write the payloads to `<out>/ai-payload.json` and stop (the orchestration request is shown with rule-based flow names; when sent, it carries the AI names from the earlier requests instead) |
| `--yes` | don't ask before sending (non-interactive runs without it stay offline) |
| `--api-key-env`, `--base-url` | custom key variable; OpenAI-compatible gateway |

Guarantees:
- **You see it first.** A preview shows the request count, estimated tokens and
  cost, and the number of redactions before anything is sent.
- **Minimal data.** By default it sends entry points, step labels, resource names,
  risk reasons and parameter names, never file contents.
- **Secret redaction.** Every payload is scanned for secrets by content (provider
  API keys, cloud/SaaS tokens, JWTs, bearer tokens, private keys,
  credentials in connection strings, `password = "..."`-style assignments)
  and scrubbed before sending. Each text field is scanned on its own before
  the payload is encoded, then the encoded payload is scanned again.
- **Rules win.** AI never changes a risk level, a tool's safe flag, or what's
  selected by default. Invented flow ids are ignored, and names are sanitized
  and capped.
- **Failure is harmless.** A refusal, timeout, bad JSON or exhausted budget leaves the
  offline result in place.

## `generate`

```bash
legacy2mcp generate <analysis.json|dir> [--flows id,id] [--selections selections.json]
    [--base-url URL] [--allow-writes] [--auth-token-env VAR] [--server-name NAME] [--out config.yaml]
```

It selects tools from `--flows` (flow ids or tool names), the report's
`selections.json`, or by default the read-only tools. It then writes a config for
the existing REST adapter, so every tool gets JSON-Schema validation and
audit logging. Selected write tools are in the config but stay hidden until
`allow_write_operations: true` (`--allow-writes`). The config's `# TODO`
header lists what static analysis couldn't settle: structured request
bodies to spell out field by field, form-encoded endpoints, header or cookie
inputs the REST endpoint can't send (left out), missing auth, the base URL,
and the human approval your MCP client should require for high-risk tools
(legacy2mcp audit-logs every call but doesn't pause for approval). Check the
result with `legacy2mcp inspect --config config.yaml`.

## `analysis.json`

`analysis.json` is versioned (`schema_version: "1"`) and deterministic. Paths are
repo-relative, lists are sorted, and run-specific values sit under `meta`, which
never contains an absolute local path. Top-level sections: `summary`, `scan`,
`modules`, `entry_points`, `graph`, `flows`, `tools`, `orchestration`,
`multimodal`, `roadmap`, `meta`. See `src/legacy2mcp/analysis/model.py`.

## Limits

This is static analysis. Calls through dynamic dispatch, dependency
injection containers, reflection, or variables whose type isn't visible
locally aren't followed, so "read-only" means "no write was found". Treat
the report as a map to review, not a proof. Python, JS/TS, Java, Kotlin, Scala, Elixir, Ruby, ColdFusion
and PL/SQL are currently supported;
other languages are on the [roadmap](roadmap.md).

PL/SQL analysis is deliberately limited to common static patterns.
It is not a complete Oracle grammar or a runtime security audit.
Overloaded and nested routine declarations are not supported.
ORDS module, template and handler registrations must be visible in
the same file, and their route arguments must be static literals.
Dynamically constructed handler sources cannot be resolved.
Procedure parameter signatures, package initialization effects,
database privileges and ORDS authorization policies are not modeled.
Authentication warnings mean that no supported authentication check
was detected, not that access is necessarily unrestricted.
Stored procedures are reported as entry points, not exposed as
runtime tools by the analyzer.

Kotlin has a few limits of its own. A file the parser cannot fully read is
flagged, and the mapping or `@Scheduled` entry points it could not reach are
reported by line (up to five) rather than silently missing. Calls through an
interface to its implementation, companion members called by class name
from another file, and a same-repo class spelled with its fully-qualified
name, are recorded but not followed. A repository is recognized by name
(`*Repository`, `*Repo`, `*Dao`, `*Mapper`) or by a Spring Data base
interface declared in the same file; a Spring Data interface with a
nonstandard name declared in another file is not recognized. An Exposed
table is recognized only when the file declares it or imports it by name —
a table in the same package or imported by wildcard is not. Top-level
functions are not followed across files; a call to one in another file is
recorded, but not followed. Declarations nested deeper than 64 levels are
not read, and the file says so, with the line where the cap was hit. A
file the parser otherwise read cleanly is still flagged when a declaration
in it could not be recovered from the parser's output. Recorded call names
are capped at 120 characters, and so are effect details that come from a
type or receiver name; details taken from a literal (a URL, a topic, a
table name) are kept whole.

Ktor support has limits of its own. Routes are found only where the routing
DSL is recognized: server `webSocket`/`webSocketRaw`, typed-body verbs
(`get<T> { }`), regex routes, static/SPA content, HTMX enhancer routes
(`hx.get { }`), the plugin builders `rateLimit(…) { }`, `resource<T> { }`
and `port(…) { }`, and the type-safe authentication builders
`authenticateWith(…) { }`, `authenticateWithOptional(…) { }` and
`authenticateWithAnyOf(…) { }` are not mapped; a verb inside any other
call's lambda is not reported. Helper expansion is same-file only: a
`fun Route.x()` group declared in another file, one that is never called
or only called from bodies the analyzer does not walk, and one cut by its
bounds are reported at an empty prefix with their own paths; recursive or
very large group structures are only partially expanded.

Some routes are listed for review and never made exposable: dynamic paths
such as `GET /<LEGACY_ORDERS>`, paths with an optional or tailcard segment
(`{id?}`, `{path...}`), a wildcard segment (`/files/*`), `HEAD`, `OPTIONS`
and `QUERY` routes, and `handle { }` routes whose method is missing or is
not an `HttpMethod.X` constant (shown as `ANY`). A route mounted under optional authentication
only is reported as not authenticated, because the handler runs without
credentials. A route whose handler cannot be resolved is still listed with
the risk read-only — the risk is reported as read-only because handler
effects were not assessed — and can still be proposed as a tool: when the
handler reference is passed as the route's argument (`get("/x", ::h)`) the
proposal carries a note, while a `::handler` reference inside the route
body that cannot be resolved leaves the flow with no handler step and no
note.

Inputs are the direct visible uses in a handler, not full body or form
schemas: `call.parameters["x"]` counts as a path parameter only when the
name appears in the composed route, otherwise as a query parameter. Client
calls are recognized on a receiver whose type resolves to `HttpClient`:
`get` is a read, `post`/`put`/`patch`/`delete` and `submitForm` are writes,
`send` and `exchange` are recorded as an HTTP effect with an unknown
operation and no URL, and `head`, `options`, `query`, `request`,
`prepareGet`/`preparePost` and `unixSocket` are not recognized. When a
file does not parse cleanly, a literal-path verb line the scan can still
see but no route was reported for is listed by line, and a `were not
checked` clause is added when the scan sees a routing body; both are a
coverage warning, not an inventory: they say nothing about why a line is
missing, and never list path-less, typed, regex or otherwise invisible
registrations (an expression-bodied `fun Route.x() = …` group is not such
a body).

Scala support has limits of its own, and they are the ones this analyzer was
built to be honest about.

**Routes.** Play routes come from `conf/routes` and `conf/*.routes` only; a
route table elsewhere is not read. `->  /api  api.Routes` prefixes an included
*route table* (`conf/api.routes`); an include whose target is a hand-written
router (`extends SimpleRouter` with `case GET(p"/x")`) produces no entry
points, and the routes it serves are missing from the report. Akka and Pekko
routes are found where the directive DSL is visible: `path`/`pathPrefix`/
`pathEnd`/`pathSingleSlash`/`rawPathPrefix`, the `get`/`post`/… verbs,
`&` conjunctions and `~`/`concat` alternation, the auth directives, and the
pass-through wrappers (`respondWith*`, `withRequestTimeout`, `logRequest*`,
`handleExceptions`, `entity`, `parameter`, `onSuccess`, …). A custom directive
whose definition lives in another file is reported at the prefix where it is
used, with no method (`ANY`), because what it adds to the path is not visible
there. A `get { }` block inside a directive *implementation* — akka-http's own
source, or a helper that returns a route fragment — is reported as a route at
the current prefix; in an application this is rare, in akka-http's own source
it produces a handful. A path segment built from a variable or a `PathMatcher`
value is not read, so such a route's path can come out shorter than it really
is. A route that delegates to another `Route` value
(`pathPrefix("api") { apiRoutes }`) is reported as one route at that prefix
with no method (`ANY`), and the routes `apiRoutes` declares are reported
separately at the paths they declare — so such a table appears twice, once at
the mount point and once unprefixed, and the delegated bodies are not merged
into the mount. A Scala service whose HTTP layer is http4s, Scalatra, Finatra, ZIO HTTP or
Lift gets **no entry points at all**: those frameworks are not read, and the
report will look empty rather than wrong. snowplow's collector is the worked
example of that.

**Handlers.** A Play handler resolves when the controller's file is named
after its class, or the class is the first type in the file. A file that
declares several controllers resolves only the first. Two files declaring the
same package and class name — a monorepo of sample apps — are ambiguous, and
the handler is reported as unresolved rather than guessed at, so a route can
show as read-only with "handler could not be resolved" when the class exists
elsewhere under the same name.

**Auth.** Play's action builder is read from the expression the method
returns: `Action`, `SecuredAction`, `AuthenticatedAction`, `UserAwareAction`
and any name ending in `Action` become the route's middleware, and `Action`
alone is not authentication. A method that reaches its builder through a
helper, a `match`, or a builder defined in another file is reported without
that middleware, so the "no authentication detected" note is a question, not a
verdict. Akka `authenticateBasic`/`authenticateOAuth2`/`authenticate`/
`authorize` become the middleware of the routes they enclose; a custom
`Directive1` that wraps them is not followed.

**Effects.** Slick's table name comes from a `TableQuery` value declared in the
same file (otherwise the val's own name is used). Anorm, Doobie and Slick
plain SQL are read from the literal: the verb and the first table. A query
whose SQL is assembled from a variable, a `doobie` `Fragment` combination, or
an Anorm `SQL(...)` kept in a val and executed elsewhere is not classified.
A Slick `DBIO` built in one method and run in another carries its effect on the
method that builds it, not the one that runs it. Outbound calls are recognized
for Play WS, sttp and `Http().singleRequest`; an `Http().outgoingConnection`
piped through a stream, a Kafka `Producer.plainSink`, and an Akka `Actor` that
does the work are not followed, so a route that sends through them looks
read-only. Stripe and the other payment SDKs are recognized only when the
class is imported from a payment package; a wrapper of your own around them
is followed through the call graph if it is in the repo, and not otherwise.

**Imports.** A wildcard import (`import models._`) names no file, so a call is
resolved by the type the receiver was declared with — the class parameter, the
`def` parameter or the typed `val`. That resolves a call when exactly one
Scala type in the repo declares that method; two types with the same name and
method leave it unresolved, and the write behind it is not seen.

**Parsing.** `tree-sitter-scala` cannot read every construct: a `try`/`catch`
inside a single-line `if` (two files in `scala/scala`) and a few similar
one-liners come back as syntax errors. The file is still read for what parsed,
`parse_error` names the lines, and the run continues. `build.sbt` is parsed as
Scala and contributes nothing. 7,200 truncated and mangled variants of 800 real
files raised no exception.

ColdFusion has limits of its own, and they follow from ColdFusion's own
conventions.

**Web root.** Every `.cfm` is reported at its own path, because a ColdFusion
server serves any template under the web root. The scan does not know your web
root: paths are relative to the scanned root, so an app deployed from `www/`
shows `/www/...`, and a framework directory that ships inside the repo
(`wheels/`, `coldbox/system/`) is listed at its path even though a deployment
usually keeps it outside the web root. `Application.cfm` is not a URL -- it
runs inside every request -- and is not listed; a `.cfm` used purely as an
include fragment still is, because it is still reachable.

**What is not read at all.** REST mappings (`restInitApplication`, the
`restpath`/`httpmethod` attributes), `<cfthread>`, `cfexecute`, `.cfr` scripts
and scheduled tasks (they live in the server administrator, not in source)
contribute nothing. A custom tag is a call into another file and is followed --
`<cf_myTag>` is `customtags/myTag.cfm`, `<cfmodule name="myTag">` the same,
`<cfmodule template="x.cfm">` a template relative to the calling file, and
`<ui:button>` is `tags/button.cfm` after a
`<cfimport taglib="/tags" prefix="ui">`. Two limits remain: a tag directory
configured in `this.customtagpaths` or the server administrator is not known, so
only the conventional `customtags/` is resolved, and a tag whose prefix was
never imported is not a custom tag at all (`<o:p>` pasted out of Word is not
one).

**The tag scanner.** A tag header ends at the first `>` outside quotes, so a
bare `>` comparison inside a tag expression (`<cfif a > 5>`) ends the tag early
and the rest of that line is read as text; `GT` (as the CFML documentation
recommends) cannot hit this. An unterminated quote, `<cfscript>`, `<cfquery>` or
`<!--- --->` comment sets `parse_error` and the scan resumes at the next `<`, so
a broken tag does not hide the rest of the file. A file that starts with a
byte-order mark is read normally.

**Encoding.** A CFML file that is not valid UTF-8 is decoded as Windows-1252,
which is what a page authored on a Windows box usually is, so an accented
character in a literal (a file path, a table name, a message) survives instead
of becoming a replacement character. A file that is valid UTF-8 is never
re-read that way, and a file that is valid in neither is read with replacement
characters so one odd byte cannot lose the rest of the file.

**Entry points are conventions.** A remote method is
`/path/File.cfc?method=name`. A ColdBox action is `/{handler}/{action}`, and
`/{handler}` for `index`, under the framework's default `:handler/:action?`
route: an app whose `config/Router.cfc` removes that route or maps it under a
namespace has different URLs, and the custom routes declared in that router are
not read at all. An FW/1 action is `/index.cfm?action={section}.{item}`, the URL
the FW/1 documentation uses; `generateSES` pretty URLs (`/section/item`) are not
reported, a controller under a subsystem directory is skipped, and an action is
recognized by its `rc`-only signature. A ColdBox handler is recognized by its
`handlers/` location and an `extends` that ends in `EventHandler`: a handler CFC
that extends anything else, or nothing, produces **no routes at all** and its
actions are missing from the report rather than reported at a guessed path. The
same is true of `handlers/` or `controllers/` below the scanned root rather than
at it (a sample app under `test-harness/`, say).

**Auth.** `<cflogin>` counts as a gate only when the block it opens contains a
`<cflocation>`, `<cfabort>`, `<cfthrow>` or an `isUserLoggedIn()`/`getAuthUser()`
check; a `<cflogin>` block that only renders something is not authentication,
and neither is `isUserLoggedIn()` used to decide what to display. `getAuthUser()`
throws for a caller who is not logged in, so it is a gate -- but only where it
is not itself inside a branch that already asked whether the caller is logged
in. `if (isUserLoggedIn()) { who = getAuthUser(); }` -- with or without the
braces -- is a page anyone can fetch; `if (getAuthUser() != "") { ... }` is a
gated page, because the question is asked in the condition. A non-empty
`roles="..."` is a gate too.

A login check in `Application.cfc`'s `onRequestStart` (or `onRequest`), the
usual app-wide guard, is applied to what it covers, and the route's middleware
names the file it came from (`admin/Application.cfc::onRequestStart`). Coverage
follows ColdFusion's own rule: the `Application.cfc` closest to the requested
file is the one that runs, so a subdirectory's prelude replaces the one above it
rather than adding to it, and a prelude that does not check the caller gates
nothing even when the directory above it does. `onRequestStart` runs for every
request, so it gates pages and remote component methods alike; `onRequest`
wraps a template, so it gates pages only. Only a prelude that already counts as
a gate below is attributed -- one that asks `isUserLoggedIn()` to decide what to
render still does not.

Two guards are **not** attributed, on purpose, and a page that relies on one
is reported as not authenticated -- the safe direction, and a question rather
than a verdict:

- a guard in an included file (`<cfinclude template="_auth.cfm">`) is not
  applied to the page that includes it, although the included file's own code is
  read;
- the hand-written inverted guard is not read either, because only a guard
  inside `<cflogin>` counts:

  ```cfm
  <cfif NOT isUserLoggedIn()>
    <cflocation url="/login.cfm">
  </cfif>
  ```

  This shape is the most common way a login gate is written by hand, so treat a
  "not authenticated" note on such a page as the question it is, and check the
  page before acting on it.

**Effects.** A `<cfquery>` body gives its verb and first table, read from the
literal text of the statement. A body that interpolates variables is read the
same way, with each `#expression#` standing where its value goes, so
`SELECT id FROM orders WHERE id = #url.id#` is a read of `orders` and not an
unknown statement. A hole outside a `<cfqueryparam>` is the classic ColdFusion
injection risk, and the flow carries a reason saying so -- at `info` level, so
it does not turn a read into a write:

> builds SQL on orders by interpolating #variables# without `<cfqueryparam>`;
> verify it cannot be injected

A hole inside a `<cfqueryparam>` is bound and is not reported, `##` is CFML's
literal `#` and is not a hole, and a hole holding a call with no arguments
(`#now()#`, `#createUUID()#`) is a value the code computes rather than a
variable a caller can reach. A statement whose verb and table are both invisible
(`<cfquery>#variables.sql#</cfquery>`, or `queryExecute()` given a variable
instead of a literal) is reported as an unclassified database effect and never
as read-only. `<cfquery dbtype="query">` is a query of queries, not a database
access. A `<cfstoredproc>` is a low-risk write to review, because the procedure
body is not in the repo. `<cfhttp>` with no `method` is a `GET`, which is
ColdFusion's default. `<cfquery>` text inside an HTML or CFML comment is not
read.

**Tags and CFScript.** Both dialects are read. In a `<cfscript>` block or a
script-syntax component, `queryExecute()`, `cffile()` and `cfhttp()` are the
same effects as their tag forms, the `file*()` functions (`fileWrite`,
`fileRead`, `fileDelete`, `fileMove`, `fileCopy`, `fileRename`, `fileUpload`)
are file effects, and `new http(...)` is an HTTP request reported where it is
sent -- `req.send()`, or `new http(...).send()` inline -- carrying the `method`
and `url` the object was built with. A `new http()` that is never sent is not
reported as a call. The method and URL are only read when they are literals at
the construction site: `req.setUrl(...)`/`req.setMethod(...)` called afterwards
are not followed, so such a request is reported with an unknown method, which is
a low-risk call to review and never a read.

**Calls.** `createObject("component", ...)`, `new path.To.Cfc()`,
`getInstance()`, `<cfobject>`, `<cfinvoke>`, `<cfinclude>`, `<cfmodule>` and
custom tags are followed when the component path or template names a file in
the repo, and a variable holding one of those keeps its component path for the
rest of the function. A call
through a component the scan cannot see (`application.orderService.refund()`, a
WireBox id resolved at runtime, `arguments.svc.save()`) is recorded but not
followed, so a write behind it is not seen. `<cfinclude>` with a dynamic
template (`template="#variables.page#.cfm"`) is not followed.

Ruby has limits of its own. A route's handler is the controller constant the
route names, and the analyzer finds it by constant path rather than by file
path, so a controller under any directory resolves. It does not follow a
`concern`, an included module or a parent controller: an action defined in one
of those is reported as an unresolved handler with its `file:line` instead of
being guessed, and `before_action` filters declared in `ApplicationController`
are invisible from a subclass, so a route can be flagged "no authentication
detected" when its parent applies the filter -- check that note against the
parent before acting on it. `devise_for`, `mount`, `redirect` routes and
`concern`/`concerns` route declarations produce no entry point, and
`shallow: true` nested resources keep their full nested path. A route verb
inside a `resources` block is read as a member route, which is Rails' default,
and `on: :collection` is honoured. A strong-params helper method's inputs are
recorded on the helper, not merged into the action that calls it. An
ActiveRecord write on an instance variable (`@order.update!`) is reported as a
database write without a table name, because Ruby gives the analyzer no type
for the variable; only a constant receiver (`Order.find`) names its table.
Side effects inside a `before_action` filter are not traced into the actions it
wraps. `resource` pluralization covers the regular cases, so an irregular noun
(`person`, `status`) lands on a controller that does not exist and shows up as
an unresolved handler. As everywhere else, "read-only" means no write was
found.

Perl has limits of its own. A route is only reported where the framework
names it, so a PSGI/Plack application (`$app = sub { my $env = shift }`,
`builder { mount '/x' => $app }`, which is how LedgerSMB is built) produces no
entry points at all, and neither does a Dancer2 route declared inside a `sub`,
a route whose table variable was never assigned from `->routes` and which has no
`->to(...)` target, or `->to(controller => 'orders', action => 'create')` in its
hash form. A route table built in a helper is followed as long as the helper
takes `$self->routes` into a variable or ends the route in `->to(...)`. Those files
are still parsed, so their side effects are counted; what is missing is the
route, and with it the flow. A `.pm` that merely `use`s CGI to parse parameters
is reported as a CGI route at its own path, which for a library module is
wrong. A CGI script's path is its path in the repository, not the URL a web
server maps it to, and it becomes a `POST` as soon as it reads form data, so a
script that only ever answers GETs through `param` is over-reported. A Catalyst
`:Args` with no count takes any number of segments and is reported with none.

A Perl handle is classified from what it was assigned: `my $dbh =
DBI->connect(...)` makes `$dbh->do(...)` a database call. A handle that arrives
as a parameter, sits in a package global (`our $dbh`) or comes back from a
factory (`$self->dbh`) is a call the analyzer records but cannot classify, so
the write it performs is missing, and a flow that only writes that way is
reported read-only. `$sth->execute` is a database call of unknown operation
when the `prepare` that would have named its SQL is in another sub. A method
dispatched through a variable (`$obj->refund($id)`) is not followed,
`$self->method` resolves only inside the same package, and a shell-out
(`system("rm ...")`, backticks) is not a file effect. DBIx::Class writes name
their result class only when the chain shows `->model(...)` or
`->resultset(...)`; a row handed back by a helper carries no type. `open` with
its mode in a variable is not classified as a write.

Two shapes are worth knowing about because they look covered and are not. A
Catalyst action that stashes a row and then acts on the stash -- the most common
way Catalyst deletes anything, `$c->stash(row =>
$c->model('DB::Row')->find($id));` followed by `$c->stash->{row}->delete` -- is
reported read-only: the row is a stash value with no type, so the `find` is a
read the analyzer can name and the `delete` on it is a call it cannot. A Dancer2
route given as a code reference (`get '/x' => \&handler`) produces no entry point
at all; only the `sub { ... }` form is read.

A file that does not parse is reported with `parse_error` and the run
continues. Across the public repositories tested that is 0-3% of files, nearly
all of them template skeletons carrying `[% %]` placeholders in a `.pm`. Perl
test files under `t/` are analyzed like any other Perl, because the walker only
knows the `tests`/`test`/`spec` directory names; pass `--exclude 't/**'` on a
CPAN-style repository. As everywhere else, "read-only" means no write was
found.

## Extending it

Language analyzers implement a two-member protocol
(`analysis/analyzers/base.py`: `languages` and `analyze(source, text) -> FileResult`);
side-effect rules are plain functions in each analyzer
(`classify_call` / `classify_js_call` / `classify_ruby_call` / `classify_perl_call`); risk rules live in
`analysis/risk/rules.py`.
See [CONTRIBUTING.md](../CONTRIBUTING.md) and
[good-first-issues.md](good-first-issues.md).
