from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers.python import PythonAnalyzer, module_name_for
from legacy2mcp.analysis.walk import SourceFile


def _analyze(rel: str, code: str):
    return PythonAnalyzer().analyze(SourceFile(path=Path(rel), rel=rel, language="python"), textwrap.dedent(code))


def _effects(result, qualname: str) -> list[tuple[str, str]]:
    func = next(f for f in result.module.functions if f.qualname == qualname)
    return [(e.kind, e.op) for e in func.side_effects]


def test_module_names():
    assert module_name_for("shop/orders.py") == "shop.orders"
    assert module_name_for("src/shop/__init__.py") == "shop"
    assert module_name_for("manage.py") == "manage"


def test_imports_resolve_aliases_and_relative_imports():
    result = _analyze("pkg/sub/mod.py", """
        import requests as rq
        import os.path
        from ..models import Order
        from . import helpers
    """)
    assert result.module.imports == {
        "Order": "pkg.models.Order", "helpers": "pkg.sub.helpers", "os": "os", "rq": "requests",
    }


def test_side_effect_classification():
    result = _analyze("svc.py", """
        import requests, stripe, smtplib
        from requests import get as fetch

        def f(cursor, session, path):
            fetch("https://a.example.com")
            requests.post("https://b.example.com")
            stripe.Charge.create(amount=1)
            stripe.Customer.retrieve("c")
            smtplib.SMTP("localhost")
            task.delay(1)
            cursor.execute("DELETE FROM t")
            cursor.execute("SELECT 1")
            session.add(obj)
            Order.objects.filter(x=1).update(y=2)
            Order.objects.get(pk=1)
            open(path, "w")
            open(path)
            user.set_password("x")
            len(path)
    """)
    assert _effects(result, "f") == [
        ("http_out", "read"), ("http_out", "write"), ("payment", "write"), ("payment", "read"),
        ("email", "write"), ("queue", "write"), ("db", "write"), ("db", "read"), ("db", "write"),
        ("db", "write"), ("db", "read"), ("file", "write"), ("auth", "write"),
    ]


def test_chained_call_counts_once():
    result = _analyze("q.py", """
        def f():
            return Order.query.filter_by(status="x").order_by("id").all()
    """)
    assert _effects(result, "f") == [("db", "read")]


def test_flask_blueprint_routes_and_request_params():
    result = _analyze("app.py", """
        from flask import Blueprint, request
        bp = Blueprint("o", __name__, url_prefix="/api")

        @bp.route("/items/<int:item_id>", methods=["GET", "PUT"])
        def item(item_id: int):
            q = request.args.get("q")
            name = request.form["name"]
    """)
    assert [(e.name, e.framework) for e in result.entry_points] == [
        ("GET /api/items/{item_id}", "flask"), ("PUT /api/items/{item_id}", "flask"),
    ]
    func = result.module.functions[0]
    assert [(p.name, p.location, p.required) for p in func.params] == [
        ("item_id", None, True), ("name", "form", True), ("q", "query", False),
    ]
    assert "flask" in result.frameworks


def test_fastapi_router_prefix_and_depends_skipped():
    result = _analyze("r.py", """
        from fastapi import APIRouter, Depends
        router = APIRouter(prefix="/v1")

        @router.post("/things")
        async def make(body: ThingIn, db=Depends(get_db)):
            ...
    """)
    (ep,) = result.entry_points
    assert (ep.name, ep.framework) == ("POST /v1/things", "fastapi")
    assert [p.name for p in result.module.functions[0].params] == ["body"]
    assert result.module.functions[0].is_async


def test_cli_task_and_job_entry_points():
    result = _analyze("jobs.py", """
        import click
        from celery import shared_task

        @click.command("sync-all")
        def sync():
            pass

        @shared_task
        def process(order_id):
            pass

        def nightly():
            pass

        scheduler.add_job(nightly, "cron", hour=1)
    """)
    assert sorted((e.kind, e.name) for e in result.entry_points) == [
        ("cli_command", "cli sync-all"),
        ("message_handler", "task process"),
        ("scheduled_job", "job nightly"),
    ]


def test_argparse_subcommand_entry_points():
    result = _analyze("tool/cli.py", """
        import argparse
        from tool import commands
        from tool.db import migrate

        STATS = "stats"

        def run(args): ...
        def show(args): ...
        def stats(args): ...

        def main():
            parser = argparse.ArgumentParser()
            parser.set_defaults(func=show)
            sub = parser.add_subparsers(dest="command")

            p = sub.add_parser("run", aliases=["r"])
            p.set_defaults(func=run, verbose=False)
            p = sub.add_parser("show")
            p.set_defaults(handler=show)

            sub.add_parser("sync").set_defaults(func=commands.sync)
            sub.add_parser("stats").set_defaults(command=STATS, func=stats)

            db = sub.add_parser("db")
            db_sub = db.add_subparsers()
            db_sub.add_parser("migrate").set_defaults(func=migrate)

            sub.add_parser("version").set_defaults(verbose=True)
            args = parser.parse_args()
            args.func(args)
    """)
    assert [(e.name, e.framework, e.handler) for e in result.entry_points] == [
        ("cli run", "argparse", "tool/cli.py::run"),
        ("cli show", "argparse", "tool/cli.py::show"),
        ("cli sync", "argparse", "tool.commands.sync"),
        ("cli stats", "argparse", "tool/cli.py::stats"),
        ("cli db migrate", "argparse", "tool.db.migrate"),
    ]


