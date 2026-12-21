from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import scala
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile, route_table_language

pytestmark = pytest.mark.skipif(
    not scala.available(), reason="tree-sitter-scala optional dependency is not installed"
)

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def analyze(tmp_path: Path, rel: str, text: str, language: str = "scala"):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language=language)
    return scala.ScalaAnalyzer().analyze(source, text)


def routes(tmp_path: Path, text: str):
    result = analyze(tmp_path, "conf/routes", text, language="play_routes")
    return {(e.method, e.path): e.handler for e in result.entry_points}


def entry_points(tmp_path: Path, text: str):
    result = analyze(tmp_path, "src/main/scala/Routes.scala", text)
    return {(e.method, e.path): e for e in result.entry_points}


def effects(tmp_path: Path, text: str):
    result = analyze(tmp_path, "src/main/scala/Repo.scala", text)
    return [
        (e.kind, e.op, e.detail, e.verb)
        for function in result.module.functions
        for e in function.side_effects
    ]


def test_scala_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".scala"] == "scala"
    assert LANGUAGE_BY_EXT[".sbt"] == "scala"


def test_play_route_table_is_recognised_by_name_and_place():
    assert route_table_language("conf/routes") == "play_routes"
    assert route_table_language("conf/admin.routes") == "play_routes"
    assert route_table_language("app/routes") is None  # Play keeps them in conf/
    assert route_table_language("conf/routes.rb") is None


def test_availability_is_boolean():
    assert isinstance(scala.available(), bool)


def test_play_routes_parse_verbs_paths_and_handlers(tmp_path: Path):
    found = routes(
        tmp_path,
        """# the shop
GET     /orders/:id            controllers.OrdersController.show(id: Long)
POST    /orders                controllers.OrdersController.create
DELETE  /orders/:id            controllers.OrdersController.destroy(id: Long)
+       nocsrf
GET     /items/$id<[0-9]+>     controllers.ItemsController.show(id: Long)
GET     /assets/*file          controllers.Assets.at(file: String)
""",
    )
    assert found == {
        ("GET", "/orders/{id}"): "controllers.OrdersController.show",
        ("POST", "/orders"): "controllers.OrdersController.create",
        ("DELETE", "/orders/{id}"): "controllers.OrdersController.destroy",
        ("GET", "/items/{id}"): "controllers.ItemsController.show",
        ("GET", "/assets/{file...}"): "controllers.Assets.at",
    }


def test_play_route_params_are_typed_and_defaults_are_not_inputs(tmp_path: Path):
    result = analyze(
        tmp_path,
        "conf/routes",
        """GET  /orders/:id   controllers.OrdersController.show(id: Long, page: Int)
GET  /assets/*file  controllers.Assets.versioned(path="/public", file: Asset)
""",
        language="play_routes",
    )
    show = next(e for e in result.entry_points if e.path == "/orders/{id}")
    assert [(p.name, p.type, p.location) for p in show.params] == [
        ("id", "Long", "path"),
        ("page", "Int", None),
    ]
    assets = next(e for e in result.entry_points if e.path.startswith("/assets"))
    assert [p.name for p in assets.params] == ["file"]  # `path = "/public"` is the route's own


def test_play_injected_controller_and_route_include(tmp_path: Path):
    result = analyze(
        tmp_path,
        "conf/routes",
        """GET   /health  @controllers.HealthController.index
->    /api     api.Routes
""",
        language="play_routes",
    )
    assert [e.handler for e in result.entry_points] == ["controllers.HealthController.index"]
    assert [(m.prefix, m.target, m.line) for m in result.mounts] == [("/api", "conf/api", 2)]


def test_unparsable_route_line_is_reported_not_fatal(tmp_path: Path):
    result = analyze(
        tmp_path,
        "conf/routes",
        """GET   /orders  controllers.OrdersController.index
FETCH /orders  controllers.OrdersController.index
GET   /broken
""",
        language="play_routes",
    )
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/orders")]
    assert "2 line(s)" in result.module.parse_error
    assert "lines 2, 3" in result.module.parse_error


def test_akka_path_directives_compose_a_route(tmp_path: Path):
    found = entry_points(
        tmp_path,
        """package api
class Routes {
  val routes = pathPrefix("orders") {
    concat(
      path(JavaUUID) { id => get { complete(1) } },
      pathEnd { post { complete(2) } },
      path(JavaUUID / "cancel") { id => delete { complete(3) } }
    )
  } ~ path("health") { get { complete("ok") } }
}
""",
    )
    assert set(found) == {
        ("GET", "/orders/{id}"),
        ("POST", "/orders"),
        ("DELETE", "/orders/{id}/cancel"),
        ("GET", "/health"),
    }


