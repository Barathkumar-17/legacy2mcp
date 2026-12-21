from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import elixir
from legacy2mcp.analysis.model import EntryPoint
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile


def test_elixir_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".ex"] == LANGUAGE_BY_EXT[".exs"] == "elixir"


def test_availability_is_boolean():
    assert isinstance(elixir.available(), bool)


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_extracts_functions_routes_and_ecto_effects(tmp_path: Path):
    text = """defmodule ShopWeb.Router do
  use Phoenix.Router
  pipeline :auth do
    plug :fetch_session
  end
  scope "/api" do
    pipe_through :auth
    get "/orders", OrderController, :index
  end
end

defmodule Shop.Orders do
  def update(order, attrs) do
    Repo.update(order)
  end
  defp load(id), do: Repo.get(Order, id)
end
"""
    source = SourceFile(path=tmp_path / "shop.ex", rel="lib/shop.ex", language="elixir")
    result = elixir.ElixirAnalyzer().analyze(source, text)
    assert {f.qualname for f in result.module.functions} >= {
        "Shop.Orders.update",
        "Shop.Orders.load",
    }
    update = next(
        function for function in result.module.functions if function.qualname.endswith(".update")
    )
    assert update.params[0].name == "order"
    assert update.side_effects[0].op == "write"
    assert result.entry_points[0].method == "GET"
    assert result.entry_points[0].path == "/api/orders"
    assert result.entry_points[0].middleware


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_guarded_function_and_nested_parameter_nodes(tmp_path: Path):
    source = SourceFile(tmp_path / "guarded.ex", "guarded.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Guarded do
  def handle({left, right}, %{id: id}, opts \\ [meta: %{active: true}]) when is_integer(left), do: id
end
""",
    )
    function = result.module.functions[0]
    assert function.qualname == "Guarded.handle"
    assert [param.name for param in function.params] == ["{left, right}", "%{id: id}", "opts"]
    assert function.line == 2


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_nested_scopes_and_pipeline_isolation(tmp_path: Path):
    source = SourceFile(tmp_path / "router.ex", "router.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Demo.Router do
  use Phoenix.Router
  scope "/api" do
    get "/open", PublicController, :show
    scope "/admin" do
      pipe_through [:auth, :browser]
      post "/orders", OrderController, :create
    end
    get "/still-open", PublicController, :show
  end
end
""",
    )
    routes = {entry.path: entry for entry in result.entry_points}
    assert "/api/admin/orders" in routes
    assert "/api/open" in routes and "/api/still-open" in routes
    assert routes["/api/admin/orders"].middleware == [
        "phoenix.pipeline:auth",
        "phoenix.pipeline:browser",
    ]
    assert routes["/api/open"].middleware == []
    assert routes["/api/still-open"].middleware == []


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_oban_requires_worker_module_and_perform_callback(tmp_path: Path):
    source = SourceFile(tmp_path / "worker.ex", "worker.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Worker do
  use Oban.Worker
  def perform(job), do: Repo.insert(job)
  def perform_later(job), do: Other.perform(job)
end
defmodule Other do
  def perform(job), do: job
end
""",
    )
    assert [(e.framework, e.handler) for e in result.entry_points] == [
        ("oban", "worker.ex::Worker.perform")
    ]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_effect_variants_are_classified_with_receiver_context(tmp_path: Path):
    source = SourceFile(tmp_path / "effects.ex", "effects.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Effects do
  alias Swoosh.Mailer, as: Outbound
  def run(id, url, path) do
    Repo.transaction(fn -> Repo.update(id) end)
    Req.get!(url)
    Req.post!(url, json: %{})
    Outbound.deliver(%{})
    Stripe.PaymentIntent.retrieve(id)
    Stripe.PaymentIntent.create!(%{})
    Stripe.Unrelated.create(id)
    File.touch(path)
    String.write(path)
    Repo.query("DELETE FROM accounts")
  end
end
""",
    )
    effects = result.module.functions[0].side_effects
    assert [(effect.kind, effect.op, effect.verb) for effect in effects] == [
        ("db", "write", "transaction"),
        ("db", "write", "update"),
        ("http_out", "read", "GET"),
        ("http_out", "write", "POST"),
        ("email", "write", "deliver"),
        ("payment", "read", "retrieve"),
        ("payment", "write", "create!"),
        ("file", "write", "touch"),
        ("db", "write", "DELETE"),
    ]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_broadway_callbacks_are_message_entry_points(tmp_path: Path):
    source = SourceFile(tmp_path / "consumer.ex", "consumer.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Consumer do
  use Broadway
  def handle_message(_, message, _), do: Repo.insert(message)
  def handle_batch(_, batch, _, _), do: batch
  def ordinary(message), do: message
end
""",
    )
    assert {(entry.kind, entry.handler) for entry in result.entry_points} == {
        ("message_handler", "consumer.ex::Consumer.handle_message"),
        ("message_handler", "consumer.ex::Consumer.handle_batch"),
    }


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_quantum_schedule_configuration_is_not_inferred(tmp_path: Path):
    source = SourceFile(tmp_path / "scheduler.ex", "scheduler.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Scheduler do
  use Quantum.Scheduler
  def jobs, do: [{"* * * * *", {Worker, :run, []}}]
end
""",
    )
    assert "quantum" in result.frameworks
    assert result.entry_points == []


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_fixture_traces_route_controller_service_and_side_effect_lines():
    fixture = Path(__file__).parent / "fixtures" / "analyze" / "phoenix_shop"
    analysis = run_analysis(fixture)
    flow = next(item for item in analysis.flows if item.entry_name == "POST /api/admin/orders")
    assert flow.risk == "high_risk"
    assert any("payments.ex::Shop.Payments.charge" in key for key in flow.functions)
    assert any(
        step.kind == "effect" and step.function.endswith("Shop.Payments.charge")
        for step in flow.steps
    )
    assert any(reason.where == "lib/shop/orders.ex:6" for reason in flow.reasons)
    assert any(reason.where == "lib/shop/payments.ex:2" for reason in flow.reasons)


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_public_and_private_zero_argument_functions_keep_calls_and_effects(tmp_path: Path):
    source = SourceFile(tmp_path / "orders.ex", "orders.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Orders do
  def list, do: Repo.all(Order)
  defp clear, do: Repo.delete_all(Order)
end
""",
    )
    funcs = {function.qualname: function for function in result.module.functions}
    assert funcs["Orders.list"].params == []
    assert funcs["Orders.list"].calls == ["Repo.all"]
    assert [(effect.kind, effect.op) for effect in funcs["Orders.list"].side_effects] == [
        ("db", "read")
    ]
    assert funcs["Orders.clear"].params == []
    assert [
        (effect.kind, effect.op, effect.verb) for effect in funcs["Orders.clear"].side_effects
    ] == [("db", "write", "delete_all")]
    (tmp_path / "router.ex").write_text(
        'defmodule Router do\n use Phoenix.Router\n get "/orders", Catalog, :list\nend\n'
    )
    (tmp_path / "catalog.ex").write_text(
        "defmodule Catalog do\n def list, do: Repo.all(Order)\nend\n"
    )
    analysis = run_analysis(tmp_path)
    flow = analysis.flows[0]
    assert flow.risk == "read_only"
    assert any(step.kind == "effect" and step.effect_kind == "db" for step in flow.steps)


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_quantum_static_config_resolves_scheduled_worker(tmp_path: Path):
    config = tmp_path / "config" / "config.exs"
    config.parent.mkdir()
    config.write_text(
        'config :demo, Demo.Scheduler, jobs: [{"* * * * *", {Demo.Worker, :run, []}}]\n'
    )
    worker = tmp_path / "lib" / "worker.ex"
    worker.parent.mkdir()
    worker.write_text(
        "defmodule Demo.Worker do\n  def run, do: Repo.update_all(Query, set: [active: true])\nend\n"
    )
    analysis = run_analysis(tmp_path)
    entry = next(item for item in analysis.entry_points if item.framework == "quantum")
    assert entry.kind == "scheduled_job"
    assert entry.handler == "lib/worker.ex::Demo.Worker.run"
    flow = next(item for item in analysis.flows if item.framework == "quantum")
    assert "lib/worker.ex::Demo.Worker.run" in flow.functions
    assert flow.risk == "low_risk_write"


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_quantum_dynamic_jobs_are_not_invented(tmp_path: Path):
    source = SourceFile(tmp_path / "config.exs", "config.exs", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        "config :demo, Demo.Scheduler, jobs: load_jobs()\n",
    )
    assert not result.entry_points


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_unauthenticated_write_fixture_traces_the_real_write():
    analysis = run_analysis(Path(__file__).parent / "fixtures" / "analyze" / "phoenix_shop")
    flow = next(item for item in analysis.flows if item.entry_name == "POST /api/orders/quick")
    assert flow.authenticated is False
    assert flow.risk == "low_risk_write"
    assert any(reason.where == "lib/shop/orders.ex:13" for reason in flow.reasons)


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_raw_sql_uses_leading_operation_and_supports_query_bang(tmp_path: Path):
    source = SourceFile(tmp_path / "sql.ex", "sql.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        r"""defmodule SQL do
  def reads do
    Ecto.Adapters.SQL.query("SELECT * FROM x")
    Ecto.Adapters.SQL.query!("INSERT INTO x SELECT * FROM y")
    Ecto.Adapters.SQL.query("UPDATE x SET a = (SELECT a FROM y)")
    Ecto.Adapters.SQL.query!("DELETE FROM x WHERE id IN (SELECT id FROM y)")
    Ecto.Adapters.SQL.query("CALL custom_work()")
    Ecto.Adapters.SQL.query("WITH deleted AS (DELETE FROM orders WHERE id = 10 RETURNING *) SELECT * FROM deleted")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT * FROM source) SELECT * FROM orders")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT 'DELETE FROM orders' AS note /* UPDATE orders */) SELECT * FROM orders -- DELETE FROM orders")
    Ecto.Adapters.SQL.query("SELECT $$DELETE FROM orders$$")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT * FROM source) DELETE FROM orders WHERE id = 10")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT 1 AS \"DELETE\") SELECT \"DELETE\" FROM orders")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT 1), changed AS (/* nested ((comment)) */ UPDATE orders SET active = false) SELECT * FROM changed")
    Ecto.Adapters.SQL.query("WITH orders AS (SELECT ((1 /* DELETE FROM unrelated */))) SELECT * FROM orders")
  end