def test_argparse_bare_handler_in_a_class():
    result = _analyze("tool/cli.py", """
        from tool.commands import sync

        def serve(args): ...
        def build(args): ...

        class App:
            sub.add_parser("early").set_defaults(func=serve)

            def serve(args): ...
            def sync(args): ...
            def stop(args): ...

            sub.add_parser("serve").set_defaults(func=serve)
            sub.add_parser("sync").set_defaults(func=sync)
            sub.add_parser("build").set_defaults(func=build)

            def register(self, sub):
                sub.add_parser("inner").set_defaults(func=serve)
                sub.add_parser("stop").set_defaults(func=stop)

            if sub:
                def extra(self, sub):
                    sub.add_parser("extra").set_defaults(func=serve)
    """)
    assert [(e.name, e.handler) for e in result.entry_points] == [
        ("cli early", "tool/cli.py::serve"),
        ("cli serve", "tool/cli.py::App.serve"),
        ("cli sync", "tool/cli.py::App.sync"),
        ("cli build", "tool/cli.py::build"),
        ("cli inner", "tool/cli.py::serve"),  # not App.serve: a method body can't see it
        ("cli extra", "tool/cli.py::serve"),
    ]


def test_argparse_subcommands_in_helpers_and_classes():
    result = _analyze("tool/cli.py", """
        def migrate(args): ...
        def adduser(args): ...
        def fmt_json(args): ...

        def add_db(root):
            sub = root.add_parser("db").add_subparsers()
            sub.add_parser("migrate").set_defaults(func=migrate)

        def add_user(sub):
            sub.add_parser("adduser").set_defaults(formatter=fmt_json, func=adduser)
            for fn in HANDLERS:
                sub.add_parser("dynamic").set_defaults(func=fn)

        class App:
            def build(self, sub):
                sub.add_parser("serve").set_defaults(func=self.serve)

            def serve(self, args): ...
    """)
    assert [(e.name, e.handler) for e in result.entry_points] == [
        ("cli db migrate", "tool/cli.py::migrate"),
        ("cli adduser", "tool/cli.py::adduser"),
        ("cli serve", "tool/cli.py::App.serve"),
    ]