def test_akka_auth_directives_wrap_the_routes_they_enclose(tmp_path: Path):
    found = entry_points(
        tmp_path,
        """class Routes {
  val routes = path("admin") {
    authenticateBasic("realm", auth) { user => get { complete(1) } }
  } ~ path("open") { post { complete(2) } }
}
""",
    )
    assert found[("GET", "/admin")].middleware == ["authenticateBasic"]
    assert found[("POST", "/open")].middleware == []


def test_akka_route_inputs(tmp_path: Path):
    found = entry_points(
        tmp_path,
        """class Routes {
  val routes = path("orders") {
    parameters("page", "size") { (page, size) =>
      entity(as[Order]) { order =>
        headerValueByName("X-Tenant") { tenant =>
          cookie("session") { _ =>
            post { complete(1) }
          }
        }
      }
    }
  }
}
""",
    )
    params = {(p.name, p.location) for p in found[("POST", "/orders")].params}
    assert ("page", "query") in params
    assert ("size", "query") in params
    assert ("body", "body") in params
    assert ("X-Tenant", "header") in params
    assert ("session", "cookie") in params


def test_route_without_a_method_directive_is_any(tmp_path: Path):
    found = entry_points(tmp_path, 'class R { val r = path("x") { complete(1) } }')
    assert set(found) == {("ANY", "/x")}


def test_slick_effects(tmp_path: Path):
    found = effects(
        tmp_path,
        """package repo
class OrdersRepository(db: Database) {
  private val orders = TableQuery[Orders]
  def find(id: Long) = db.run(orders.filter(_.id === id).result)
  def insert(o: Order) = db.run(orders += o)
  def update(o: Order) = db.run(orders.filter(_.id === o.id).update(o))
  def remove(id: Long) = db.run(orders.filter(_.id === id).delete)
}
""",
    )
    assert ("db", "read", "orders", "select") in found
    assert ("db", "write", "orders", "insert") in found
    assert ("db", "write", "orders", "update") in found
    assert ("db", "write", "orders", "delete") in found


def test_anorm_and_doobie_sql_strings(tmp_path: Path):
    found = effects(
        tmp_path,
        """package repo
class ReportRepository(db: Database, xa: Transactor[IO]) {
  def totals() = SQL"select status, sum(total) from orders group by status".as(parser.*)
  def archive(id: Long) = SQL("insert into archived_orders(id) values ({id})").on("id" -> id).executeInsert()
  def doobieFind(id: Long) = sql"select id from orders where id = $id".query[Order].to[List].transact(xa)
  def doobieDelete(id: Long) = sql"delete from orders where id = $id".update.run.transact(xa)
}
""",
    )
    assert ("db", "read", "orders", "SELECT") in found
    assert ("db", "write", "archived_orders", "INSERT") in found
    assert ("db", "write", "orders", "DELETE") in found


def test_quill_queries(tmp_path: Path):
    found = effects(
        tmp_path,
        """package repo
class OrderRepository(ctx: H2Context) {
  def all() = ctx.run(quote(query[Order]))
  def purge(id: String) = ctx.run(quote(query[Order].filter(_.id == lift(id)).delete))
}
""",
    )
    assert ("db", "read", "Order", "select") in found
    assert ("db", "write", "Order", "delete") in found


def test_outbound_effects(tmp_path: Path):
    found = effects(
        tmp_path,
        """package service
import com.stripe.model.Refund
class Notifier(producer: KafkaProducer[String, String], mailer: MailerClient, ws: WSClient) {
  def notify(request: OrderRequest) =
    producer.send(new ProducerRecord[String, String]("order-events", request.id, request.toString))
  def mail(to: String) = mailer.send(Email("digest", "shop@example.com", Seq(to), body = "hi"))
  def hook() = ws.url("https://hooks.example.com/refund").post("{}")
  def charge() = Refund.create(params)
  def fetch() = Http().singleRequest(HttpRequest(uri = "https://api.example.com/orders", method = HttpMethods.GET))
}
""",
    )
    assert ("queue", "write", "order-events", "send") in found
    assert ("email", "write", "", "send") in found
    assert ("http_out", "write", "https://hooks.example.com/refund", "post") in found
    assert ("payment", "write", "stripe", "create") in found
    assert ("http_out", "read", "https://api.example.com/orders", "singleRequest") in found


