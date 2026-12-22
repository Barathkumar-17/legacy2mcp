from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import javascript
from legacy2mcp.analysis.analyzers.javascript import next_route_path, resolve_specifier
from legacy2mcp.analysis.walk import SourceFile

pytestmark = pytest.mark.skipif(not javascript.available(), reason="tree-sitter not installed")


def _analyze(rel: str, code: str):
    lang = "typescript" if rel.endswith((".ts", ".tsx")) else "javascript"
    analyzer = javascript.JavaScriptAnalyzer()
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language=lang), textwrap.dedent(code))


def _func(result, qualname):
    return next(f for f in result.module.functions if f.qualname == qualname)


def _effects(result, qualname):
    return [(e.kind, e.op, e.detail) for e in _func(result, qualname).side_effects]


def test_specifier_and_next_paths():
    assert resolve_specifier("./pay.js", "src/routes/x.js") == "src/routes/pay"
    assert resolve_specifier("../db", "src/routes/x.js") == "src/db"
    assert resolve_specifier("stripe", "src/a.js") == "stripe"
    assert next_route_path("pages/api/orders/[id].ts") == ("pages", "/api/orders/{id}")
    assert next_route_path("src/pages/api/index.ts") == ("pages", "/api")
    assert next_route_path("app/(shop)/api/cart/[...slug]/route.ts") == ("app", "/api/cart/{slug}")
    assert next_route_path("app/about/page.tsx") is None


def test_es_and_commonjs_imports_and_exports():
    result = _analyze("src/a.js", """
        import axios from "axios";
        import def, { b as c } from "./b";
        import * as ns from "../lib/ns";
        const { Pool } = require("pg");
        const d = require("./d");
        export function one() {}
        export const two = () => {};
        function three() {}
        export default three;
    """)
    assert result.module.imports == {
        "Pool": "pg.Pool", "axios": "axios", "c": "src/b.b", "d": "src/d", "def": "src/b.default", "ns": "lib/ns",
    }
    assert result.module.exports == {"default": "three", "one": "one", "two": "two"}
    assert [f.qualname for f in result.module.functions] == ["one", "two", "three"]


def test_module_exports_object_and_assignments():
    result = _analyze("svc.js", """
        function a() {}
        const b = async () => {};
        module.exports = { a, renamed: b, inline() {} };
        exports.extra = function () {};
    """)
    assert result.module.exports == {"a": "a", "extra": "extra", "inline": "inline", "renamed": "b"}


def test_side_effects():
    result = _analyze("svc.js", """
        const Stripe = require("stripe");
        const axios = require("axios");
        const fs = require("fs");
        const jwt = require("jsonwebtoken");
        const stripe = new Stripe("k");
        async function f(db, prisma) {
          await fetch("https://api.example.com/x");
          await fetch("https://api.example.com/y", { method: "POST" });
          await axios.get("https://a.example.com");
          await stripe.refunds.create({});
          await stripe.customers.retrieve("c");
          await db.query("UPDATE accounts SET x = 1");
          await prisma.user.findMany();
          await prisma.user.delete({});
          await Order.findById(1);
          await Order.create({});
          Object.create(null);
          fs.writeFileSync("out.txt", "x");
          jwt.sign({}, "s");
          await queue.add("job", {});
        }
    """)
    assert _effects(result, "f") == [
        ("http_out", "read", "https://api.example.com/x"),
        ("http_out", "write", "https://api.example.com/y"),
        ("http_out", "read", "https://a.example.com"),
        ("payment", "write", "stripe"),
        ("payment", "read", "stripe"),
        ("db", "write", "accounts"),
        ("db", "read", "user"),
        ("db", "write", "user"),
        ("db", "read", "Order"),
        ("db", "write", "Order"),
        ("file", "write", "out.txt"),
        ("auth", "write", ""),
        ("queue", "write", "queue"),
    ]


def test_chained_call_falls_back_to_inner_match():
    result = _analyze("q.js", """
        async function f(pool) {
          return (await pool.query("SELECT * FROM orders")).rows.map(r => r.id);
        }
    """)
    assert _effects(result, "f") == [("db", "read", "orders")]