def test_cli_command_name_keyword():
    result = _analyze("cli.py", """
        import click
        import typer

        app = typer.Typer()

        @click.group()
        def cli():
            pass

        @cli.command(name="export")
        def export_orders():
            pass

        @app.command(name="list", help="List orders.")
        def list_cmd():
            pass

        @cli.command(help="No name given.")
        def sync_all():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli export", "cli list", "cli sync-all"]


def test_argparse_params():
    result = _analyze("tool/cli.py", """
        import argparse
        from pathlib import Path

        def run(args): ...

        parser = argparse.ArgumentParser()
        parser.add_argument("--log-level")
        sub = parser.add_subparsers()

        p = sub.add_parser("run")
        p.set_defaults(func=run)
        p.add_argument("source", type=Path)
        p.add_argument("target", nargs="?")
        p.add_argument("-n", "--dry-run", action="store_true")
        p.add_argument("--port", "-p", type=int, required=True)
        p.add_argument("--out", dest="output", default="-")
        p.add_argument("--exclude", action="append")
        p.add_argument("--ids", type=int, nargs="+")
        p.add_argument("--color", action=argparse.BooleanOptionalAction)
        p.add_argument("-v", action="count")
        p.add_argument("--since", type=lambda s: s)
        p.add_argument("--plain", nargs=None, type=None)
        p.add_argument("--version", action="version", version="1")
        p.add_argument(DYNAMIC)
        group = p.add_argument_group("auth")
        either = group.add_mutually_exclusive_group()
        either.add_argument("--token")
        p.add_mutually_exclusive_group().add_argument("--quiet", action="store_true")

        p = sub.add_parser("bare")
        p.set_defaults(func=run)
    """)
    run, bare = result.entry_points
    assert [(p.name, p.type, p.required) for p in run.params] == [
        ("source", "Path", True),
        ("target", "str", False),
        ("dry_run", "bool", False),
        ("port", "int", True),
        ("output", "str", False),
        ("exclude", "list[str]", False),
        ("ids", "list[int]", False),
        ("color", "bool", False),
        ("v", "int", False),
        ("since", None, False),
        ("plain", "str", False),
        ("token", "str", False),
        ("quiet", "bool", False),
    ]
    assert bare.params == []


def test_argparse_params_shared_between_subcommands():
    result = _analyze("tool/cli.py", """
        def run(args): ...

        def main():
            common = argparse.ArgumentParser(add_help=False)
            common.add_argument("--config")
            sub = argparse.ArgumentParser().add_subparsers()

            a = sub.add_parser("a", parents=[common])
            add_io(a)
            b = sub.add_parser("b")
            add_output(b)
            c = sub.add_parser("c")
            for p in (a, b):
                p.add_argument("--json", action="store_true")
            for p in others():
                p.add_argument("--unrelated")
            a.set_defaults(func=run)
            b.set_defaults(func=run)
            c.set_defaults(func=run)

        def add_io(parser):
            parser.add_argument("--input")
            add_output(parser)

        def add_output(parser):
            parser.add_argument("--output")
    """)
    assert {e.name: sorted(p.name for p in e.params) for e in result.entry_points} == {
        "cli a": ["config", "input", "json", "output"],
        "cli b": ["json", "output"],
        "cli c": [],
    }


def test_argparse_params_of_an_unnamed_subparsers_object():
    result = _analyze("tool/cli.py", """
        def run(args): ...

        sub = argparse.ArgumentParser().add_subparsers()
        p = (sub or other).add_parser("run")
        p.add_argument("--path")
        p.set_defaults(func=run)
        (sub or other).add_parser("show").set_defaults(func=run)
    """)
    assert [(e.name, [p.name for p in e.params]) for e in result.entry_points] == [
        ("cli run", ["path"]),
        ("cli show", []),
    ]


def test_argparse_parameters_hide_names_only_inside_their_function():
    result = _analyze("tool/cli.py", """
        def run(args): ...

        sub = argparse.ArgumentParser().add_subparsers()
        p = sub.add_parser("a")
        p.add_argument("--number", type=lambda p: int(p))

        def build(p, sub):
            p = sub.add_parser("b")

        p.add_argument("--path")
        p.set_defaults(func=run)
    """)
    assert [(e.name, [p.name for p in e.params]) for e in result.entry_points] == [
        ("cli a", ["number", "path"]),
    ]


def test_argparse_variables_survive_a_loop_in_the_handler():
    result = _analyze("tool/cli.py", """
        sub = argparse.ArgumentParser().add_subparsers()
        p = sub.add_parser("clean")

        def clean(args):
            for p, sub in find(args.root):
                p.unlink()

        p.add_argument("root")
        p.set_defaults(func=clean)

        def show(args):
            p, sub = args.pair

        sub.add_parser("show").set_defaults(func=show)
    """)
    assert [(e.name, [p.name for p in e.params]) for e in result.entry_points] == [
        ("cli clean", ["root"]),
        ("cli show", []),
    ]


def test_argparse_helpers_with_the_same_name_are_skipped():
    result = _analyze("tool/cli.py", """
        def run(args): ...

        def build_a(sub):
            def add(p):
                p.add_argument("--one")
            a = sub.add_parser("a")
            add(a)
            a.set_defaults(func=run)

        def build_b(sub):
            def add(p):
                p.add_argument("--two")
            b = sub.add_parser("b")
            add(b)
            b.set_defaults(func=run)
    """)
    assert {e.name: e.params for e in result.entry_points} == {"cli a": [], "cli b": []}


def test_argparse_params_do_not_leak_out_of_helpers():
    result = _analyze("tool/cli.py", """
        from other import add_output

        def run(args): ...

        sub = argparse.ArgumentParser().add_subparsers()
        p = sub.add_parser("a")
        p.set_defaults(func=run)

        def add_input(p):
            p.add_argument("--input")

        class Report:
            def add_output(parser):
                parser.add_argument("--method-only")

        p.add_argument("--own")
        add_output(p)

        b = sub.add_parser("b")
        add_input(b)
        b.set_defaults(func=run)
    """)
    assert {e.name: [p.name for p in e.params] for e in result.entry_points} == {
        "cli a": ["own"],
        "cli b": ["input"],
    }


def test_django_urls_emit_any_routes_and_mounts():
    result = _analyze("site/urls.py", """
        from django.urls import include, path, re_path
        from shop import views

        urlpatterns = [
            path("shop/", include("shop.urls")),
            path("about/", views.about),
            re_path(r"^items/(?P<pk>\\d+)/$", views.ItemView.as_view()),
        ]
    """)
    assert [(e.name, e.handler) for e in result.entry_points] == [
        ("ANY /about/", "shop.views.about"),
        ("ANY /items/{pk}/", "shop.views.ItemView"),
    ]
    assert [(m.prefix, m.target) for m in result.mounts] == [("shop/", "shop.urls")]


def test_django_view_methods_from_decorators_and_branches():
    result = _analyze("views.py", """
        from django.views.decorators.http import require_POST, require_http_methods

        @require_POST
        def a(request): ...

        @require_http_methods(["GET", "DELETE"])
        def b(request): ...

        def c(request):
            if request.method == "POST":
                pass
    """)
    methods = {f.qualname: f.http_methods for f in result.module.functions}
    assert methods == {"a": ["POST"], "b": ["DELETE", "GET"], "c": ["GET", "POST"]}


def test_syntax_error_is_recorded_not_raised():
    result = _analyze("broken.py", "def f(:\n")
    assert result.module.parse_error.startswith("SyntaxError")
    assert result.module.functions == []


def test_non_literal_detail_is_empty_string():
    result = _analyze("w.py", """
        def f(path, sql, cursor):
            open(path, "w")
            cursor.execute(sql)
    """)
    func = result.module.functions[0]
    assert [(e.kind, e.detail) for e in func.side_effects] == [("file", ""), ("db", "")]


def test_flask_wtf_validate_on_submit_is_a_post_branch():
    result = _analyze("views.py", """
        from flask import Flask
        app = Flask(__name__)

        @app.route("/", methods=["GET", "POST"])
        def index():
            form = PostForm()
            if form.validate_on_submit():
                db.session.add(Post())
                db.session.commit()
            return render_template("index.html")
    """)
    func = result.module.functions[0]
    assert [b.method for b in func.method_branches] == ["POST"]
    assert "POST" in func.http_methods


def test_rq_enqueue_and_fstring_urls():
    result = _analyze("svc.py", """
        import requests

        def f(queue, lang):
            queue.enqueue("app.tasks.export_posts", 1)
            requests.post(f"https://api.translator.example.com/translate?to={lang}")
            requests.get("https://api.example.org/v1?q={}".format(lang))
    """)
    assert [(e.kind, e.detail) for e in result.module.functions[0].side_effects] == [
        ("queue", ""), ("http_out", "https://api.translator.example.com/translate?to={}"),
        ("http_out", "https://api.example.org/v1?q={}"),
    ]


def test_flask_add_url_rule_and_method_view():
    result = _analyze("app.py", """
        from flask import Blueprint, Flask
        from flask.views import MethodView

        app = Flask(__name__)
        bp = Blueprint("items", __name__, url_prefix="/api")

        def health():
            return "ok"

        def submit_form():
            return "saved"

        class ItemAPI(MethodView):
            def get(self):
                return []

        class ItemDetailAPI(MethodView):
            def get(self, item_id):
                return {}

            def delete(self, item_id):
                return ""

        app.add_url_rule("/health", view_func=health)
        app.add_url_rule("/submit", "submit", submit_form, methods=["POST"])
        bp.add_url_rule("/items", view_func=ItemAPI.as_view("item_api"))
        detail_view = ItemDetailAPI.as_view("item_detail")
        bp.add_url_rule("/items/<int:item_id>", view_func=detail_view, methods=["GET", "DELETE"])
    """)
    assert "flask" in result.frameworks
    routes = [(ep.method, ep.path, ep.handler) for ep in result.entry_points]
    assert routes == [
        ("GET", "/health", "app.py::health"),
        ("POST", "/submit", "app.py::submit_form"),
        ("ANY", "/api/items", "app.py::ItemAPI"),
        ("GET", "/api/items/{item_id}", "app.py::ItemDetailAPI"),
        ("DELETE", "/api/items/{item_id}", "app.py::ItemDetailAPI"),
    ]


def test_flask_method_view_pipeline_resolution(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "app.py").write_text("""from flask import Flask
from flask.views import MethodView

app = Flask(__name__)

class ItemAPI(MethodView):
    def get(self):
        return []

    def post(self, name: str):
        return {"name": name}

    def delete(self):
        return ""

class DetailAPI(MethodView):
    def get(self, item_id: int):
        return {"id": item_id}

    def delete(self, item_id: int):
        return ""

def ping():
    return "pong"

app.add_url_rule("/items", view_func=ItemAPI.as_view("items"))
detail = DetailAPI.as_view("detail")
app.add_url_rule("/items/<int:item_id>", view_func=detail, methods=["GET"])
app.add_url_rule("/ping", view_func=ping)
""", encoding="utf-8")

    analysis = run_analysis(tmp_path)
    routes = [(ep.method, ep.path, ep.handler) for ep in analysis.entry_points]
    assert routes == [
        ("DELETE", "/items", "app.py::ItemAPI.delete"),
        ("GET", "/items", "app.py::ItemAPI.get"),
        ("POST", "/items", "app.py::ItemAPI.post"),
        ("GET", "/items/{item_id}", "app.py::DetailAPI.get"),
        ("GET", "/ping", "app.py::ping"),
    ]


def test_template_string_sql_classification():
    result = _analyze("queries.py", """
        def f(cursor, t, uid):
            cursor.execute(f"DELETE FROM {t}")
            cursor.execute(f"DELETE FROM orders WHERE user_id = {uid}")
            cursor.execute("SELECT * FROM users WHERE id = {}".format(uid))
    """)
    effects = result.module.functions[0].side_effects
    assert [(e.kind, e.op, e.detail) for e in effects] == [
        ("db", "write", "DELETE"),
        ("db", "write", "orders"),
        ("db", "read", "users"),
    ]


def test_click_commands_get_their_group_path():
    result = _analyze("cli.py", """
        import click

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps_cli():
            pass

        @cli.group(name="secrets")
        def secrets_cli():
            pass

        @cli.group()
        def hosting():
            pass

        @hosting.group("apps")
        def hosting_apps():
            pass

        @apps_cli.command(name="list")
        def list_apps():
            pass

        @secrets_cli.command("list")
        def list_secrets():
            pass

        @hosting_apps.command(name="list")
        def list_hosted_apps():
            pass

        @hosting.command()
        def status():
            pass

        @cli.command()
        def sync_all():
            pass
    """)
    assert sorted((e.name, e.handler) for e in result.entry_points) == [
        ("cli apps list", "cli.py::list_apps"),
        ("cli hosting apps list", "cli.py::list_hosted_apps"),
        ("cli hosting status", "cli.py::status"),
        ("cli secrets list", "cli.py::list_secrets"),
        ("cli sync-all", "cli.py::sync_all"),
    ]


def test_typer_commands_get_their_sub_app_name():
    result = _analyze("cli.py", """
        import typer

        app = typer.Typer()
        users = typer.Typer()
        teams = typer.Typer(name="teams")
        admin = typer.Typer(name="ignored")
        app.add_typer(users, name="users")
        app.add_typer(teams)
        teams.add_typer(admin, name="admin")

        @users.command("list")
        def list_users():
            pass

        @teams.command(name="list")
        def list_teams():
            pass

        @admin.command()
        def purge():
            pass

        @app.command()
        def version():
            pass
    """)
    assert sorted((e.name, e.framework) for e in result.entry_points) == [
        ("cli teams admin purge", "typer"),
        ("cli teams list", "typer"),
        ("cli users list", "typer"),
        ("cli version", "typer"),
    ]


def test_cli_groups_without_a_literal_name_stay_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer
        from .main import root

        GROUP = "apps"
        app = typer.Typer()
        plain = typer.Typer()
        dynamic = typer.Typer()
        app.add_typer(plain)
        app.add_typer(dynamic, name=GROUP)

        @click.group()
        def cli():
            pass

        @cli.group(GROUP)
        def named_by_variable():
            pass

        @root.group("apps")
        def attached_elsewhere():
            pass

        @named_by_variable.command()
        def a():
            pass

        @attached_elsewhere.command()
        def b():
            pass

        @root.command()
        def c():
            pass

        @plain.command()
        def d():
            pass

        @dynamic.command()
        def e():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli a", "cli b", "cli c", "cli d", "cli e"]


def test_click_group_named_after_its_function():
    # click 8.2+ drops a -group/-cmd ending and older click keeps it, so such a group is left out
    result = _analyze("cli.py", """
        import click as c

        @c.group()
        def cli():
            pass

        @cli.group
        def Data_Group():
            pass

        @cli.group()
        def user_admin_cli():
            pass

        @Data_Group.command("export")
        def export_rows():
            pass

        @user_admin_cli.command("add")
        def add_user():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli export", "cli user-admin-cli add"]


def test_click_group_passed_to_add_command_stays_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps_cli():
            pass

        @click.group()
        def jobs():
            pass

        cli.add_command(apps_cli, "applications")
        cli.add_command(cmd=jobs)

        sub = typer.Typer(name="first")
        sub = typer.Typer(name="second")
        app = typer.Typer()
        app.add_typer(sub)

        @apps_cli.command()
        def show():
            pass

        @jobs.command()
        def run():
            pass

        @sub.command()
        def ping():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli ping", "cli run", "cli show"]


def test_cli_group_names_given_as_none_or_through_kwargs():
    result = _analyze("cli.py", """
        import click
        import typer

        @click.group()
        def cli():
            pass

        @cli.group(name=None)
        def my_apps():
            pass

        @click.group()
        def other():
            pass

        @other.group(**{"name": "q"})
        def w():
            pass

        @cli.group("named", **{"help": "h"})
        def g3():
            pass

        @g3.command("b")
        def b():
            pass

        @cli.group(name=None, **{"help": "h"})
        def kwnone():
            pass

        @kwnone.command("c")
        def c():
            pass

        @my_apps.command("ls")
        def ls():
            pass

        @w.command()
        def run():
            pass

        app = typer.Typer()
        sub = typer.Typer(name="y")
        named = typer.Typer(name="z")
        opts = {"name": "o"}
        app.add_typer(sub, name=None)
        app.add_typer(named, **opts)

        @sub.command("ping")
        def ping():
            pass

        @named.command("pong")
        def pong():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli kwnone c", "cli my-apps ls", "cli named b", "cli ping", "cli pong", "cli run"]


def test_cli_group_name_bound_twice_stays_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer

        try:
            from plugins import extra
        except ImportError:
            @click.group("extra")
            def extra():
                pass

        @click.group()
        def cli():
            pass

        @cli.group("admin")
        def admin():
            pass

        admin = click.Group("standalone")

        class Plugin:
            @cli.group("plugin")
            def tools():
                pass

        tools = click.Group("tools")

        app = typer.Typer()
        sub = typer.Typer()
        app.add_typer(sub, name="x")
        sub = typer.Typer()
        old = typer.Typer(name="old")
        app.add_typer(old)

        @old.callback(name="renamed")
        def old_main():
            pass

        @admin.command()
        def go():
            pass

        @tools.command()
        def use():
            pass

        @extra.command()
        def more():
            pass

        @sub.command("ls")
        def ls():
            pass

        @old.command("ping")
        def ping():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli go", "cli ls", "cli more", "cli ping", "cli use"]


def test_deep_cli_group_chain_written_child_first():
    depth = 1500
    lines = ["import click", ""]
    lines += [f"@g{i - 1}.group('n{i}')\ndef g{i}():\n    pass\n" for i in range(depth, 0, -1)]
    lines += ["@click.group()\ndef g0():\n    pass\n", f"@g{depth}.command()\ndef leaf():\n    pass\n"]
    result = _analyze("cli.py", "\n".join(lines))
    assert [e.name for e in result.entry_points] == [" ".join(["cli", *(f"n{i}" for i in range(1, depth + 1)), "leaf"])]


def test_cli_group_rebound_in_other_scopes_stays_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer
        from plugins import *

        def require_login(f):
            def wrapper():
                return f()
            return wrapper

        @click.group()
        def cli():
            pass

        @cli.group()
        @require_login
        def admin():
            pass

        @cli.group("first")
        def apps():
            pass

        def swap():
            global apps
            apps = click.Group("second")

        def setup():
            @cli.group("fake")
            def extra():
                pass

        app = typer.Typer()

        def build():
            sub = typer.Typer(name="local")
            app.add_typer(sub)

        @admin.command()
        def a():
            pass

        @apps.command()
        def b():
            pass

        @extra.command()
        def c():
            pass

        @sub.command()
        def d():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli a", "cli b", "cli c", "cli d"]


def test_cli_group_hidden_by_class_body_or_collection_stays_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps():
            pass

        @cli.group("jobs")
        def jobs():
            pass

        @cli.group()
        def group():
            pass

        merged = click.CommandCollection(sources=[jobs])

        class Plugin:
            apps = click.Group("other")

            @apps.command("ls")
            def ls():
                pass

        app = typer.Typer()
        sub = typer.Typer(name="tools")

        def register():
            sub = typer.Typer()
            app.add_typer(sub, name="x")

        @jobs.command()
        def run():
            pass

        @group.command()
        def a():
            pass

        @sub.command("ping")
        def ping():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli group a", "cli ls", "cli ping", "cli run"]


def test_cli_group_attached_as_a_value_stays_unprefixed():
    result = _analyze("cli.py", """
        import click
        import typer

        @click.group()
        def cli():
            pass

        @click.group()
        def db():
            pass

        @db.group()
        def migrate():
            pass

        @click.group()
        def jobs():
            pass

        @jobs.group("queue")
        def queue():
            pass

        @cli.group()
        def _grp():
            pass

        for group in (db,):
            cli.add_command(group)
        main = click.Group("main", commands=[jobs])

        app = typer.Typer()
        users = typer.Typer()
        roles = typer.Typer()
        users.add_typer(roles, name="roles")
        app.add_typer(typer_instance=users, name="users")
        roles.callback(name="r")

        @migrate.command()
        def up():
            pass

        @queue.command()
        def drain():
            pass

        @_grp.command()
        def hidden():
            pass

        @roles.command()
        def grant():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli drain", "cli grant", "cli hidden", "cli up"]


def test_cli_group_with_a_pass_decorator_or_a_same_named_method_keeps_its_path():
    result = _analyze("cli.py", """
        import click

        pass_config = click.make_pass_decorator(dict, ensure=True)

        class Ctx:
            def db(self):
                pass

        @click.group()
        def cli():
            pass

        @cli.group()
        @pass_config
        def repo(config):
            pass

        @cli.group()
        def db():
            pass

        @repo.command()
        def clone():
            pass

        @db.command()
        def migrate():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli db migrate", "cli repo clone"]


def test_cli_group_guards_for_cycles_imports_and_helpers():
    result = _analyze("cli.py", """
        import click
        import typer

        @click.group()
        def cli():
            pass

        try:
            from plugins import extra
        except ImportError:
            @cli.group("extra")
            def extra():
                pass

        def group(name, **kw):
            return cli.group(name, context_settings={"help_option_names": ["-h"]}, **kw)

        @group("apps")
        def apps():
            pass

        @apps.group("deploy")
        def deploy():
            pass

        @cli.group("one")
        @cli.group("two")
        def both():
            pass

        @cli.group("jobs")
        def jobs():
            pass

        merged = click.CommandCollection("merged", [jobs])

        a = typer.Typer()
        b = typer.Typer()
        a.add_typer(b, name="x")
        b.add_typer(a, name="y")

        @extra.command()
        def more():
            pass

        @deploy.command()
        def run():
            pass

        @both.command()
        def either():
            pass

        @jobs.command()
        def drain():
            pass

        @b.command()
        def loop():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli drain", "cli either", "cli loop", "cli more", "cli run"]


def test_cli_group_named_like_a_dataclass_field_keeps_its_path():
    result = _analyze("cli.py", """
        import click
        from dataclasses import dataclass

        @dataclass
        class Settings:
            db: str = "sqlite://"

        @click.group()
        def cli():
            pass

        @cli.group()
        def db():
            pass

        @db.command()
        def migrate():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli db migrate"]


_ONE_ROOT_FALLBACKS = {
    "module_list": """
        import click
        from rootapp import main

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        COMMANDS = [db]
        for cmd in COMMANDS:
            main.add_command(cmd, name="database")
    """,
    "loop_in_function": """
        import click
        from rootapp import main

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def register(group):
            for g in (db,):
                group.add_command(g, name="database")
    """,
    "loop_in_function_after_nested_store": """
        import click
        from rootapp import main

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def register(root):
            def helper():
                schema = None
                return schema
            names = [schema for schema in ()]
            for g in [schema]:
                root.add_command(g, name="tables")
    """,
    "class_body_import": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        class Plugin:
            from helpers import schema

            @schema.command()
            def show():
                pass
    """,
    "star_import_after_typer_app": """
        import typer

        app = typer.Typer()
        tools = typer.Typer()
        app.add_typer(tools, name="tools")
        from helpers import *
    """,
    "typer_info_name": """
        import typer

        team = typer.Typer(name="team")
        tools = typer.Typer()
        team.add_typer(tools, name="tools")
        team.info.name = "people"
    """,
    "same_named_siblings": """
        import click

        @click.group()
        def db():
            pass

        @db.group("schema")
        def schema_v1():
            pass

        @db.group("schema")
        def schema():
            pass
    """,
    "command_named_like_group_by_suffix": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        @db.command()
        def schema_cmd():
            pass
    """,
    "add_command_over_group": """
        import click
        from helpers import reset

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        db.add_command(reset, "schema")
    """,
    "add_command_named_after_variable": """
        import click
        from helpers import schema_cmd

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        db.add_command(schema_cmd)
    """,
    "add_command_of_a_command_declared_with_the_name": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        @click.command("schema")
        def show_schema():
            pass

        db.add_command(show_schema)
    """,
    "commands_dict_swap": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        db.commands["tables"] = db.commands.pop("schema")
    """,
    "nested_default_named_like_group": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def register(root):
            def add(schema=None, groups=[schema]):
                for g in groups:
                    root.add_command(g, name="tables")
            add()
    """,
    "sibling_named_through_kwargs": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        @db.group(**{"name": "schema"})
        def tables():
            pass
    """,
    "command_added_through_alias": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        p = db

        @p.command("schema")
        def reset():
            pass
    """,
    "commands_replaced_through_parameter": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def kebab(group):
            group.commands = {k.replace("_", "-"): v for k, v in group.commands.items()}

        kebab(db)
    """,
    "commands_edited_through_module_level_loop": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        for sub in list(db.commands.values()):
            sub.commands["tables"] = sub.commands.pop("show", None)
    """,
    "dict_handed_to_a_helper": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def dashify(commands):
            for key in list(commands):
                commands[key.replace("_", "-")] = commands.pop(key)

        dashify(db.commands)
    """,
    "chained_registry_edit": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        db.commands["schema"].commands["rows"] = db.commands["schema"].commands.pop("show")
    """,
    "group_looked_up_into_a_variable": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        grp = db.get_command(None, "schema")
        grp.commands["rows"] = grp.commands.pop("show")
    """,
    "typer_sub_app_info_renamed_in_a_loop": """

        import typer

        app = typer.Typer()
        tools = typer.Typer()
        app.add_typer(tools, name="tools")
        for info in app.registered_groups:
            info.name = info.name.upper()
    """,
    "edited_through_an_attribute_of_a_plain_class": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        class App:
            def __init__(self):
                self.cli = db

            def rename(self, old, new):
                self.cli.commands[new] = self.cli.commands.pop(old)

        App().rename("schema", "tables")
    """,
    "root_attached_through_a_helper": """
        import click

        main = click.Group("main")

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def register(parent, *subs):
            for sub in subs:
                parent.add_command(sub)

        register(main, db)
    """,
    "add_command_of_a_loop_variable": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        for cmd in load_plugins():
            db.add_command(cmd)
    """,
    "commands_copied_edited_and_put_back": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        cmds = dict(db.commands)
        cmds["tables"] = cmds.pop("schema")
        db.commands = cmds
    """,
    "root_attached_next_to_a_group_subclass_object": """
        import click

        class Ordered(click.Group):
            pass

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def attach(parent, child, name):
            parent.add_command(child, name)

        main = Ordered("main")
        attach(main, db, "tool")
    """,
    "root_attached_next_to_a_cloup_root": """
        import click
        import cloup

        main = cloup.Group("main")

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def mount(group, name):
            main.add_command(group, name)

        mount(db, "old")
    """,
    "built_command_added_in_a_function": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        cmd = click.Command("version")
        db.add_command(cmd)

        def alias(name):
            cmd = click.Command(name)
            db.add_command(cmd)

        alias("schema")
    """,
    "root_attached_next_to_a_group_on_an_attribute": """
        import types

        import click

        ns = types.SimpleNamespace()
        ns.main = click.Group("main")

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def attach(parent, child, name):
            parent.add_command(child, name)

        attach(ns.main, db, "tool")
    """,
    "root_attached_to_a_group_made_in_a_function": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def attach(parent, child, name):
            parent.add_command(child, name)

        def main():
            root = click.Group("main")
            attach(root, db, "tool")
            root()
    """,
    "root_attached_next_to_a_click_extension_root": """
        import click
        from click_help_colors import HelpColorsGroup

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def attach(parent, child, name):
            parent.add_command(child, name)

        ROOT = HelpColorsGroup("main", help_headers_color="yellow")
        attach(ROOT, db, "tool")
    """,
    "root_wrapped_by_a_plain_class": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        class Application:
            def __init__(self, sub):
                self.root = click.Group("tool")
                self.root.add_command(sub)

        application = Application(db)
    """,
    "commands_edited_through_parameter": """
        import click

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def rename(group):
            group.commands["tables"] = group.commands.pop("schema")

        rename(db)
    """,
    "typer_command_named_like_group": """
        import typer

        app = typer.Typer()
        tools = typer.Typer()
        app.add_typer(tools, name="tools")

        @app.command("tools")
        def other():
            pass
    """,
}


@pytest.mark.parametrize("case", sorted(_ONE_ROOT_FALLBACKS))
def test_cli_group_that_may_change_unseen_stays_unprefixed(case):
    leaf = "tools" if "typer" in case else "schema"
    code = textwrap.dedent(_ONE_ROOT_FALLBACKS[case]) + textwrap.dedent(f"""
        @{leaf}.command()
        def show():
            pass
    """)
    result = _analyze("cli.py", code)
    assert [e.name for e in result.entry_points if e.handler == "cli.py::show"] == ["cli show"]


def test_reading_command_dicts_and_unrelated_commands_attrs_keep_the_path():
    result = _analyze("cli.py", """
        import difflib
        import logging
        from collections import OrderedDict
        from pprint import pprint

        import click
        import typer

        class Shell:
            def __init__(self):
                self.commands = {}

        class Registry(object):
            def add(self, name, fn):
                self.commands[name] = fn

            def register(self, name, fn):
                self.commands[name] = fn

        class OrderedGroup(click.Group):
            def __init__(self, name=None, commands=None, **attrs):
                super().__init__(name, commands, **attrs)
                self.commands = commands or OrderedDict()

            def list_commands(self, ctx):
                return list(self.commands)

            def resolve_command(self, ctx, args):
                matches = difflib.get_close_matches(args[0], self.commands)
                return super().resolve_command(ctx, matches[:1] or args)

            def add_command(self, cmd, name=None):
                cmd.help = (cmd.help or "").strip()
                super().add_command(cmd, name)

        @click.group(cls=OrderedGroup)
        def cli():
            pass

        @cli.group("apps")
        def apps():
            pass

        @apps.command()
        def ls():
            pass

        def run(args, cfg, opts):
            args.commands = args.commands or []
            cfg.commands.append("x")
            for key, value in opts.items():
                setattr(cfg, key, value)

        def names():
            click.echo(", ".join(cli.commands))
            logging.getLogger(__name__).debug("%s", cli.commands)
            pprint(list(reversed(cli.commands)))
            cli.commands["apps"].params.append(click.Option(["--v"]))
            return sorted(cli.commands), len(apps.commands), cli.commands.copy()

        app = typer.Typer()
        sub = typer.Typer()
        app.add_typer(sub, name="tools")

        @sub.command()
        def ping():
            pass

        if not app.registered_commands:
            pass

        import tasks

        version = click.Command("version")
        cli.add_command(version)
        cli.add_command(tasks.deploy)
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli apps ls", "cli tools ping"]


def test_group_object_root_and_a_group_class_editing_its_dict():
    result = _analyze("cli.py", """
        import click
        from click_help_colors import HelpColorsGroup

        cli = HelpColorsGroup("cli")

        @cli.group("apps")
        def apps():
            pass

        @apps.command()
        def ls():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli apps ls"]
    edited = _analyze("cli.py", """
        import click

        class Base(click.Group):
            pass

        class Cli(Base):
            def rename(self, old, new):
                self.commands[new] = self.commands.pop(old)

        @click.group(cls=Cli)
        def cli():
            pass

        @cli.group("apps")
        def apps():
            pass

        @apps.command()
        def ls():
            pass
    """)
    assert [e.name for e in edited.entry_points] == ["cli ls"]


def test_cloup_decorated_root_names_its_groups():
    result = _analyze("cli.py", """
        import click
        import cloup

        @cloup.group()
        def cli():
            pass

        @cli.group("apps")
        def apps():
            pass

        @apps.command()
        def ls():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli apps ls"]


def test_another_librarys_group_is_not_a_second_root():
    result = _analyze("cli.py", """
        import cmd
        import threading
        from typing import NamedTuple

        import click
        from click_option_group import optgroup, OptionGroup
        from rich.console import Group

        BANNER = Group()
        server = OptionGroup("Server")

        class Shell(cmd.Cmd):
            def preloop(self):
                self.commands = {"q": self.do_quit}

        class Worker(threading.Thread):
            def run(self):
                names = self.commands

        class Job(NamedTuple):
            argv: list

            @property
            def command(self):
                return " ".join(self.argv)

        @click.group()
        def cli():
            pass

        @cli.group("apps")
        def apps():
            pass

        @apps.command()
        @optgroup.group("Server")
        @optgroup.option("--host")
        def ls(host):
            pass

        @cli.group("db")
        @optgroup.group("Conn")
        @optgroup.option("--url")
        def db(url):
            pass

        @db.command()
        def up():
            pass

        main = cli
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli apps ls", "cli db up"]


def test_a_wrapped_group_falls_back_without_its_siblings():
    result = _analyze("cli.py", """
        import click
        from options import common_options

        @click.group()
        def cli():
            pass

        @cli.group()
        @common_options
        def apps():
            pass

        @apps.command()
        def lst():
            pass

        @cli.group()
        def users():
            pass

        @users.command()
        def add():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli lst", "cli users add"]


def test_mixin_whose_group_method_renames_falls_back():
    result = _analyze("cli.py", """
        import click

        class StripPrefix(object):
            def group(self, *args, **kwargs):
                def decorator(f):
                    kwargs.setdefault("name", f.__name__.removeprefix("grp_"))
                    return super(StripPrefix, self).group(*args, **kwargs)(f)
                return decorator

        class Group(StripPrefix, click.Group):
            pass

        @click.group(cls=Group)
        def cli():
            pass

        @cli.group("grp_apps")
        def grp_apps():
            pass

        @grp_apps.command()
        def ls():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli ls"]


def test_cloup_and_optgroup_decorators_keep_a_group_named_from_its_function():
    result = _analyze("cli.py", """
        import click
        import cloup
        from click_option_group import optgroup

        @cloup.group()
        def cli():
            pass

        @cli.group()
        @cloup.pass_context
        @optgroup.group("Conn")
        @optgroup.option("--url")
        def apps(ctx, url):
            pass

        @apps.command()
        def ls():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli apps ls"]


def test_typer_app_used_as_a_value_keeps_its_sub_apps_and_shared_mixins_stay_apart():
    typer_file = _analyze("cli.py", """
        import typer

        app = typer.Typer()
        users = typer.Typer()
        items = typer.Typer()
        app.add_typer(users, name="users")
        app.add_typer(items, name="items")

        @users.command()
        def create():
            pass

        @items.command("list")
        def list_items():
            pass

        main = app
    """)
    assert sorted(e.name for e in typer_file.entry_points) == ["cli items list", "cli users create"]
    click_file = _analyze("cli.py", """
        import click

        class LogMixin:
            pass

        class MyGroup(LogMixin, click.Group):
            def get_command(self, ctx, name):
                return super().get_command(ctx, name) or click.Group(name)

        class Job(LogMixin):
            def command(self):
                return ["ls"]

        @click.group(cls=MyGroup)
        def cli():
            pass

        @cli.group()
        def apps():
            pass

        @apps.command("list")
        def list_apps():
            pass

        main = cli
    """)
    assert [e.name for e in click_file.entry_points] == ["cli apps list"]


def test_second_root_added_to_the_first_is_not_a_separate_program():
    result = _analyze("cli.py", """
        import click

        @click.group()
        def cli():
            pass

        @click.group()
        def apps():
            pass

        cli.add_command(apps)

        @apps.command("list")
        def list_apps():
            pass

        @cli.group()
        def users():
            pass

        @users.command()
        def create():
            pass

        main = cli
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli list", "cli users create"]


def test_mixin_that_renames_children_falls_back():
    result = _analyze("cli.py", """
        import click

        class Dashes:
            def add_command(self, cmd, name=None):
                super().add_command(cmd, (name or cmd.name).replace("_", "-"))

        class Mixed(Dashes, click.Group):
            pass

        @click.group(cls=Mixed)
        def cli():
            pass

        @cli.group("user_admin")
        def user_admin():
            pass

        @user_admin.command()
        def ls():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli ls"]


def test_group_class_whose_subgroups_rename_children_falls_back():
    result = _analyze("cli.py", """
        import click

        class Kebab(click.Group):
            def add_command(self, cmd, name=None):
                super().add_command(cmd, (name or cmd.name).replace("_", "-"))

        class Root(click.Group):
            group_class = Kebab

        @click.group(cls=Root)
        def cli():
            pass

        @cli.group("hosting")
        def hosting():
            pass

        @hosting.group("web_apps")
        def web_apps():
            pass

        @web_apps.command()
        def show():
            pass
    """)
    assert [e.name for e in result.entry_points] == ["cli show"]


def test_typer_app_turned_into_a_click_command_falls_back():
    result = _analyze("cli.py", """
        import click
        import typer

        app = typer.Typer()
        sub = typer.Typer()
        app.add_typer(sub, name="s")

        @sub.command()
        def run():
            pass

        cli = click.Group()
        cli.add_command(typer.main.get_command(app), "x")
    """)
    assert [e.name for e in result.entry_points] == ["cli run"]


@pytest.mark.parametrize("body", [
    """
        def add_command(self, cmd, name=None):
            super().add_command(cmd, (name or cmd.name).replace("_", "-"))
    """,
    """
        def add_command(self, cmd, name=None):
            super().add_command(cmd, name)
            self.commands[cmd.name.upper()] = self.commands.pop(cmd.name)
    """,
    """
        def add_command(self, cmd, name=None):
            if name is None:
                return super().add_command(cmd, cmd.name.replace("_", "-"))
            super().add_command(cmd, name)
    """,
])
def test_group_class_in_the_same_file_that_renames_children_falls_back(body):
    code = textwrap.dedent("""
        import click

        class Base(click.Group):
    """) + textwrap.indent(textwrap.dedent(body), "    ") + textwrap.dedent("""
        class Renaming(Base):
            pass

        @click.group(cls=Renaming)
        def cli():
            pass

        @cli.group("user_admin")
        def user_admin():
            pass

        @user_admin.command()
        def ls():
            pass
    """)
    result = _analyze("cli.py", code)
    assert [e.name for e in result.entry_points] == ["cli ls"]


def test_annotated_typer_app_and_local_list_keep_their_path():
    result = _analyze("cli.py", """
        import click
        import typer

        app: typer.Typer = typer.Typer()
        users: typer.Typer = typer.Typer()
        app.add_typer(users, name="users")

        @click.group()
        def db():
            pass

        @db.group()
        def schema():
            pass

        def names(schema):
            return [schema]

        @users.command()
        def add():
            pass

        @schema.command()
        def show():
            pass
    """)
    assert sorted(e.name for e in result.entry_points) == ["cli schema show", "cli users add"]


def test_route_keyword_path_literal_only():
    result = _analyze("app.py", """
        from flask import Flask

        app = Flask(__name__)
        PATH = "/dyn"

        @app.route(rule="/orders", methods=["POST"])
        def orders():
            return "ok"

        @app.get(path="/items")
        def items():
            return "ok"

        @app.route(rule=PATH)
        def dyn():
            return "ok"
    """)
    names = sorted(e.name for e in result.entry_points)
    assert names == ["GET /items", "POST /orders"]
