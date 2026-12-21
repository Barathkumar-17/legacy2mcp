from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import javascript
from legacy2mcp.analysis.model import RISK_LEVELS, EntryPoint, SideEffect
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk import rules

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def _eff(kind, op, detail="", verb="x", call="lib.x"):
    return SideEffect(kind=kind, op=op, call=call, line=1, detail=detail, verb=verb)


@pytest.mark.parametrize(
    "effect, level",
    [
        (_eff("db", "read", "orders"), rules.READ_ONLY),
        (_eff("db", "write", "orders", "INSERT"), rules.LOW),
        (_eff("db", "write", "orders", "DELETE"), rules.HIGH),
        (_eff("db", "write", "Order", "destroy"), rules.HIGH),
        (_eff("db", "unknown"), rules.LOW),
        (_eff("payment", "write", "stripe"), rules.HIGH),
        (_eff("payment", "read", "stripe"), rules.READ_ONLY),
        (_eff("email", "write"), rules.HIGH),
        (_eff("http_out", "write", "https://x.example.com"), rules.HIGH),
        (_eff("http_out", "write", "/api/self"), rules.LOW),
        (_eff("http_out", "unknown", "https://x.example.com"), rules.LOW),
        (_eff("queue", "write"), rules.LOW),
        (_eff("file", "write", "out.csv", "open"), rules.LOW),
        (_eff("file", "write", "", "unlink"), rules.LOW),
        (_eff("auth", "write"), rules.HIGH),
        (_eff("auth", "read"), rules.READ_ONLY),
    ],
)
def test_classify_effect(effect, level):
    assert rules.classify_effect(effect)[0] == level


def test_entry_rules_and_auth():
    delete = EntryPoint(kind="http_route", framework="flask", handler="a::b", file="a.py", line=1,
                        name="DELETE /x", method="DELETE", path="/x")
    assert [r.level for r in rules.entry_reasons(delete, rules.READ_ONLY, "b")] == [rules.HIGH]
    post = EntryPoint(kind="http_route", framework="flask", handler="a::b", file="a.py", line=1,
                      name="POST /x", method="POST", path="/x", middleware=["src/mw.requireAuth"])
    assert "no write was detected" in rules.entry_reasons(post, rules.READ_ONLY, "b")[0].text
    assert rules.entry_reasons(post, rules.LOW, "b") == []
    assert rules.is_authenticated(post, False) is True
    cli = EntryPoint(kind="cli_command", framework="click", handler="a::b", file="a.py", line=1, name="cli x")
    assert rules.is_authenticated(cli, False) is None
    named = rules.entry_reasons(cli, rules.READ_ONLY, "cancel_order")
    assert named and named[0].level == rules.LOW


def _flow(analysis, flow_id):
    return next(f for f in analysis.flows if f.id == flow_id)


def test_flask_checkout_flow_is_ordered_and_high_risk():
    a = run_analysis(FIXTURES / "flask_shop")
    flow = _flow(a, "post-api-orders-order-id-checkout")
    assert flow.name == "Charge the customer's card and mark the order paid"
    assert flow.risk == rules.HIGH
    assert flow.authenticated is False
    labels = [(s.depth, s.kind, s.label) for s in flow.steps]
    assert labels == [
        (0, "enter", "POST /api/orders/{order_id}/checkout -> checkout"),
        (0, "effect", "reads Order"),
        (1, "call", "calls charge_card"),
        (1, "effect", "charges/changes via stripe"),
        (0, "effect", "writes database"),
        (1, "call", "calls send_receipt"),
        (1, "effect", "sends email via email"),
    ]
    assert {r.resource: r.op for r in flow.resources} == {
        "db": "write", "db:Order": "read", "email": "write", "payment:stripe": "write",
    }
    assert flow.functions == [
        "shop/orders.py::checkout", "shop/services/notify.py::send_receipt", "shop/services/payments.py::charge_card",
    ]


def test_async_work_is_followed_and_marked_background():
    flow = _flow(run_analysis(FIXTURES / "flask_shop"), "post-api-orders")
    async_steps = [s for s in flow.steps if s.kind == "async"]
    assert [s.label for s in async_steps] == ["enqueues sync_inventory to run in the background"]
    assert any(s.label.endswith("(background)") and s.effect_kind == "http_out" for s in flow.steps)


def test_summary_counts_risk_levels():
    a = run_analysis(FIXTURES / "django_clinic")
    assert a.summary.flows == len(a.flows) == 7
    assert sum(a.summary.risk.values()) == 7
    assert set(a.summary.risk) == set(RISK_LEVELS)


