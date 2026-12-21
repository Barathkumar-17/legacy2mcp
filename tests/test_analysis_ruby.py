from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import ruby
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

pytestmark = pytest.mark.skipif(
    not ruby.available(), reason="tree-sitter-ruby optional dependency is not installed"
)


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="ruby")
    return ruby.RubyAnalyzer().analyze(source, text)


def routes(tmp_path: Path, text: str):
    result = analyze(tmp_path, "config/routes.rb", text)
    return {(e.method, e.path): e.handler for e in result.entry_points}


def test_ruby_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".rb"] == LANGUAGE_BY_EXT[".rake"] == "ruby"


def test_availability_is_boolean():
    assert isinstance(ruby.available(), bool)


def test_resources_expand_to_the_standard_actions(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, only: [:index, :show, :create]
end
""",
    )
    assert found == {
        ("GET", "/orders"): "OrdersController.index",
        ("GET", "/orders/{id}"): "OrdersController.show",
        ("POST", "/orders"): "OrdersController.create",
    }


def test_resource_except_and_singular_resource(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, except: [:destroy]
  resource :profile, only: [:show, :update]
end
""",
    )
    assert ("DELETE", "/orders/{id}") not in found
    assert ("PATCH", "/orders/{id}") in found
    assert ("PUT", "/orders/{id}") in found
    assert found[("GET", "/profile")] == "ProfilesController.show"
    assert found[("PATCH", "/profile")] == "ProfilesController.update"


def test_namespace_scope_and_nested_resources(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  namespace :admin do
    resources :reports, only: [:index]
  end
  scope "/api" do
    resources :posts, only: [:index] do
      resources :comments, only: [:index, :create]
    end
  end
  get "/health", to: "health#check"
  get "/legacy" => "legacy#show"
end
""",
    )
    assert found[("GET", "/admin/reports")] == "Admin::ReportsController.index"
    assert found[("GET", "/api/posts")] == "PostsController.index"
    assert found[("GET", "/api/posts/{post_id}/comments")] == "CommentsController.index"
    assert found[("POST", "/api/posts/{post_id}/comments")] == "CommentsController.create"
    assert found[("GET", "/health")] == "HealthController.check"
    assert found[("GET", "/legacy")] == "LegacyController.show"


def test_member_and_collection_blocks(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  resources :orders, only: [] do
    member do
      post :refund
    end
    collection do
      get :search
    end
    get :preview, on: :member
  end
end
""",
    )
    assert found[("POST", "/orders/{id}/refund")] == "OrdersController.refund"
    assert found[("GET", "/orders/search")] == "OrdersController.search"
    assert found[("GET", "/orders/{id}/preview")] == "OrdersController.preview"


def test_redirect_routes_are_not_entry_points(tmp_path: Path):
    found = routes(
        tmp_path,
        """Rails.application.routes.draw do
  get "/old", to: redirect("/new")
end
""",
    )
    assert found == {}


def test_controller_records_filters_as_middleware(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  before_action :authenticate_user!
  before_action :set_order, only: [:show]
  skip_before_action :authenticate_user!, only: [:create]

  def index
    Order.all
  end

  def show
    @order = Order.find(params[:id])
  end

  def create
    Order.create!(params[:order])
  end
end
""",
    )
    decorators = {f.qualname: f.decorators for f in result.module.functions}
    assert decorators["OrdersController.index"] == ["authenticate_user!"]
    assert decorators["OrdersController.show"] == ["authenticate_user!", "set_order"]
    assert decorators["OrdersController.create"] == []
    assert result.module.name == "OrdersController"
    assert result.module.exports["show"] == "OrdersController.show"


def test_side_effects_cover_the_documented_kinds(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/services/refund_service.rb",
        """class RefundService
  def refund(order)
    Stripe::Refund.create(payment_intent: order.payment_intent)
    order.update!(status: "refunded")
    OrderMailer.receipt(order).deliver_later
    RefundJob.perform_later(order.id)
    Net::HTTP.post(URI("https://hooks.example.com/x"), "{}")
    File.write("/tmp/refunds.log", "x")
    sign_in(order.user)
    AuditLog.create!(event: "refund")
  end
end
""",
    )
    effects = {(e.kind, e.op) for f in result.module.functions for e in f.side_effects}
    assert ("payment", "write") in effects
    assert ("email", "write") in effects
    assert ("queue", "write") in effects
    assert ("http_out", "write") in effects
    assert ("file", "write") in effects
    assert ("auth", "write") in effects
    assert ("db", "write") in effects


def test_raw_sql_keeps_the_table_and_verb(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/models/report.rb",
        """class Report < ApplicationRecord
  def self.purge
    connection.execute("DELETE FROM reports WHERE stale = 1")
  end
end
""",
    )
    effects = [e for f in result.module.functions for e in f.side_effects]
    assert [(e.kind, e.op, e.detail, e.verb) for e in effects] == [("db", "write", "reports", "DELETE")]


def test_constant_receiver_resolves_through_a_service_object(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  def refund
    RefundService.new(@order).refund(params[:amount])
  end
end
""",
    )
    calls = {c for f in result.module.functions for c in f.calls}
    assert "RefundService.refund" in calls