def test_express_routes_mounts_and_middleware():
    result = _analyze("src/app.js", """
        const express = require("express");
        const users = require("./routes/users");
        const { auth } = require("./mw");
        const app = express();
        app.use("/api/users", users);
        app.get("/health", (req, res) => res.send("ok"));
        app.post("/items/:id", auth, async (req, res) => {
          const { qty } = req.body;
          res.json({ id: req.params.id, q: req.query.q });
        });
        app.route("/things/:id").put(auth, users.update).delete(users.remove);
    """)
    names = sorted((e.name, e.handler, tuple(e.middleware)) for e in result.entry_points)
    assert names == [
        ("DELETE /things/{id}", "src/routes/users.remove", ()),
        ("GET /health", "src/app.js::<GET /health>", ()),
        ("POST /items/{id}", "src/app.js::<POST /items/{id}>", ("src/mw.auth",)),
        ("PUT /things/{id}", "src/routes/users.update", ("src/mw.auth",)),
    ]
    assert [(m.prefix, m.target) for m in result.mounts] == [("/api/users", "src/routes/users")]
    handler = _func(result, "<POST /items/{id}>")
    assert sorted((p.name, p.location) for p in handler.params if p.location) == [
        ("id", "path"), ("q", "query"), ("qty", "body"),
    ]
    assert "express" in result.frameworks

def test_fastify_routes_route_options_and_register_prefix():
    result = _analyze("src/server.js", """
        const Fastify = require("fastify");
        const orders = require("./routes/orders");
        const app = Fastify({ logger: true });
        app.register(orders, { prefix: "/api" });
        app.get("/health", async () => ({ ok: true }));
        app.route({ method: "POST", url: "/events/:id", handler: async (request, reply) => {
          await db.save(request.body);
        } });
    """)
    routes = sorted((e.name, e.method, e.path, e.framework) for e in result.entry_points)
    assert routes == [
        ("GET /health", "GET", "/health", "fastify"),
        ("POST /events/{id}", "POST", "/events/{id}", "fastify"),
    ]
    assert [(m.prefix, m.target, m.framework) for m in result.mounts] == [("/api", "src/routes/orders", "fastify")]
    assert "fastify" in result.frameworks


def test_fastify_plugin_parameter_routes():
    result = _analyze("src/routes/orders.js", """
        module.exports = async function orders(fastify) {
          fastify.get("/orders/:id", async (request, reply) => request.params.id);
          fastify.delete("/orders/:id", async (request, reply) => {});
        };
    """)
    assert sorted((e.name, e.framework) for e in result.entry_points) == [
        ("DELETE /orders/{id}", "fastify"),
        ("GET /orders/{id}", "fastify"),
    ]
    assert "fastify" in result.frameworks


def test_nestjs_controller_routes():
    result = _analyze("src/orders.controller.ts", """
        import { Controller, Get, Post } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne() {
            return {};
          }

          @Post()
          create() {
            return {};
          }
        }
    """)

    routes = sorted(
        (e.name, e.handler, e.method, e.path)
        for e in result.entry_points
    )

    assert routes == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
            "GET",
            "/orders/{id}",
        ),
        (
            "POST /orders",
            "src/orders.controller.ts::OrdersController.create",
            "POST",
            "/orders",
        ),
    ]

    assert "nestjs" in result.frameworks

def test_nestjs_parameter_decorators():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller, Get, Post, Param, Query, Body
        } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(
            @Param("id") id: string,
            @Query("status") status: string,
          ) {
            return {};
          }

          @Post()
          create(@Body() order: CreateOrderDto) {
            return {};
          }
        }
    """)

    routes = {
        entry.method: entry
        for entry in result.entry_points
    }

    get_params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in routes["GET"].params
    )

    post_params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in routes["POST"].params
    )

    assert get_params == [
        ("id", "string", True, "path"),
        ("status", "string", True, "query"),
    ]

    assert post_params == [
        ("order", "CreateOrderDto", True, "body"),
    ]

def test_nestjs_parameter_decorators_optional_and_unnamed():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller, Get, Param, Query, Body
        } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(
            @Param() id: string,
            @Query() status?: string,
            @Body() data: CreateOrderDto = {},
          ) {
            return {};
          }
        }
    """)

    entry = result.entry_points[0]

    params = sorted(
        (p.name, p.type, p.required, p.location)
        for p in entry.params
    )

    assert params == [
        ("data", "CreateOrderDto", False, "body"),
        ("id", "string", True, "path"),
        ("status", "string", False, "query"),
    ]