def test_django_method_branches_keep_get_read_only():
    a = run_analysis(FIXTURES / "django_clinic")
    assert _flow(a, "get-api-appointments-pk").risk == rules.READ_ONLY
    assert _flow(a, "put-api-appointments-pk").risk == rules.LOW


@pytest.mark.skipif(not javascript.available(), reason="tree-sitter not installed")
def test_next_switch_branches_and_express_auth():
    nxt = run_analysis(FIXTURES / "nextjs_shop")
    assert _flow(nxt, "get-api-products-id").risk == rules.READ_ONLY
    assert _flow(nxt, "delete-api-products-id").risk == rules.HIGH
    exp = run_analysis(FIXTURES / "express_store")
    pay = _flow(exp, "post-api-orders-id-pay")
    assert pay.authenticated is True and pay.risk == rules.HIGH
    assert "src/middleware/auth.requireAuth" in pay.middleware


def test_recursion_is_cut_with_seen_steps(tmp_path):
    (tmp_path / "app.py").write_text(textwrap.dedent('''
        from flask import Flask
        app = Flask(__name__)

        def a():
            b()

        def b():
            a()

        @app.get("/loop")
        def loop():
            a()
    '''))
    analysis = run_analysis(tmp_path)
    flow = analysis.flows[0]
    assert [s.kind for s in flow.steps] == ["enter", "call", "call", "seen"]


def test_unresolved_handler_yields_empty_flow_with_note(tmp_path):
    (tmp_path / "urls.py").write_text(
        "from django.urls import path\nfrom thirdparty import views\n"
        "urlpatterns = [path('hook/', views.webhook)]\n"
    )
    (flow,) = run_analysis(tmp_path).flows
    assert flow.steps == [] and flow.handler == "thirdparty.views.webhook"
    assert flow.reasons[0].level == "info" and "could not be resolved" in flow.reasons[0].text


def test_login_is_not_counted_as_authenticated_but_token_checks_are(tmp_path):
    (tmp_path / "app.py").write_text(textwrap.dedent('''
        import jwt
        from flask import Flask, request
        from flask_login import login_user
        app = Flask(__name__)

        @app.post("/login")
        def login():
            user = User.query.filter_by(name=request.form["name"]).first()
            if user.check_password(request.form["password"]):
                login_user(user)

        @app.post("/api/things")
        def make_thing():
            claims = jwt.decode(request.headers["Authorization"], "k")
            db.session.add(Thing())
    '''))
    flows = {f.id: f for f in run_analysis(tmp_path).flows}
    assert flows["post-login"].authenticated is None  # public by design: not flagged
    assert flows["post-api-things"].authenticated is True


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))


def test_fastapi_include_router_prefix(tmp_path):
    _write(tmp_path, {
        "app/__init__.py": "",
        "app/routers/__init__.py": "",
        "app/routers/invoices.py": """
            from fastapi import APIRouter
            router = APIRouter(prefix="/invoices")

            @router.get("/{invoice_id}")
            def get_invoice(invoice_id: int): ...
        """,
        "app/routers/users.py": """
            from fastapi import APIRouter
            router = APIRouter()

            @router.get("/users")
            def list_users(): ...
        """,
        "app/main.py": """
            from fastapi import APIRouter, FastAPI
            from app.routers import invoices
            from .routers.users import router as users_router

            app = FastAPI()
            local = APIRouter()

            @local.get("/ping")
            def ping(): ...

            @app.get("/health")
            def health(): ...

            app.include_router(invoices.router, prefix="/v1")
            app.include_router(router=users_router, prefix="/api")
            app.include_router(local, prefix="/v2")
        """,
    })
    paths = sorted(ep.name for ep in run_analysis(tmp_path).entry_points)
    assert paths == ["GET /api/users", "GET /health", "GET /v1/invoices/{invoice_id}", "GET /v2/ping"]