def test_strong_params_and_plain_params(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/controllers/orders_controller.rb",
        """class OrdersController < ApplicationController
  def create
    Order.create!(params.require(:order).permit(:email, :amount_cents))
    AuditLog.create!(note: params[:note])
  end
end
""",
    )
    params = {p.name: p for p in result.module.functions[0].params}
    assert params["order"].required is True
    assert params["email"].location == "body"
    assert params["note"].location is None


def test_sinatra_routes_and_filters(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app.rb",
        """require "sinatra"

before do
  authenticate!
end

get "/items" do
  Item.all.to_json
end

post "/items/:id/refund" do
  Stripe::Refund.create(payment_intent: params[:intent])
end
""",
    )
    assert [e.name for e in result.entry_points] == ["GET /items", "POST /items/{id}/refund"]
    assert all(e.framework == "sinatra" for e in result.entry_points)
    assert result.entry_points[0].middleware == ["authenticate"]
    assert "sinatra" in result.frameworks
    handlers = {f.qualname: f for f in result.module.functions}
    assert handlers["<POST /items/{id}/refund>"].side_effects[0].kind == "payment"


def test_jobs_rake_tasks_and_schedules(tmp_path: Path):
    job = analyze(
        tmp_path,
        "app/jobs/nightly_sync_job.rb",
        """class NightlySyncJob < ApplicationJob
  def perform
    Order.where(synced: false).find_each { |order| InventorySync.new(order).call }
  end
end
""",
    )
    assert [(e.kind, e.framework, e.handler) for e in job.entry_points] == [
        ("message_handler", "activejob", "app/jobs/nightly_sync_job.rb::NightlySyncJob.perform"),
    ]

    sidekiq = analyze(
        tmp_path,
        "app/workers/hard_worker.rb",
        """class HardWorker
  include Sidekiq::Job

  def perform(id)
    SyncService.call(id)
  end
end
""",
    )
    assert sidekiq.entry_points[0].framework == "sidekiq"

    rake = analyze(
        tmp_path,
        "lib/tasks/maintenance.rake",
        """namespace :maintenance do
  task purge_carts: :environment do
    Cart.where("created_at < ?", 30.days.ago).delete_all
  end
end
""",
    )
    assert [(e.kind, e.name, e.handler) for e in rake.entry_points] == [
        ("cli_command", "rake maintenance:purge_carts", "lib/tasks/maintenance.rake::task maintenance:purge_carts"),
    ]
    assert rake.module.functions[0].side_effects[0].op == "write"

    schedule = analyze(
        tmp_path,
        "config/schedule.rb",
        """every 1.day, at: "3:00 am" do
  runner "Order.prune_abandoned"
end
""",
    )
    assert [(e.kind, e.framework, e.handler) for e in schedule.entry_points] == [
        ("scheduled_job", "whenever", "Order.prune_abandoned"),
    ]


def test_parse_failure_is_recorded_not_fatal(tmp_path: Path):
    result = analyze(
        tmp_path,
        "app/models/broken.rb",
        """class Broken < ApplicationRecord
  def total
    line_items.sum(
  end
end
""",
    )
    assert result.module.parse_error is not None
    assert result.module.language == "ruby"


def test_nothing_is_executed_and_the_pipeline_joins_the_service_object(tmp_path: Path):
    root = tmp_path / "shop"
    (root / "app" / "controllers").mkdir(parents=True)
    (root / "app" / "services").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "config" / "routes.rb").write_text(
        """Rails.application.routes.draw do
  resources :orders, only: [:index] do
    member do
      post :refund
    end
  end
end
"""
    )
    (root / "app" / "controllers" / "orders_controller.rb").write_text(
        """class OrdersController < ApplicationController
  before_action :authenticate_user!

  def index
    Order.all
  end

  def refund
    RefundService.new(Order.find(params[:id])).refund(params[:amount_cents])
  end
end
"""
    )
    (root / "app" / "services" / "refund_service.rb").write_text(
        """class RefundService
  def refund(amount_cents)
    Stripe::Refund.create(amount: amount_cents)
  end
end
"""
    )
    analysis = run_analysis(root)
    flows = {f.entry_name: f for f in analysis.flows}
    refund = flows["POST /orders/{id}/refund"]
    assert refund.risk == "high_risk"
    assert any("moves money" in reason.text for reason in refund.reasons)
    assert refund.authenticated is True
    assert any(step.kind == "call" and step.function.endswith("RefundService.refund") for step in refund.steps)
    assert flows["GET /orders"].risk == "read_only"