def test_nestjs_parameter_decorators_with_aliased_and_namespace_imports():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller as C,
          Get as G,
          Param as RouteParam,
          Query as RouteQuery,
        } from "@nestjs/common";

        @C("orders")
        export class OrdersController {
          @G(":id")
          findOne(
            @RouteParam("id") id: string,
            @RouteQuery("status") status: string,
          ) {}
        }
    """)

    entry = result.entry_points[0]

    assert sorted(
        (p.name, p.location)
        for p in entry.params
    ) == [
        ("id", "path"),
        ("status", "query"),
    ]

    result = _analyze("src/users.controller.ts", """
        import * as Nest from "@nestjs/common";

        @Nest.Controller("users")
        export class UsersController {
          @Nest.Get(":id")
          findOne(@Nest.Param("id") id: string) {}
        }
    """)

    entry = result.entry_points[0]

    assert [(p.name, p.location) for p in entry.params] == [
        ("id", "path"),
    ]


def test_nestjs_ignores_unrelated_parameter_decorators():
    result = _analyze("src/orders.controller.ts", """
        import { Controller, Get } from "@nestjs/common";
        import { CustomParam } from "some-other-package";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne(@CustomParam("id") id: string) {}
        }
    """)

    entry = result.entry_points[0]
    assert entry.params == []




def test_nestjs_controller_and_get_without_arguments():
    result = _analyze("src/app.controller.ts", """
        import { Controller, Get } from "@nestjs/common";

        @Controller()
        export class AppController {
          @Get()
          getHome() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.method, e.path)
        for e in result.entry_points
    ] == [
        ("GET /", "GET", "/"),
    ]


def test_nestjs_ignores_unimported_and_dynamic_decorators():
    result = _analyze("src/orders.controller.ts", """
        import { Controller } from "@nestjs/common";
        import { Get } from "some-other-package";

        @Controller("orders")
        export class OrdersController {
          @Get(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert result.entry_points == []

    result = _analyze("src/dynamic.controller.ts", """
        import { Controller, Get } from "@nestjs/common";

        @Controller("orders")
        export class OrdersController {
          @Get(ROUTES.show)
          findOne() {
            return {};
          }
        }
    """)

    assert result.entry_points == []

def test_nestjs_controller_with_aliased_imports():
    result = _analyze("src/orders.controller.ts", """
        import {
          Controller as C,
          Get as G,
        } from "@nestjs/common";

        @C("orders")
        export class OrdersController {
          @G(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.handler)
        for e in result.entry_points
    ] == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
        ),
    ]


def test_nestjs_controller_with_namespace_import():
    result = _analyze("src/orders.controller.ts", """
        import * as nest from "@nestjs/common";

        @nest.Controller("orders")
        export class OrdersController {
          @nest.Get(":id")
          findOne() {
            return {};
          }
        }
    """)

    assert [
        (e.name, e.handler)
        for e in result.entry_points
    ] == [
        (
            "GET /orders/{id}",
            "src/orders.controller.ts::OrdersController.findOne",
        ),
    ]

    assert "nestjs" in result.frameworks

def _nest_routes(
    controller_decorator: str,
    imports: str = 'import { Controller, Get } from "@nestjs/common";',
):
    result = _analyze("src/orders.controller.ts", f"""
        {imports}

        {controller_decorator}
        export class OrdersController {{
            @Get(":id")
            findOne() {{
                return {{}};
            }}
        }}
    """)
    return [(e.name, e.handler) for e in result.entry_points]