def test_nestjs_global_prefix_applies_across_files(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";
            import { AppModule } from "./app.module";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);
                app.setGlobalPrefix("api");
            }
        """,
        "src/app.module.ts": """
            export class AppModule {}
        """,
        "src/orders.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller("orders")
            export class OrdersController {
                @Get()
                findAll() {
                    return [];
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == ["GET /api/orders"]

def test_nestjs_global_prefix_applies_unconditionally(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);
                app.setGlobalPrefix("api");
            }
        """,
        "src/orders.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller("api/orders")
            export class OrdersController {
                @Get()
                findAll() {
                    return [];
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == ["GET /api/api/orders"]


def test_nestjs_global_prefix_applies_to_root_route(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);
                app.setGlobalPrefix("api");
            }
        """,
        "src/health.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller()
            export class HealthController {
                @Get()
                health() {
                    return { status: "ok" };
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == ["GET /api"]

def test_nestjs_global_prefix_respects_exclusions(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";
            import { RequestMethod } from "@nestjs/common";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);

                app.setGlobalPrefix("api", {
                    exclude: [
                        "health",
                        { path: "metrics", method: RequestMethod.GET },
                    ],
                });
            }
        """,
        "src/app.module.ts": """
            export class AppModule {}
        """,
        "src/status.controller.ts": """
            import { Controller, Get, Post } from "@nestjs/common";

            @Controller()
            export class StatusController {
                @Get("health")
                health() {
                    return { status: "ok" };
                }

                @Get("metrics")
                getMetrics() {
                    return {};
                }

                @Post("metrics")
                postMetrics() {
                    return {};
                }

                @Get("orders")
                getOrders() {
                    return [];
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == [
        "GET /api/orders",
        "GET /health",
        "GET /metrics",
        "POST /api/metrics",
    ]

def test_nestjs_global_prefix_skips_dynamic_exclusions(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);

                app.setGlobalPrefix("api", {
                    exclude: [process.env.HEALTH_PATH],
                });
            }
        """,
        "src/app.module.ts": """
            export class AppModule {}
        """,
        "src/orders.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller("orders")
            export class OrdersController {
                @Get()
                findAll() {
                    return [];
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == ["GET /orders"]

def test_nestjs_global_prefix_skips_conflicting_configurations(tmp_path):
    _write(tmp_path, {
        "src/main.ts": """
            import { NestFactory } from "@nestjs/core";

            async function bootstrap() {
                const app = await NestFactory.create(AppModule);
                app.setGlobalPrefix("api");

                const adminApp = await NestFactory.create(AdminModule);
                adminApp.setGlobalPrefix("admin");
            }
        """,
        "src/app.module.ts": """
            export class AppModule {}
        """,
        "src/orders.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller("orders")
            export class OrdersController {
                @Get()
                findAll() {
                    return [];
                }
            }
        """,
    })

    paths = sorted(
        ep.name for ep in run_analysis(tmp_path).entry_points
    )

    assert paths == ["GET /orders"]

def test_fastapi_nested_include_router_prefix(tmp_path):
    _write(tmp_path, {
        "users.py": """
            from fastapi import APIRouter
            router = APIRouter(prefix="/users")

            @router.get("/me")
            def me(): ...
        """,
        "api.py": """
            from fastapi import APIRouter
            import users
            api = APIRouter(prefix="/api")
            api.include_router(users.router)

            @api.get("/status")
            def status(): ...
        """,
        "main.py": """
            from fastapi import FastAPI
            import api
            import settings
            app = FastAPI()
            app.include_router(api.api, prefix="/v1")
            app.include_router(api.api, prefix=settings.PREFIX)
        """,
    })
    paths = sorted(ep.name for ep in run_analysis(tmp_path).entry_points)
    assert paths == ["GET /v1/api/status", "GET /v1/api/users/me"]


def test_fastapi_include_router_prefixes_only_that_router(tmp_path):
    _write(tmp_path, {
        "views.py": """
            from fastapi import APIRouter
            auth_router = APIRouter()
            user_router = APIRouter()

            @auth_router.post("/login")
            def login(): ...

            @user_router.get("/{user_id}")
            def get_user(user_id: int): ...
        """,
        "api.py": """
            from fastapi import FastAPI
            from views import auth_router, user_router
            app = FastAPI()
            app.include_router(auth_router, prefix="/auth")
            app.include_router(user_router, prefix="/users")
        """,
    })
    paths = sorted(ep.name for ep in run_analysis(tmp_path).entry_points)
    assert paths == ["GET /users/{user_id}", "POST /auth/login"]


def test_fastapi_include_router_chains_within_a_file(tmp_path):
    _write(tmp_path, {
        "api.py": """
            from fastapi import APIRouter
            sub = APIRouter()
            api = APIRouter()

            @sub.get("/s")
            def s(): ...

            api.include_router(sub, prefix="/sub")
        """,
        "main.py": """
            from fastapi import APIRouter, FastAPI
            import api
            app = FastAPI()
            a = APIRouter()
            b = APIRouter()
            c = APIRouter()

            @c.get("/x")
            def x(): ...

            @b.get("/y")
            def y(): ...

            b.include_router(c, prefix="/c")
            a.include_router(b, prefix="/b")
            app.include_router(a, prefix="/a")
            app.include_router(api.api, prefix="/v1")
        """,
    })
    paths = sorted(ep.name for ep in run_analysis(tmp_path).entry_points)
    assert paths == ["GET /a/b/c/x", "GET /a/b/y", "GET /v1/sub/s"]


def test_fastapi_include_router_skips_other_decorators(tmp_path):
    _write(tmp_path, {
        "main.py": """
            from fastapi import APIRouter, FastAPI
            from cachelib import cache
            app = FastAPI()
            router = APIRouter()

            @cache.get("key")
            @router.post("/b")
            def b(): ...

            app.include_router(router, prefix="/p")
        """,
    })
    assert "POST /p/b" in [ep.name for ep in run_analysis(tmp_path).entry_points]


def test_argparse_params_survive_handler_resolution(tmp_path):
    (tmp_path / "cli.py").write_text(textwrap.dedent("""
        import argparse
        from commands import export

        sub = argparse.ArgumentParser().add_subparsers()
        p = sub.add_parser("export")
        p.add_argument("path")
        p.set_defaults(func=export)
    """))
    (tmp_path / "commands.py").write_text("def export(args): ...\n")
    (ep,) = run_analysis(tmp_path).entry_points
    assert (ep.handler, [p.name for p in ep.params]) == ("commands.py::export", ["path"])


def test_commands_on_different_groups_get_their_own_flow_ids(tmp_path):
    (tmp_path / "cli.py").write_text(textwrap.dedent("""
        import click

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps_cli():
            pass

        @cli.group("secrets")
        def secrets_cli():
            pass

        @apps_cli.command(name="list")
        def list_apps():
            pass

        @secrets_cli.command(name="list")
        def list_secrets():
            pass
    """))
    a = run_analysis(tmp_path)
    assert sorted((f.id, f.name) for f in a.flows) == [
        ("cli-apps-list", "cli apps list"),
        ("cli-secrets-list", "cli secrets list"),
    ]


def test_group_renamed_in_another_file_keeps_its_same_file_name(tmp_path):
    # Only same-file groups are read for now (#184): the add_command in
    # main.py is not followed yet. The cross-file PR decides what this becomes.
    (tmp_path / "cli.py").write_text(textwrap.dedent("""
        import click

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps_cli():
            pass

        @apps_cli.command(name="list")
        def list_apps():
            pass
    """))
    (tmp_path / "main.py").write_text(textwrap.dedent("""
        import click
        from cli import apps_cli

        @click.group()
        def root():
            pass

        root.add_command(apps_cli, "x")
    """))
    a = run_analysis(tmp_path)
    assert [(f.id, f.name) for f in a.flows] == [("cli-apps-list", "cli apps list")]


def _nest_project(tmp_path, exclude: str):
    _write(tmp_path, {
        "src/main.ts": f"""
            import {{ NestFactory }} from "@nestjs/core";
            import {{ RequestMethod }} from "@nestjs/common";

            async function bootstrap() {{
                const app = await NestFactory.create(AppModule);
                app.setGlobalPrefix("api", {{ exclude: [{exclude}] }});
            }}
        """,
        "src/app.module.ts": "export class AppModule {}\n",
        "src/users.controller.ts": """
            import { Controller, Get } from "@nestjs/common";

            @Controller("users")
            export class UsersController {
                @Get(":id")
                getUser() {
                    return {};
                }

                @Get()
                listUsers() {
                    return [];
                }
            }
        """,
    })
    return sorted(ep.name for ep in run_analysis(tmp_path).entry_points)


def test_nestjs_global_prefix_exclusion_matches_a_route_param(tmp_path):
    # NestJS writes the excluded route as `users/:id`; the entry point is `/users/{id}`.
    paths = _nest_project(tmp_path, '{ path: "users/:id", method: RequestMethod.GET }')
    assert paths == ["GET /api/users", "GET /users/{id}"]


def test_nestjs_global_prefix_with_a_wildcard_exclusion_is_left_unapplied(tmp_path):
    # Wildcard and regex excludes aren't matched, so no route is prefixed rather than guessed.
    paths = _nest_project(tmp_path, '"users/(.*)"')
    assert paths == ["GET /users", "GET /users/{id}"]