def test_play_action_builder_becomes_middleware(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/OrdersController.scala",
        """package controllers
class OrdersController {
  def show(id: Long) = Action { Ok(id) }
  def refund(id: Long) = SecuredAction.async { Future.successful(NoContent) }
}
""",
    )
    decorators = {f.qualname: f.decorators for f in result.module.functions}
    assert decorators["OrdersController.show"] == ["Action"]
    assert decorators["OrdersController.refund"] == ["SecuredAction"]


def test_calls_are_qualified_by_the_receivers_declared_type(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/OrdersController.scala",
        """package controllers
class OrdersController(orders: OrderRepository) {
  def show(id: Long) = orders.find(id)
}
""",
    )
    calls = {f.qualname: f.calls for f in result.module.functions}
    assert calls["OrdersController.show"] == ["OrderRepository.find"]


def test_a_wildcard_import_still_resolves_a_call(tmp_path: Path):
    """`import models._` names no file, so a call resolves by the type the
    receiver was declared with: a write behind it must not look read-only."""
    (tmp_path / "app" / "models").mkdir(parents=True)
    (tmp_path / "app" / "controllers").mkdir(parents=True)
    (tmp_path / "conf").mkdir()
    (tmp_path / "app" / "models" / "ComputerRepository.scala").write_text(
        """package models
import anorm._
class ComputerRepository(db: Database) {
  def delete(id: Long): Unit =
    db.withConnection { implicit c => SQL("delete from computer where id = {id}").on("id" -> id).executeUpdate() }
}
"""
    )
    (tmp_path / "app" / "controllers" / "HomeController.scala").write_text(
        """package controllers
import models._
class HomeController(repo: ComputerRepository) {
  def delete(id: Long) = repo.delete(id)
}
"""
    )
    (tmp_path / "conf" / "routes").write_text(
        "POST  /computers/:id/delete  controllers.HomeController.delete(id: Long)\n"
    )
    analysis = run_analysis(tmp_path)
    flow = next(f for f in analysis.flows if f.path == "/computers/{id}/delete")
    assert flow.risk == "high_risk"
    assert any(step.effect_kind == "db" and step.op == "write" for step in flow.steps)


def test_a_file_that_does_not_parse_is_reported_not_fatal(tmp_path: Path):
    result = analyze(
        tmp_path,
        "src/main/scala/Broken.scala",
        """package api
class Routes {
  val routes = path("orders" { get { complete(1) } }
  def ok() = db.run(orders += order)
}
""",
    )
    assert result.module.parse_error
    assert "tree-sitter reported syntax errors" in result.module.parse_error
    assert any(f.qualname.endswith("ok") for f in result.module.functions)


def test_play_fixture_flows():
    analysis = run_analysis(FIXTURES / "play_shop")
    flows = {(f.method, f.path): f for f in analysis.flows}
    assert "play" in analysis.summary.frameworks

    refund = flows[("POST", "/orders/{id}/refund")]
    assert refund.risk == "high_risk"
    assert refund.authenticated is True
    assert any("stripe" in r.text for r in refund.reasons)
    assert all(r.where for r in refund.reasons if r.level != "info")

    destroy = flows[("POST", "/admin/orders/{id}/delete")]
    assert destroy.risk == "high_risk"
    assert destroy.authenticated is False
    assert any("no authentication" in r.text for r in destroy.reasons)

    show = flows[("GET", "/orders/{id}")]
    assert show.risk == "read_only"
    assert any(step.effect_kind == "db" and step.op == "read" for step in show.steps)


def test_akka_fixture_flows():
    analysis = run_analysis(FIXTURES / "akka_shop")
    flows = {(f.method, f.path): f for f in analysis.flows}
    assert {"akka-http", "pekko-http"} <= set(analysis.summary.frameworks)

    cancel = flows[("DELETE", "/orders/{id}/cancel")]
    assert cancel.risk == "high_risk"
    assert cancel.authenticated is True
    assert cancel.middleware == ["authenticateOAuth2"]

    purge = flows[("DELETE", "/admin/orders/{id}")]
    assert purge.risk == "high_risk"
    assert purge.authenticated is False

    digest = flows[("POST", "/admin/digest")]
    assert digest.risk == "high_risk"  # the mailer send inside the helper
    assert any(step.effect_kind == "email" for step in digest.steps)

    notify = flows[("POST", "/notifications/{channel}")]
    assert notify.risk == "low_risk_write"
    assert any(step.effect_kind == "queue" for step in notify.steps)