def test_nestjs_object_form_controller_path():
    expected = [
        ("GET /orders/{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]

    assert _nest_routes('@Controller({ path: "orders" })') == expected
    assert _nest_routes('@Controller({ path: "/orders" })') == expected
    assert _nest_routes("@Controller({ 'path': `orders` })") == expected

    assert _nest_routes(
        '@C({ path: "orders" })',
        imports='import { Controller as C, Get } from "@nestjs/common";',
    ) == expected

    assert _nest_routes(
        '@nest.Controller({ path: "orders" })',
        imports='''
            import * as nest from "@nestjs/common";
            import { Get } from "@nestjs/common";
        ''',
    ) == expected


def test_nestjs_object_form_controller_without_path():
    expected = [
        ("GET /{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]

    assert _nest_routes("@Controller({})") == expected
    assert _nest_routes(
        '@Controller({ host: "admin.example.com" })'
    ) == expected


def test_nestjs_object_form_controller_with_other_options():
    assert _nest_routes(
        '@Controller({ host: "admin.example.com", path: "orders", version: "1" })'
    ) == [
        ("GET /orders/{id}", "src/orders.controller.ts::OrdersController.findOne")
    ]


def test_nestjs_object_form_controller_skips_dynamic_paths():
    assert _nest_routes("@Controller({ path: prefix })") == []
    assert _nest_routes("@Controller({ path })") == []
    assert _nest_routes("@Controller({ ...options })") == []
    assert _nest_routes('@Controller({ path: ["orders", "users"] })') == []
    assert _nest_routes('@Controller({ ["path"]: "orders" })') == []
    assert _nest_routes(
        '@Controller({ path: "orders", path: "users" })'
    ) == []

    assert _nest_routes(
        "@Controller({ path: `/api/${version}` })"
    ) == []

    assert _nest_routes(
        '@Controller({ path: `orders/${tenant}` })'
    ) == []


def test_nestjs_global_prefix_detection():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix("api");
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.excluded_routes == []
    assert config.valid is True


def test_nestjs_global_prefix_ignores_dynamic_values():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix(process.env.API_PREFIX);
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix is None
    assert config.valid is False


def test_nestjs_global_prefix_with_namespace_import():
    result = _analyze("src/main.ts", """
        import * as nest from "@nestjs/core";

        async function bootstrap() {
            const app = await nest.NestFactory.create(AppModule);
            app.setGlobalPrefix("/api");
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "/api"
    assert config.valid is True


def test_nestjs_global_prefix_with_static_template_string():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);
            app.setGlobalPrefix(`api/v1`);
        }
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api/v1"
    assert config.valid is True


def test_nestjs_global_prefix_with_static_exclusions():
    result = _analyze("src/main.ts", """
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
    """)

    assert len(result.nestjs_global_prefixes) == 1
    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is True
    assert config.excluded_routes == [
        ("health", None),
        ("metrics", "GET"),
    ]


def test_nestjs_global_prefix_with_string_method_exclusion():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [
                    { path: "metrics", method: "GET" },
                ],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.valid is True
    assert config.excluded_routes == [("metrics", "GET")]


def test_nestjs_global_prefix_with_dynamic_exclusions_is_invalid():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [process.env.HEALTH_PATH],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is False


def test_nestjs_global_prefix_with_unknown_exclusion_method_is_invalid():
    result = _analyze("src/main.ts", """
        import { NestFactory } from "@nestjs/core";

        async function bootstrap() {
            const app = await NestFactory.create(AppModule);

            app.setGlobalPrefix("api", {
                exclude: [
                    { path: "metrics", method: UNKNOWN_METHOD },
                ],
            });
        }
    """)

    config = result.nestjs_global_prefixes[0]

    assert config.prefix == "api"
    assert config.valid is False


def test_axios_instance_named_api_is_not_a_route():
    result = _analyze("client.js", """
        import axios from "axios";
        const api = axios.create({ baseURL: "/x" });
        export async function save(data) { return api.post("/orders", data); }
    """)
    assert result.entry_points == []


def test_next_pages_router_methods_from_switch_and_checks():
    result = _analyze("pages/api/items/[id].ts", """
        import type { NextApiRequest, NextApiResponse } from "next";
        export default async function handler(req: NextApiRequest, res: NextApiResponse) {
          if (req.method !== "POST") return res.status(405).end();
          res.json({});
        }
    """)
    assert [(e.name, e.handler) for e in result.entry_points] == [
        ("POST /api/items/{id}", "pages/api/items/[id].ts::handler"),
    ]
    assert _func(result, "handler").params[0].type == "NextApiRequest"


def test_next_app_router_exports_and_body_params():
    result = _analyze("app/api/cart/route.ts", """
        import { NextResponse } from "next/server";
        export async function GET(request: Request) { return NextResponse.json({}); }
        export const POST = async (request: Request) => {
          const { sku, qty } = await request.json();
          return NextResponse.json({ sku, qty });
        };
    """)
    assert sorted(e.name for e in result.entry_points) == ["GET /api/cart", "POST /api/cart"]
    assert sorted((p.name, p.location) for p in _func(result, "POST").params if p.location) == [
        ("qty", "body"), ("sku", "body"),
    ]


def test_next_server_actions_are_post_entry_points():
    result = _analyze("app/actions/cart.ts", """
        // a server-action module
        "use server";
        export async function addItem(sku: string) { await db.insert(sku); }
        export const removeItem = async (sku: string) => {};
        export function total() {}
        async function helper() {}
    """)
    assert sorted((e.kind, e.framework, e.method, e.name, e.path, e.handler) for e in result.entry_points) == [
        ("http_route", "nextjs", "POST", "POST action addItem", None, "app/actions/cart.ts::addItem"),
        ("http_route", "nextjs", "POST", "POST action removeItem", None, "app/actions/cart.ts::removeItem"),
    ]
    assert "nextjs" in result.frameworks


def test_use_server_directive_only_as_first_statement():
    # "use client" marks the module for the browser, not as a server-action module.
    assert _analyze("lib/client.ts", """
        "use client";
        export async function save() {}
    """).entry_points == []
    # Inside a function the directive marks that function, not the whole module.
    assert _analyze("lib/util.ts", """
        export function load() {
          "use server";
        }
        export async function save() {}
    """).entry_points == []
    # A route file already yields one entry point per exported method.
    assert [e.name for e in _analyze("app/api/cart/route.ts", """
        "use server";
        export async function POST() {}
    """).entry_points] == ["POST /api/cart"]
    # Several directives share one prologue: a real Next.js build still reads
    # "use server" after "use strict".
    assert [e.name for e in _analyze("app/actions/strict.ts", """
        'use strict';
        'use server';
        export async function addItem() {}
    """).entry_points] == ["POST action addItem"]
    # Any other statement before the directive ends the prologue.
    assert _analyze("app/actions/late.ts", """
        const routes = {};
        'use server';
        export async function save() {}
    """).entry_points == []


def test_jobs_workers_consumers_cli():
    result = _analyze("jobs.js", """
        const cron = require("node-cron");
        const { Worker } = require("bullmq");
        const { program } = require("commander");
        function nightly() {}
        cron.schedule("0 1 * * *", nightly);
        new Worker("mail", async (job) => {});
        channel.consume("events", (msg) => {});
        program.command("sync <id>").description("x").action(async (id) => {});
    """)
    assert sorted((e.kind, e.name, e.handler) for e in result.entry_points) == [
        ("cli_command", "cli sync", "jobs.js::<cli sync>"),
        ("message_handler", "consumer events", "jobs.js::<consumer events>"),
        ("message_handler", "worker mail", "jobs.js::<worker mail>"),
        ("scheduled_job", "job 0 1 * * *", "jobs.js::nightly"),
    ]


def test_inline_handler_calls_not_double_counted():
    result = _analyze("r.js", """
        const express = require("express");
        const router = express.Router();
        function register() {
          router.post("/pay", async (req, res) => { await stripe.charges.create({}); });
        }
    """)
    assert _effects(result, "register") == []
    assert [e[0] for e in _effects(result, "<POST /pay>")] == ["payment"]


def test_tsx_and_syntax_errors():
    ok = _analyze("Button.tsx", "export const B = ({ x }: { x: string }) => <b>{x}</b>;\n")
    assert ok.module.parse_error is None
    bad = _analyze("bad.js", "function (\n")
    assert bad.module.parse_error == "syntax errors (partial parse)"