end
""",
    )
    effects = result.module.functions[0].side_effects
    assert [(effect.op, effect.verb) for effect in effects] == [
        ("read", "SELECT"),
        ("write", "INSERT"),
        ("write", "UPDATE"),
        ("write", "DELETE"),
        ("unknown", "CALL"),
        ("write", "DELETE"),
        ("read", "SELECT"),
        ("read", "SELECT"),
        ("read", "SELECT"),
        ("write", "DELETE"),
        ("read", "SELECT"),
        ("write", "UPDATE"),
        ("read", "SELECT"),
    ]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_ecto_sql_queries_accept_repository_before_sql_argument(tmp_path: Path):
    source = SourceFile(tmp_path / "sql.ex", "sql.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule SQL do
  def run(repo) do
    Ecto.Adapters.SQL.query(repo, "SELECT * FROM accounts", [])
    Ecto.Adapters.SQL.query!(repo, "UPDATE accounts SET active = true", [])
  end
end
""",
    )
    assert [(effect.op, effect.verb) for effect in result.module.functions[0].side_effects] == [
        ("read", "SELECT"),
        ("write", "UPDATE"),
    ]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_unresolved_write_route_is_not_proposed_as_safe(tmp_path: Path):
    (tmp_path / "router.ex").write_text(
        'defmodule Router do\n use Phoenix.Router\n post "/unknown", MissingController, :create\nend\n'
    )
    analysis = run_analysis(tmp_path)
    flow = analysis.flows[0]
    proposal = analysis.tools[0]
    assert flow.risk == "low_risk_write"
    assert any("unresolved" in reason.text for reason in flow.reasons)
    assert proposal.safe is False
    assert proposal.include is False


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_scope_aliases_qualify_controller_and_nested_paths(tmp_path: Path):
    (tmp_path / "router.ex").write_text(
        """defmodule Router do
  use Phoenix.Router
  scope "/api", MyAppWeb do
    scope "/admin" do
      get "/orders", OrderController, :index
    end
  end
end
""",
    )
    controller_dir = tmp_path / "controllers"
    controller_dir.mkdir()
    (controller_dir / "orders.ex").write_text(
        "defmodule MyAppWeb.OrderController do\n def index(conn, _params), do: conn\nend\n"
    )
    result = run_analysis(tmp_path)
    assert result.entry_points[0].path == "/api/admin/orders"
    assert result.entry_points[0].handler == "controllers/orders.ex::MyAppWeb.OrderController.index"


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_route_like_calls_outside_phoenix_router_are_not_routes(tmp_path: Path):
    source = SourceFile(tmp_path / "ordinary.ex", "ordinary.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule Ordinary do
  def get(path, controller, action), do: {path, controller, action}
  def run, do: post("/internal", Controller, :create)
  def resources(path, controller), do: {path, controller}
end
""",
    )
    assert result.entry_points == []


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_conventional_web_router_use_extracts_routes_and_auth(tmp_path: Path):
    source = SourceFile(tmp_path / "router.ex", "router.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule MyAppWeb.Router do
  use MyAppWeb, :router
  pipeline :auth do
    plug MyAppWeb.Auth
  end
  scope "/api" do
    pipe_through :auth
    post "/orders", OrderController, :create
  end
end
""",
    )
    assert "phoenix" in result.frameworks
    assert [(entry.method, entry.path, entry.middleware) for entry in result.entry_points] == [
        ("POST", "/api/orders", ["phoenix.pipeline:auth"])
    ]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_function_clauses_aggregate_effects_and_source_lines(tmp_path: Path):
    source = SourceFile(tmp_path / "orders.ex", "orders.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule MyApp.Orders do
  def process(%{admin: true} = params) do
    Repo.delete_all(Order)
  end
  def process(params) do
    Repo.all(Order)
  end
end
""",
    )
    functions = [
        function
        for function in result.module.functions
        if function.qualname == "MyApp.Orders.process"
    ]
    assert len(functions) == 1
    assert [(effect.verb, effect.op, effect.line) for effect in functions[0].side_effects] == [
        ("delete_all", "write", 3),
        ("all", "read", 6),
    ]
    assert functions[0].line == 2 and functions[0].end_line == 7


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_different_arities_and_default_arguments_resolve_separately(tmp_path: Path):
    (tmp_path / "overloads.ex").write_text(
        r"""defmodule Target do
  def fetch(id), do: Repo.get(Order, id)
  def fetch(id, opts), do: Repo.all(Order)
  def search(id, opts \\ []), do: Repo.get(Order, id)
end
defmodule Caller do
  def one, do: Target.fetch(1)
  def two, do: Target.fetch(1, [])
  def default, do: Target.search(1)
end
"""
    )
    analysis = run_analysis(tmp_path)
    target = next(module for module in analysis.modules if module.name == "Target")
    target_functions = {function.qualname for function in target.functions}
    assert {
        "Target.fetch/1",
        "Target.fetch/2",
        "Target.search/1",
        "Target.search/2",
    } <= target_functions
    edges = {
        (edge.source.rsplit("::", 1)[-1], edge.target.rsplit("::", 1)[-1])
        for edge in analysis.graph.call_edges
    }
    assert ("Caller.one", "Target.fetch/1") in edges
    assert ("Caller.two", "Target.fetch/2") in edges
    assert ("Caller.default", "Target.search/1") in edges


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_route_traces_write_from_one_clause_of_helper(tmp_path: Path):
    (tmp_path / "router.ex").write_text(
        'defmodule Router do\n use Phoenix.Router\n post "/process", Controller, :create\nend\n'
    )
    (tmp_path / "controller.ex").write_text(
        "defmodule Controller do\n def create(conn, params), do: Orders.process(params)\nend\n"
    )
    (tmp_path / "orders.ex").write_text(
        """defmodule Orders do
  def process(%{admin: true} = params), do: Repo.delete_all(Order)
  def process(params), do: Repo.all(Order)
end
"""
    )
    analysis = run_analysis(tmp_path)
    flow = analysis.flows[0]
    assert flow.risk == "high_risk"
    assert any(function.endswith("Orders.process") for function in flow.functions)
    assert any(
        reason.where == "orders.ex:2" and reason.level == "high_risk" for reason in flow.reasons
    )


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_grouped_aliases_resolve_functions_and_ecto_repo(tmp_path: Path):
    (tmp_path / "orders.ex").write_text(
        """defmodule MyApp.Orders do
  alias MyApp.{Repo, Accounts}
  def list_orders, do: Repo.all(Order)
  def get_account(id), do: Accounts.get_account(id)
end
"""
    )
    (tmp_path / "accounts.ex").write_text(
        "defmodule MyApp.Accounts do\n def get_account(id), do: id\nend\n"
    )
    analysis = run_analysis(tmp_path)
    orders = next(module for module in analysis.modules if module.name == "MyApp.Orders")
    assert orders.imports["MyApp.Orders::Repo"] == "MyApp.Repo"
    assert orders.imports["MyApp.Orders::Accounts"] == "MyApp.Accounts"
    list_orders = next(
        function for function in orders.functions if function.qualname.endswith("list_orders")
    )
    assert [(effect.kind, effect.op) for effect in list_orders.side_effects] == [("db", "read")]
    assert any(
        edge.target.endswith("MyApp.Accounts.get_account") for edge in analysis.graph.call_edges
    )


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_aliases_are_isolated_between_modules_in_one_file(tmp_path: Path):
    source = SourceFile(tmp_path / "two.ex", "two.ex", "elixir")
    result = elixir.ElixirAnalyzer().analyze(
        source,
        """defmodule First do
  alias Req, as: Client
  def call(url), do: Client.get!(url)
end
defmodule Second do
  alias Stripe.PaymentIntent, as: Client
  def call(id), do: Client.create!(%{id: id})
end
""",
    )
    by_name = {function.qualname: function for function in result.module.functions}
    assert [effect.kind for effect in by_name["First.call"].side_effects] == ["http_out"]
    assert [effect.kind for effect in by_name["Second.call"].side_effects] == ["payment"]


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_module_scoped_imports_resolve_to_different_functions(tmp_path: Path):
    (tmp_path / "modules.ex").write_text(
        """defmodule ServiceA do
  def run, do: :a
end
defmodule ServiceB do
  def run, do: :b
end
defmodule CallerA do
  alias ServiceA, as: Target
  def call, do: Target.run()
end
defmodule CallerB do
  alias ServiceB, as: Target
  def call, do: Target.run()
end
"""
    )
    analysis = run_analysis(tmp_path)
    edges = {
        (edge.source.rsplit("::", 1)[-1], edge.target.rsplit("::", 1)[-1])
        for edge in analysis.graph.call_edges
    }
    assert edges == {("CallerA.call", "ServiceA.run"), ("CallerB.call", "ServiceB.run")}


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_unqualified_same_module_call_resolves_in_second_defmodule(tmp_path: Path):
    (tmp_path / "modules.ex").write_text(
        """defmodule First do
  def unrelated, do: :ok
end
defmodule Second do
  def main, do: helper()
  def helper, do: Repo.all(Order)
end
"""
    )
    analysis = run_analysis(tmp_path)
    edge = next(edge for edge in analysis.graph.call_edges if edge.source.endswith("Second.main"))
    assert edge.target.endswith("Second.helper")


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_phoenix_params_exclude_conn_and_keep_unknown_location(tmp_path: Path):
    (tmp_path / "router.ex").write_text(
        'defmodule Router do\n use Phoenix.Router\n get "/orders/:id", Orders, :show\nend\n'
    )
    (tmp_path / "orders.ex").write_text(
        "defmodule Orders do\n def show(conn, params, _request_meta), do: params\nend\n"
    )
    analysis = run_analysis(tmp_path)
    entry = analysis.entry_points[0]
    assert [(param.name, param.location) for param in entry.params] == [
        ("id", "path"),
        ("params", None),
    ]
    tool = next(item for item in analysis.tools if item.flow_id == analysis.flows[0].id)
    assert set(tool.input_schema["properties"]) == {"id", "params"}


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_bamboo_mailer_and_malformed_source_handling(tmp_path: Path):
    source = SourceFile(tmp_path / "mailer.ex", "mailer.ex", "elixir")
    analyzer = elixir.ElixirAnalyzer()
    mail = analyzer.analyze(
        source,
        "defmodule Shop.Mailer do\n def send(order), do: Bamboo.Mailer.deliver_now(order)\nend\n",
    )
    assert [(effect.kind, effect.op) for effect in mail.module.functions[0].side_effects] == [
        ("email", "write")
    ]
    broken = analyzer.analyze(source, "defmodule Broken do\n def run( do: Repo.insert(x)\nend\n")
    assert broken.module.parse_error


def test_entry_point_parameter_model_keeps_location_optional():
    entry = EntryPoint(
        kind="http_route", framework="phoenix", handler="x", file="x.ex", line=1, name="GET /x"
    )
    assert entry.params == []


@pytest.mark.skipif(
    not elixir.available(), reason="tree-sitter-elixir optional dependency is not installed"
)
def test_default_head_maps_omitted_arity_to_all_implementation_clauses(tmp_path: Path):
    (tmp_path / "router.ex").write_text(
        'defmodule Router do\n use Phoenix.Router\n post "/process", Controller, :create\nend\n'
    )
    (tmp_path / "controller.ex").write_text(
        "defmodule Controller do\n def create(conn, params), do: Orders.process()\nend\n"
    )
    (tmp_path / "orders.ex").write_text(
        r"""defmodule Orders do
  def process(params \\ %{})
  def process(%{admin: true} = params) do
    Repo.delete_all(Order)
  end
  def process(params) do
    Repo.all(Order)
  end
end
"""
    )

    analysis = run_analysis(tmp_path)
    orders = next(module for module in analysis.modules if module.name == "Orders")
    process_zero = next(fn for fn in orders.functions if fn.qualname == "Orders.process/0")
    process_one = next(fn for fn in orders.functions if fn.qualname == "Orders.process/1")
    for process in (process_zero, process_one):
        assert [(effect.verb, effect.op) for effect in process.side_effects] == [
            ("delete_all", "write"),
            ("all", "read"),
        ]
        assert [effect.line for effect in process.side_effects] == [4, 7]
    flow = next(flow for flow in analysis.flows if flow.method == "POST")
    assert flow.risk == "high_risk"
    assert any(name.endswith("Orders.process/0") for name in flow.functions)
    assert any(
        reason.where == "orders.ex:4" and reason.level == "high_risk" for reason in flow.reasons
    )


def test_missing_tree_sitter_elixir_is_safe(monkeypatch):
    from legacy2mcp.analysis.analyzers import default_analyzers

    monkeypatch.setattr(elixir, "tree_sitter", object())
    monkeypatch.setattr(elixir, "tree_sitter_elixir", None)
    assert not elixir.available()
    assert all(not isinstance(analyzer, elixir.ElixirAnalyzer) for analyzer in default_analyzers())
    with pytest.raises(RuntimeError, match="tree-sitter-elixir is not installed"):
        elixir.ElixirAnalyzer()
