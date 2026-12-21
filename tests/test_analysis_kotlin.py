from __future__ import annotations

import functools
import itertools
import json
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from legacy2mcp.analysis import frameworks as fw_detect
from legacy2mcp.analysis.analyzers import kotlin
from legacy2mcp.analysis.analyzers.java import join_route
from legacy2mcp.analysis.analyzers.kotlin import (
    _FUN_DECL_RE,
    entry_marker_lines,
    lost_entry_lines,
    module_name,
    strip_comments,
    strip_noncode,
)
from legacy2mcp.analysis.generate import build_config
from legacy2mcp.analysis.generate.config import GenerateError
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.tools.propose import propose_tools
from legacy2mcp.analysis.walk import MAX_FILE_BYTES, SourceFile

pytestmark = pytest.mark.skipif(not kotlin.available(), reason="tree-sitter-kotlin not installed")


def _analyze(rel: str, code: str):
    # The plan's snippets open with `'''\n` but their line assertions count the
    # first content line as line 1, so drop the leading blank lines after dedent.
    analyzer = kotlin.KotlinAnalyzer()
    text = textwrap.dedent(code).lstrip("\n")
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language="kotlin"), text)


def _func(result, qualname):
    return next(f for f in result.module.functions if f.qualname == qualname)


def _mod(analysis, path):
    return next(m for m in analysis.modules if m.path == path)


def _write(tmp_path, name, code):
    (tmp_path / name).write_text(textwrap.dedent(code).lstrip("\n"), encoding="utf-8")


def _effects(result, qualname):
    return [(e.kind, e.op, e.detail) for e in _func(result, qualname).side_effects]


def test_package_imports_and_module_name():
    result = _analyze("src/main/kotlin/com/shop/OrderController.kt", '''
        package com.shop.controller
        import com.shop.service.OrderService
        import com.shop.repository.OrderRepository as Orders
        import org.springframework.web.bind.annotation.*
        class OrderController(private val orders: OrderService)
    ''')
    m = result.module
    assert m.language == "kotlin" and m.parse_error is None
    assert m.name == "com.shop.controller.OrderController"
    assert m.imports == {"OrderService": "com.shop.service.OrderService", "Orders": "com.shop.repository.OrderRepository"}
    assert [c.name for c in m.classes] == ["OrderController"] and m.classes[0].methods == []


def test_methods_qualnames_params_and_suspend():
    result = _analyze("OrderService.kt", '''
        package com.shop
        class OrderService(private val repo: OrderRepository) {
            suspend fun find(id: Long): Order? = repo.findById(id)
            fun create(req: CreateOrder): Order = repo.save(req)
        }
    ''')
    assert [f.qualname for f in result.module.functions] == ["OrderService.find", "OrderService.create"]
    find = _func(result, "OrderService.find")
    assert find.is_async is True and find.line == 3
    assert [(p.name, p.type) for p in find.params] == [("id", "Long")]


def test_nested_types_companion_and_top_level_functions():
    result = _analyze("Registry.kt", '''
        package com.shop
        object PaymentClient {
            fun charge(amount: Int) {}
        }
        class Outer {
            class Inner {
                fun ping() {}
            }
            companion object {
                fun make(): Outer = Outer()
            }
        }
        fun Application.module() {
            PaymentClient.charge(1)
        }
    ''')
    assert result.module.name == "com.shop.PaymentClient"
    assert {c.name: c.methods for c in result.module.classes} == {
        "PaymentClient": ["PaymentClient.charge"], "Outer": [], "Outer.Inner": ["Outer.Inner.ping"],
        "Outer.Companion": ["Outer.Companion.make"]}
    assert "module" in [f.qualname for f in result.module.functions]


def test_overloads_merge_into_one_function():
    result = _analyze("Calc.kt", '''
        package com.shop
        class Calc {
            fun add(a: Int): Int = a
            fun add(a: Int, b: Int): Int = a + b
        }
    ''')
    f = _func(result, "Calc.add")
    assert f.line == 3 and f.end_line == 4 and [p.name for p in f.params] == ["a"]
    assert [f.qualname for f in result.module.functions].count("Calc.add") == 1


def test_module_name_fallbacks():
    assert module_name("com.shop", None, "src/Routes.kt") == "com.shop.RoutesKt"
    assert module_name("", "ShopMain", "Main.kt") == "ShopMain"
    assert module_name("", None, "Util.kt") == "UtilKt"


def test_empty_and_comment_only_files():
    for code in ("", "\n\n", "/** just a comment */\n", "// note\n"):
        m = _analyze("Empty.kt", code).module
        assert m.functions == [] and m.classes == [] and m.parse_error is None


def test_crlf_line_numbers_match_lf():
    code = "package com.shop\nclass A {\n    fun one() = 1\n}\n"
    lf = _analyze("A.kt", code).module.functions
    crlf = _analyze("A.kt", code.replace("\n", "\r\n")).module.functions
    assert [(f.qualname, f.line, f.end_line) for f in crlf] == [(f.qualname, f.line, f.end_line) for f in lf]


def test_typed_receiver_call_string_and_line():
    result = _analyze("OrderController.kt", '''
        package com.shop.controller
        import com.shop.service.OrderService
        class OrderController(private val orders: OrderService) {
            fun create(req: CreateOrder): Order {
                return orders.create(req)
            }
        }
    ''')
    f = _func(result, "OrderController.create")
    assert f.calls == ["com.shop.service.OrderService.OrderService.create"]
    assert f.call_sites == {"com.shop.service.OrderService.OrderService.create": 5}


# Receiver resolution: a receiver split over lines or interrupted by a
# comment keeps its identifier path; `this.X` names the class member; an
# aliased or fully-qualified type spelling maps to the imported/qualified
# type; a bare call in a top-level function displays without a leading dot.

def test_receiver_split_across_lines_resolves():
    result = _analyze("Split.kt", '''
        package com.shop
        class Ctl(private val orders: OrderRepository) {
            fun oneLine(o: Order) = orders.save(o)
            fun splitLine(o: Order) {
                orders
                    .save(o)
            }
        }
    ''')
    expected = ["com.shop.OrderRepository.OrderRepository.save"]
    assert _func(result, "Ctl.oneLine").calls == expected
    assert _func(result, "Ctl.splitLine").calls == expected
    assert _effects(result, "Ctl.oneLine") == [("db", "write", "OrderRepository")]
    assert _effects(result, "Ctl.splitLine") == _effects(result, "Ctl.oneLine")
    assert all("\n" not in c for f in result.module.functions for c in f.calls)


def test_multiline_webclient_chain_writes_http_out():
    result = _analyze("Chain.kt", '''
        package com.shop
        class Ctl(private val webClient: WebClient) {
            fun chain(url: String) {
                webClient
                    .post()
                    .uri(url)
                    .retrieve()
            }
            fun chainOneLine(url: String) = webClient.post().uri(url).retrieve()
        }
    ''')
    assert _effects(result, "Ctl.chain") == [("http_out", "write", "")]
    assert _effects(result, "Ctl.chain") == _effects(result, "Ctl.chainOneLine")
    assert all("\n" not in c for f in result.module.functions for c in f.calls)


def test_space_and_comment_before_dot_keep_the_receiver():
    result = _analyze("Gap.kt", '''
        package com.shop
        class Ctl(private val orders: OrderRepository) {
            fun spaceBeforeDot(o: Order) = orders .deleteAll()
            fun commentBeforeDot(o: Order) = orders /* c */ .delete(o)
        }
    ''')
    assert _effects(result, "Ctl.spaceBeforeDot") == [("db", "write", "OrderRepository")]
    assert _effects(result, "Ctl.commentBeforeDot") == [("db", "write", "OrderRepository")]
    assert all("/*" not in c and "\n" not in c for f in result.module.functions for c in f.calls)


def test_this_property_receiver_resolves_like_the_bare_form():
    result = _analyze("ThisProp.kt", '''
        package com.shop
        import org.springframework.web.client.RestTemplate
        class OrderService(private val orders: OrderRepository, val rt: RestTemplate) {
            fun bare(id: Long) { orders.deleteById(id) }
            fun explicit(id: Long) { this.orders.deleteById(id) }
            fun http(u: String) { this.rt.getForObject(u, String::class.java) }
        }
    ''')
    assert _func(result, "OrderService.explicit").calls == _func(result, "OrderService.bare").calls
    assert _func(result, "OrderService.explicit").calls == ["com.shop.OrderRepository.OrderRepository.deleteById"]
    assert _effects(result, "OrderService.explicit") == _effects(result, "OrderService.bare")
    assert _effects(result, "OrderService.explicit") == [("db", "write", "OrderRepository")]
    assert _effects(result, "OrderService.http") == [("http_out", "read", "")]


def test_local_cannot_shadow_this_property():
    result = _analyze("Shadow.kt", '''
        package com.shop
        class Ctl(private val orders: OrderRepository) {
            fun run() {
                val orders: String = "orders"
                this.orders.deleteAll()
            }
        }
    ''')
    assert _func(result, "Ctl.run").calls == ["com.shop.OrderRepository.OrderRepository.deleteAll"]
    assert _effects(result, "Ctl.run") == [("db", "write", "OrderRepository")]


def test_aliased_import_type_maps_to_the_imported_type():
    result = _analyze("Alias.kt", '''
        package com.shop
        import com.shop.repository.OrderRepository as Orders
        class Ctl(private val repo: Orders) {
            fun purge() = repo.deleteAll()
        }
    ''')
    assert _func(result, "Ctl.purge").calls == [
        "com.shop.repository.OrderRepository.OrderRepository.deleteAll"
    ]
    assert _effects(result, "Ctl.purge") == [("db", "write", "OrderRepository")]


def test_fully_qualified_type_reference_classifies_by_its_simple_name():
    result = _analyze("Fqn.kt", '''
        package com.shop
        class Ctl(
            private val mail: org.springframework.mail.javamail.JavaMailSender,
            private val jdbc: org.springframework.jdbc.core.JdbcTemplate,
        ) {
            fun notify() { mail.send(null) }
            fun migrate() { jdbc.update("DELETE FROM orders") }
        }
    ''')
    assert _func(result, "Ctl.notify").calls == ["org.springframework.mail.javamail.JavaMailSender.send"]
    assert _effects(result, "Ctl.notify") == [("email", "write", "")]
    assert _func(result, "Ctl.migrate").calls == ["org.springframework.jdbc.core.JdbcTemplate.update"]
    assert _effects(result, "Ctl.migrate") == [("db", "write", "orders")]


def test_dotted_local_type_is_fully_qualified():
    result = _analyze("FqnLocal.kt", '''
        package com.shop
        import org.springframework.web.client.RestTemplate
        class Ctl(private val rt: RestTemplate) {
            fun fetch(u: String) {
                val x: org.springframework.web.client.RestTemplate = rt
                x.getForObject(u, String::class.java)
            }
        }
    ''')
    assert _func(result, "Ctl.fetch").calls == ["org.springframework.web.client.RestTemplate.getForObject"]
    assert _effects(result, "Ctl.fetch") == [("http_out", "read", "")]


def test_aliased_repository_resolves_cross_file():     # mirrors test_cross_file_injected_call_resolves
    from legacy2mcp.analysis.graph.resolve import Resolver

    caller = _analyze("Controller.kt", "package com.shop.web\n"
                      "import com.shop.data.OrderRepository as Orders\n"
                      "class OrderController(private val repo: Orders) {\n"
                      "    fun purge() = repo.deleteAll()\n}\n")
    repo = _analyze("Repository.kt", "package com.shop.data\n"
                    "class OrderRepository {\n    fun deleteAll() {}\n}\n")
    resolver = Resolver([caller.module, repo.module])
    target = resolver.function(_func(caller, "OrderController.purge").calls[0],
                               caller_module=caller.module, caller_qualname="OrderController.purge")
    assert target == "Repository.kt::OrderRepository.deleteAll"


def test_top_level_property_keeps_type_arguments_out_of_its_type():
    result = _analyze("Top.kt", '''
        package com.shop
        val orders: JpaRepository<Order, Long> = TODO()
        fun a(x: Order) { orders.save(x) }
    ''')
    assert _func(result, "a").calls == ["com.shop.JpaRepository.JpaRepository.save"]
    assert _effects(result, "a") == [("db", "write", "JpaRepository")]


def test_bare_call_in_top_level_extension_displays_without_leading_dot():
    result = _analyze("Ext.kt", '''
        package com.shop
        fun OrderRepository.purge() = deleteAll()
    ''')
    assert _func(result, "purge").side_effects[0].call == "deleteAll"


def test_same_package_type_without_import():
    result = _analyze("OrderService.kt", '''
        package com.shop.service
        class OrderService(private val repo: OrderRepository) {
            fun all() = repo.findAll()
        }
    ''')
    assert _func(result, "OrderService.all").calls == ["com.shop.service.OrderRepository.OrderRepository.findAll"]


def test_nested_object_companion_and_bare_calls():
    result = _analyze("Calls.kt", '''
        package com.shop
        import com.shop.other.Outer
        class Caller(private val inner: Outer.Inner, val orders: OrderService) {
            fun run() {
                inner.ping()
                Registry.reset()
                OrderService.Companion.new()
                validate()
                helper()
            }
            fun validate() {}
        }
        object Registry {
            fun reset() {}
        }
        fun helper() {}
    ''')
    assert _func(result, "Caller.run").calls == [
        "com.shop.Caller.Caller.validate",
        "com.shop.OrderService.OrderService.Companion.new",
        "com.shop.Registry.Registry.reset",
        "com.shop.other.Outer.Outer.Inner.ping",
        "helper",
    ]


def test_inferred_initializers_and_extension_receiver():
    result = _analyze("Routes.kt", '''
        package com.shop
        import com.shop.service.OrderService
        class Holder {
            private val svc = OrderService()
            lateinit var late: OrderService
            fun a() = svc.create()
            fun b() = late.create()
        }
        fun Route.orderRoutes(service: OrderService) {
            service.create()
        }
    ''')
    target = "com.shop.service.OrderService.OrderService.create"
    assert _func(result, "Holder.a").calls == [target]
    assert _func(result, "Holder.b").calls == [target]
    assert _func(result, "orderRoutes").calls == [target]


def test_cross_file_injected_call_resolves():                       # mirrors tests/test_analysis_java.py:389-415
    from legacy2mcp.analysis.graph.resolve import Resolver

    controller = _analyze("Controller.kt", "package com.shop\nimport com.shop.svc.OrderService\n"
                          "class OrderController(private val orders: OrderService) {\n    fun create() = orders.create()\n}\n")
    service = _analyze("Service.kt", "package com.shop.svc\nclass OrderService {\n    fun create() = 1\n}\n")
    resolver = Resolver([controller.module, service.module])
    target = resolver.function(_func(controller, "OrderController.create").calls[0],
                               caller_module=controller.module, caller_qualname="OrderController.create")
    assert target == "Service.kt::OrderService.create"


def test_constructor_calls_are_not_recorded():
    result = _analyze("Factory.kt", '''
        package com.shop
        import com.shop.other.Outer
        import java.util.HashMap
        class ThingFactory {
            fun make(): Outer = Outer()
            fun map(): HashMap = HashMap()
            fun reset(): Unit = Registry.reset()
            fun registry(): Registry = Registry()
        }
        object Registry {
            fun reset() {}
        }
    ''')
    assert _func(result, "ThingFactory.make").calls == []
    assert _func(result, "ThingFactory.map").calls == []
    assert _func(result, "ThingFactory.registry").calls == []
    assert _func(result, "ThingFactory.reset").calls == ["com.shop.Registry.Registry.reset"]


def test_spring_data_repository_effects():
    result = _analyze("OrderService.kt", '''
        package com.shop
        class OrderService(private val orders: OrderRepository) {
            fun all() = orders.findAll()
            fun save(o: Order) = orders.save(o)
        }
    ''')
    assert _effects(result, "OrderService.all") == [("db", "read", "OrderRepository")]
    assert _effects(result, "OrderService.save") == [("db", "write", "OrderRepository")]


def test_spring_data_interface_declared_in_file_with_nonstandard_name():
    result = _analyze("OwnerStore.kt", '''
        package com.shop
        import org.springframework.data.repository.CrudRepository
        interface OwnerStore : CrudRepository<Owner, Long> {
            fun findByName(name: String): Owner?
        }
        class OwnerService(private val store: OwnerStore) {
            fun get(name: String) = store.findByName(name)
            fun put(o: Owner) = store.save(o)
        }
    ''')
    assert _effects(result, "OwnerService.get") == [("db", "read", "OwnerStore")]
    assert _effects(result, "OwnerService.put") == [("db", "write", "OwnerStore")]


def test_jdbc_template_and_literal_sql():
    result = _analyze("AuditService.kt", '''
        package com.shop
        import org.springframework.jdbc.core.JdbcTemplate
        class AuditService(private val jdbc: JdbcTemplate) {
            fun count() = jdbc.queryForObject("select count(*) from audit_log", Long::class.java)
            fun clear() = jdbc.update("delete from audit_log")
        }
    ''')
    assert _effects(result, "AuditService.count") == [("db", "read", "audit_log")]
    assert _effects(result, "AuditService.clear") == [("db", "write", "audit_log")]


def test_exposed_write_and_read_with_evidence():
    result = _analyze("OrderTable.kt", '''
        package com.shop.table
        import org.jetbrains.exposed.dao.id.IntIdTable
        import org.jetbrains.exposed.sql.deleteWhere
        object OrderTable : IntIdTable("orders") {
            val status = varchar("status", 32)
        }
        class Orders {
            fun add() = OrderTable.insert { it[status] = "new" }
            fun all() = OrderTable.selectAll()
            fun purge() = OrderTable.deleteWhere { OrderTable.status eq "old" }
        }
    ''')
    assert _effects(result, "Orders.add") == [("db", "write", "OrderTable")]
    assert _effects(result, "Orders.all") == [("db", "read", "OrderTable")]
    assert _effects(result, "Orders.purge") == [("db", "write", "OrderTable")]


def test_exposed_rule_needs_evidence_and_a_type_receiver():
    result = _analyze("NoEvidence.kt", '''
        package com.shop
        class OrderService(private val svc: Helper) {
            fun a() = svc.update(1)
            fun b() = Orders.update {}
        }
    ''')
    assert _effects(result, "OrderService.a") == []
    assert _effects(result, "OrderService.b") == []


def test_http_mail_payment_queue_effects():
    result = _analyze("PaymentService.kt", '''
        package com.shop.service
        import com.stripe.model.Charge
        import org.springframework.mail.javamail.JavaMailSender
        import org.springframework.kafka.core.KafkaTemplate
        import org.springframework.web.client.RestTemplate
        class PaymentService(private val http: RestTemplate, private val mail: JavaMailSender, private val kafka: KafkaTemplate<String, Order>) {
            fun charge(req: PaymentRequest): Receipt {
                val r = http.postForObject("https://payments.example.com/charge", req, Receipt::class.java)
                Charge.create(mapOf("amount" to 1))
                mail.send(r)
                kafka.send("orders", r)
                return r
            }
            fun peek() = http.getForObject("/internal/health", String::class.java)
        }
    ''')
    assert _effects(result, "PaymentService.charge") == [
        ("http_out", "write", "https://payments.example.com/charge"),
        ("payment", "write", "Charge"),
        ("email", "write", ""),
        ("queue", "write", "orders"),
    ]
    assert _effects(result, "PaymentService.peek") == [("http_out", "read", "/internal/health")]


def test_fully_qualified_stripe_local_is_a_payment():
    # Round-1 item 7c: a local typed with the fully-qualified Stripe class
    # resolves the same payment effect as the imported spelling.
    result = _analyze("Pay.kt", '''
        package com.shop
        class Pay {
            fun go() {
                val c: com.stripe.model.Charge = TODO()
                c.create(mapOf("amount" to 1))
            }
        }
    ''')
    assert _effects(result, "Pay.go") == [("payment", "write", "Charge")]


def test_ordinary_service_and_logger_have_no_effects():
    result = _analyze("OrderController.kt", '''
        package com.shop
        class OrderController(private val orders: OrderService, private val log: Logger) {
            fun create(req: CreateOrder) {
                log.info("creating")
                orders.create(req)
            }
        }
    ''')
    assert _effects(result, "OrderController.create") == []


def test_spring_routes_params_and_security():
    result = _analyze("OrderController.kt", '''
        package com.shop.controller
        import org.springframework.security.access.prepost.PreAuthorize
        import org.springframework.web.bind.annotation.*
        @RestController
        @RequestMapping("/api/orders")
        class OrderController(private val orders: OrderService) {
            @GetMapping
            fun list(@RequestParam(name = "status", required = false) status: String?): List<Order> = orders.findAll()
            @GetMapping("/{id}")
            fun get(@PathVariable id: Long): Order = orders.find(id)
            @PostMapping("/{id}/pay")
            @PreAuthorize("hasRole('ADMIN')")
            fun pay(@PathVariable id: Long, @RequestBody req: PaymentRequest): Receipt = orders.pay(id, req)
            @Secured("ROLE_ADMIN")
            @DeleteMapping("/{id}")
            fun remove(@PathVariable id: Long) = orders.deleteById(id)
        }
    ''')
    eps = {e.name: e for e in result.entry_points}
    assert sorted(eps) == ["DELETE /api/orders/{id}", "GET /api/orders", "GET /api/orders/{id}", "POST /api/orders/{id}/pay"]
    assert eps["GET /api/orders/{id}"].handler == "OrderController.kt::OrderController.get"
    assert eps["GET /api/orders/{id}"].framework == "spring" and eps["GET /api/orders/{id}"].method == "GET"
    assert [(p.name, p.location, p.required) for p in eps["GET /api/orders"].params] == [("status", "query", False)]
    assert [(p.name, p.location) for p in eps["POST /api/orders/{id}/pay"].params] == [("id", "path"), ("req", "body")]
    assert eps["POST /api/orders/{id}/pay"].middleware == ["spring_security.PreAuthorize"]
    assert eps["DELETE /api/orders/{id}"].middleware == ["spring_security.Secured"]
    assert "spring" in result.frameworks


def test_request_mapping_methods_and_any():
    result = _analyze("SearchController.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class SearchController {
            @RequestMapping("/search", method = [RequestMethod.POST])
            fun search() = 1
            @RequestMapping("/any")
            fun any() = 1
        }
    ''')
    eps = {e.name: e for e in result.entry_points}
    assert eps["POST /search"].method == "POST" and eps["ANY /any"].method == "ANY"


def test_class_level_security_propagates():
    result = _analyze("AdminController.kt", '''
        package com.shop
        import org.springframework.security.access.prepost.PreAuthorize
        import org.springframework.web.bind.annotation.*
        @RestController
        @PreAuthorize("hasRole('ADMIN')")
        class AdminController {
            @GetMapping("/admin/users")
            fun users() = 1
        }
    ''')
    assert result.entry_points[0].middleware == ["spring_security.PreAuthorize"]


def test_fully_qualified_annotations_and_use_site_targets():
    result = _analyze("FqController.kt", '''
        package com.shop
        class FqController {
            @field:Autowired lateinit var users: UserRepo
            @org.springframework.web.bind.annotation.GetMapping("/fq")
            fun fq() = users.findAll()
        }
    ''')
    assert [e.name for e in result.entry_points] == ["GET /fq"]
    assert _func(result, "FqController.fq").calls == ["com.shop.UserRepo.UserRepo.findAll"]


def test_scheduled_entry():
    result = _analyze("CleanupJob.kt", '''
        package com.shop
        import org.springframework.scheduling.annotation.Scheduled
        import org.springframework.stereotype.Component
        @Component
        class CleanupJob(private val repo: OrderRepository) {
            @Scheduled(cron = "0 0 * * * *")
            fun cleanup() { repo.deleteAll() }
        }
    ''')
    [ep] = result.entry_points
    assert (ep.kind, ep.framework, ep.name, ep.line) == ("scheduled_job", "spring", "job cleanup", 7)
    assert ep.handler == "CleanupJob.kt::CleanupJob.cleanup"
    assert ("db", "write", "OrderRepository") in _effects(result, "CleanupJob.cleanup")


def test_aliased_mapping_annotation_is_a_route():
    result = _analyze("AliasCtl.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.GetMapping as Get
        import org.springframework.web.bind.annotation.RestController
        @RestController
        class AliasCtl {
            @Get("/a")
            fun a(): String = "a"
        }
    ''')
    assert result.module.parse_error is None
    [ep] = result.entry_points
    assert (ep.kind, ep.method, ep.path, ep.handler) == ("http_route", "GET", "/a", "AliasCtl.kt::AliasCtl.a")


def test_qualified_annotation_is_not_shadowed_by_alias():
    # A qualified annotation keeps its own last segment: an alias of the same
    # short name (`import bar.Baz as GetMapping`) cannot steal it (item 18).
    result = _analyze("Q.kt", '''
        package com.shop
        import bar.Baz as GetMapping
        @RestController
        class Ctl {
            @org.springframework.web.bind.annotation.GetMapping("/x")
            fun x(): String = "x"
        }
    ''')
    [ep] = result.entry_points
    assert (ep.method, ep.path) == ("GET", "/x")


def test_aliased_scheduled_annotation_is_a_job():
    result = _analyze("AliasJob.kt", '''
        package com.shop
        import org.springframework.scheduling.annotation.Scheduled as Cron
        import org.springframework.stereotype.Component
        @Component
        class AliasJob {
            @Cron(fixedDelay = 1000)
            fun tick() {}
        }
    ''')
    [ep] = result.entry_points
    assert (ep.kind, ep.framework, ep.name) == ("scheduled_job", "spring", "job tick")


def test_aliased_preauthorize_is_middleware():
    result = _analyze("AliasAdmin.kt", '''
        package com.shop
        import org.springframework.security.access.prepost.PreAuthorize as Auth
        import org.springframework.web.bind.annotation.PostMapping
        import org.springframework.web.bind.annotation.RestController
        @RestController
        class AliasAdmin {
            @PostMapping("/b")
            @Auth("hasRole('ADMIN')")
            fun b(): String = "b"
        }
    ''')
    [ep] = result.entry_points
    assert (ep.method, ep.path) == ("POST", "/b")
    assert ep.middleware == ["spring_security.PreAuthorize"]


def test_aliased_class_level_annotations_propagate():
    # Class-level aliases resolve like method-level ones: `RestController as
    # Rest` marks the framework and `RequestMapping as Map` prefixes every
    # handler route in the class.
    result = _analyze("AliasCls.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RequestMapping as Map
        import org.springframework.web.bind.annotation.RestController as Rest
        @Rest
        @Map("/api")
        class AliasCls {
            @GetMapping("/a")
            fun a(): String = "a"
        }
    ''')
    assert result.frameworks == {"spring"}
    [ep] = result.entry_points
    assert (ep.method, ep.path, ep.handler) == ("GET", "/api/a", "AliasCls.kt::AliasCls.a")


def test_aliased_request_param_keeps_its_location():
    # `_params_of` resolves written annotation names through the imports, so
    # an aliased `@RequestParam` binds like the plain one (item 30).
    result = _analyze("AliasParam.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RequestParam as Param
        class AliasParam {
            @GetMapping("/a")
            fun a(@Param("id") id: String): String = id
        }
    ''')
    [ep] = result.entry_points
    assert [(p.name, p.location) for p in ep.params] == [("id", "query")]


def test_aliased_annotation_emitting_does_not_count_as_lost_in_the_guard():
    # The parse-error guard sweeps markers with the same alias resolution as the
    # entry walk: a line whose aliased marker DID emit must not be reported lost.
    result = _analyze("GuardAlias.kt", '''package com.shop
import org.springframework.web.bind.annotation.GetMapping as Get
import org.springframework.web.bind.annotation.PostMapping
import org.springframework.web.bind.annotation.RestController
@RestController
class GuardAlias {
    @Get("/ok")
    fun ok() = 1
    context(_: KaSession)
    @PostMapping("/lost")
    fun lost() = 2
}
''')
    assert result.module.parse_error is not None
    assert "1 entry point not parsed (line 10)" in result.module.parse_error
    assert [e.name for e in result.entry_points] == ["GET /ok"]


def test_parse_error_keeps_surviving_routes_and_names_the_lost_one():   # real trigger: context parameters
    result = _analyze("AController.kt", '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
class AController {
    @GetMapping("/ok")
    fun ok() = 1
    context(_: KaSession)
    @PostMapping("/lost")
    fun lost() = 2
}
''')
    assert result.module.parse_error.startswith("tree-sitter reported syntax errors; parsed partially")
    assert "1 entry point not parsed (line 8)" in result.module.parse_error
    assert [e.name for e in result.entry_points] == ["GET /ok"]


def test_guard_reports_routes_lost_after_a_when_guard():                # real trigger: `is T if cond ->`
    result = _analyze("BController.kt", '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
class BController {
    @GetMapping("/ok")
    fun ok() = 1
    fun mid(x: Any, flag: Boolean): Int = when (x) {
        is String if flag -> 1
        else -> 0
    }
    @PostMapping("/lost")
    fun lost() = 2
}
''')
    assert "1 entry point not parsed (line 11)" in result.module.parse_error
    assert [e.name for e in result.entry_points] == ["GET /ok"]


def test_guard_ignores_class_level_mapping():                           # Review Focus 5
    code = '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
@RequestMapping("/api")
class CController {
    @GetMapping("/ok")
    fun ok() = 1
}
'''
    result = _analyze("CController.kt", code)
    assert result.module.parse_error is None
    assert entry_marker_lines(code) == [6]


def test_replacement_characters_do_not_crash():                          # Review Focus 3
    result = _analyze("D.kt", "package com.shop\nclass D {\n    fun \ufffd() = 1\n    fun ok() = 2\n}\n")
    assert result.module.parse_error is not None
    assert "D.ok" in [f.qualname for f in result.module.functions]


def test_strip_comments_and_markers_units():
    text = "// @GetMapping(\"/no\")\n/* @GetMapping(\"/no\") */\n@RestController\nclass C {\n    @GetMapping(\"/yes\")\n    fun yes() = 1\n}\n"
    assert entry_marker_lines(strip_comments(text)) == [5]


def test_unavailable_kotlin_counts_files_and_notes(tmp_path, monkeypatch):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "A.kt").write_text("class A\n", encoding="utf-8")
    monkeypatch.setattr(kotlin, "available", lambda: False)
    analysis = run_analysis(tmp_path)
    assert analysis.summary.languages["kotlin"].files == 1
    assert analysis.entry_points == []
    assert "1 kotlin file(s) counted but not parsed" in analysis.scan.notes[0]
    assert any("[analyze]" in note for note in analysis.scan.notes)


def test_kotlin_shop_flows():                                       # mirrors tests/test_analysis_java.py:293-311
    from legacy2mcp.analysis.pipeline import run_analysis

    analysis = run_analysis(Path(__file__).parent / "fixtures" / "analyze" / "kotlin_shop")
    assert "spring" in analysis.summary.frameworks and "kotlin" in analysis.summary.languages
    assert analysis.graph.stats["internal_calls"] > 0
    flows = {f.entry_name: f for f in analysis.flows}
    assert {name: f.risk for name, f in flows.items()} == {
        "GET /api/orders": "read_only", "POST /api/orders": "low_risk_write",
        "POST /api/orders/{id}/pay": "high_risk", "DELETE /api/orders/{id}": "high_risk",
        "PUT /api/orders/{id}": "low_risk_write", "job purgeUnpaid": "low_risk_write", "job audit": "low_risk_write"}
    assert any("PaymentService.charge" in step.function for step in flows["POST /api/orders/{id}/pay"].steps)
    assert all(r.where for r in flows["POST /api/orders/{id}/pay"].reasons)   # every reason points at a file:line
    assert all(m.parse_error is None for m in analysis.modules)
    assert analysis.summary.risk == {"read_only": 1, "low_risk_write": 4, "high_risk": 2}


KTOR_SHOP = Path(__file__).parent / "fixtures" / "analyze" / "ktor_shop"
_KTSHOP_ROUTING = "src/main/kotlin/com/shop/routing/Routing.kt"
_KTSHOP_ORDER_SERVICE = "src/main/kotlin/com/shop/service/OrderService.kt"
_KTSHOP_PAYMENT_SERVICE = "src/main/kotlin/com/shop/service/PaymentService.kt"
_KTSHOP_NAMES = ('GET /<LEGACY_ORDERS>', 'GET /admin/users', 'GET /health', 'GET /orders', 'POST /orders', 'DELETE /orders/{id}', 'PUT /orders/{id}', 'POST /orders/{id}/pay', 'GET /ping', 'QUERY /search', 'ANY /status/{code}')


def test_ktor_shop_fixture_parses_clean_and_is_tagged():
    # Every .kt/.kts file of the fixture is a module with no diagnostic, and the project is tagged `ktor`.
    analysis = run_analysis(KTOR_SHOP)
    assert analysis.project == "ktor_shop"
    assert [m.path for m in analysis.modules] == [
        "build.gradle.kts",
        "settings.gradle.kts",
        "src/main/kotlin/com/shop/Application.kt",
        "src/main/kotlin/com/shop/model/Order.kt",
        _KTSHOP_ROUTING,
        _KTSHOP_ORDER_SERVICE,
        _KTSHOP_PAYMENT_SERVICE,
        "src/main/kotlin/com/shop/table/OrderTable.kt",
    ]
    assert all(m.parse_error is None for m in analysis.modules)
    assert analysis.scan.notes == [] and analysis.scan.excluded == {}
    assert analysis.summary.languages["kotlin"].files == 8
    assert analysis.summary.languages["kotlin"].lines == 252
    assert analysis.summary.frameworks == ["ktor"]
    assert analysis.summary.entry_points == 11
    assert analysis.summary.functions == 21
    assert analysis.summary.side_effects == {'db': 6, 'http_out': 1}
    assert analysis.summary.flows == 11
    assert analysis.summary.risk == {'read_only': 7, 'low_risk_write': 2, 'high_risk': 2}


def test_ktor_shop_entry_inventory_and_inputs():
    # The plan's Task 9 table, in the pipeline's public order (sorted by path, then method):
    #   GET /<LEGACY_ORDERS>      a path read from a constant: a dynamic path, report-only
    #   GET /admin/users          route("/admin") { adminRoutes() } expands the same-file fun Route.adminRoutes();
    #                            line 108 is the verb's own line, not the call site (line 75)
    #   GET /health               a path-less verb under a prefix
    #   GET /orders               ends with .describe { parameters { query("q") { … } } }: that lambda is not
    #                            walked, so there are still eleven entries and GET /orders keeps only its own input
    #   GET /ping                 route("/ping", HttpMethod.Get) { handle { … } }
    #   ANY /status/{code}       method(method) with a loop variable [D Q7]
    #   QUERY /search             [D Q5]
    analysis = run_analysis(KTOR_SHOP)
    assert [
        (e.name, e.file, e.line, e.method, e.path, e.middleware) for e in analysis.entry_points
    ] == [
    ('GET /<LEGACY_ORDERS>', _KTSHOP_ROUTING, 87, 'GET', '/<LEGACY_ORDERS>', []),
    ('GET /admin/users', _KTSHOP_ROUTING, 108, 'GET', '/admin/users', []),
    ('GET /health', _KTSHOP_ROUTING, 78, 'GET', '/health', []),
    ('GET /orders', _KTSHOP_ROUTING, 33, 'GET', '/orders', []),
    ('POST /orders', _KTSHOP_ROUTING, 49, 'POST', '/orders', ['ktor.authenticate']),
    ('DELETE /orders/{id}', _KTSHOP_ROUTING, 63, 'DELETE', '/orders/{id}', []),
    ('PUT /orders/{id}', _KTSHOP_ROUTING, 68, 'PUT', '/orders/{id}', []),
    ('POST /orders/{id}/pay', _KTSHOP_ROUTING, 56, 'POST', '/orders/{id}/pay', ['ktor.authenticate']),
    ('GET /ping', _KTSHOP_ROUTING, 83, 'GET', '/ping', []),
    ('QUERY /search', _KTSHOP_ROUTING, 100, 'QUERY', '/search', []),
    ('ANY /status/{code}', _KTSHOP_ROUTING, 93, 'ANY', '/status/{code}', []),
    ]
    assert all(e.kind == "http_route" and e.framework == "ktor" for e in analysis.entry_points)
    assert _params(analysis, 'GET /<LEGACY_ORDERS>') == []
    assert _params(analysis, 'GET /admin/users') == []
    assert _params(analysis, 'GET /health') == []
    assert _params(analysis, 'GET /orders') == [('status', 'query', False, 'String?')]
    assert _params(analysis, 'POST /orders') == [('body', 'body', True, 'CreateOrderRequest'), ('X-Idempotency-Key', 'header', False, 'String?'), ('session', 'cookie', False, 'String?')]
    assert _params(analysis, 'DELETE /orders/{id}') == [('id', 'path', True, 'String')]
    assert _params(analysis, 'PUT /orders/{id}') == [('id', 'path', True, 'String'), ('form', 'form', True, 'Parameters')]
    assert _params(analysis, 'POST /orders/{id}/pay') == [('id', 'path', True, 'String'), ('body', 'body', True, 'PaymentRequest')]
    assert _params(analysis, 'GET /ping') == []
    assert _params(analysis, 'QUERY /search') == [('q', 'query', False, 'String?')]
    assert _params(analysis, 'ANY /status/{code}') == [('code', 'path', True, 'String')]


def test_ktor_shop_handlers_and_effects():
    # Every entry resolves to its own route-bound synthetic handler; the services carry the effects at real lines.
    analysis = run_analysis(KTOR_SHOP)

    def effects(key):
        path, _, qualname = key.partition("::")
        fn = next(f for f in _mod(analysis, path).functions if f.qualname == qualname)
        return [(e.kind, e.op, e.detail, e.line) for e in fn.side_effects]

    routing = _mod(analysis, _KTSHOP_ROUTING)
    spans = {f.qualname: (f.line, f.end_line, f.is_async, f.docstring) for f in routing.functions}
    for e in analysis.entry_points:
        assert e.handler == f"{_KTSHOP_ROUTING}::<{e.name}>"
    assert [spans[f"<{name}>"] for name in _KTSHOP_NAMES] == [
        (87, 89, True, ''),
        (108, 111, True, ''),
        (78, 80, True, ''),
        (33, 41, True, ''),
        (49, 55, True, ''),
        (63, 67, True, ''),
        (68, 73, True, ''),
        (56, 61, True, ''),
        (83, 85, True, ''),
        (100, 103, True, ''),
        (93, 96, True, ''),
    ]
    # The pay handler delegates to OrderService.pay at its call site; the service chain is internal.
    pay_handler = next(f for f in routing.functions if f.qualname == "<POST /orders/{id}/pay>")
    assert pay_handler.call_sites["com.shop.service.OrderService.OrderService.pay"] == 59
    assert analysis.graph.stats["internal_calls"] == 8
    expected = {
        _KTSHOP_ROUTING + '::<GET /admin/users>': [('db', 'read', 'UserTable', 109)],
        _KTSHOP_ORDER_SERVICE + '::OrderService.list': [('db', 'read', 'OrderTable', 18)],
        _KTSHOP_ORDER_SERVICE + '::OrderService.create': [('db', 'write', 'OrderTable', 22)],
        _KTSHOP_ORDER_SERVICE + '::OrderService.pay': [('db', 'write', 'OrderTable', 32)],
        _KTSHOP_ORDER_SERVICE + '::OrderService.update': [('db', 'write', 'OrderTable', 40)],
        _KTSHOP_ORDER_SERVICE + '::OrderService.cancel': [('db', 'write', 'OrderTable', 46)],
        _KTSHOP_PAYMENT_SERVICE + '::PaymentService.charge': [('http_out', 'write', 'https://payments.example.com/charge', 16)],
    }
    assert {key: effects(key) for key in expected} == expected


def test_ktor_shop_flows_risk_auth_and_reasons():
    analysis = run_analysis(KTOR_SHOP)
    flows = {f.name: f for f in analysis.flows}

    def reasons(name):
        return [(r.where, r.level, r.text) for r in flows[name].reasons]

    assert {name: (f.risk, f.authenticated) for name, f in flows.items()} == {
    'GET /<LEGACY_ORDERS>': ('read_only', False),
    'GET /admin/users': ('read_only', False),
    'GET /health': ('read_only', False),
    'GET /orders': ('read_only', False),
    'POST /orders': ('low_risk_write', True),
    'DELETE /orders/{id}': ('high_risk', False),
    'PUT /orders/{id}': ('low_risk_write', False),
    'POST /orders/{id}/pay': ('high_risk', True),
    'GET /ping': ('read_only', False),
    'QUERY /search': ('read_only', False),
    'ANY /status/{code}': ('read_only', False),
    }
    # Read-only flows carry no reason at all.
    assert all(reasons(name) == [] for name in ['GET /<LEGACY_ORDERS>', 'GET /admin/users', 'GET /health', 'GET /orders', 'GET /ping', 'QUERY /search', 'ANY /status/{code}'])
    # POST /orders: inside authenticate { }; an Exposed write is a low-risk write.
    assert reasons("POST /orders") == [
        (_KTSHOP_ORDER_SERVICE + ':22', 'low_risk_write', 'writes OrderTable'),
    ]
    # DELETE is high-risk through the HTTP-method rule alone: its own effect is a low-risk write.
    assert reasons("DELETE /orders/{id}") == [
        (_KTSHOP_ORDER_SERVICE + ':46', 'low_risk_write', 'writes OrderTable'),
        (_KTSHOP_ROUTING + ':63', 'high_risk', 'HTTP DELETE endpoint'),
        (_KTSHOP_ROUTING + ':63', 'info', 'writes data but no authentication middleware or check was detected -- verify access control'),
    ]
    # PUT /orders/{id}: an unauthenticated write (info reason).
    assert reasons("PUT /orders/{id}") == [
        (_KTSHOP_ORDER_SERVICE + ':40', 'low_risk_write', 'writes OrderTable'),
        (_KTSHOP_ROUTING + ':68', 'info', 'writes data but no authentication middleware or check was detected -- verify access control'),
    ]
    # POST /orders/{id}/pay: the external call is high-risk, at the client call's own file:line.
    assert reasons("POST /orders/{id}/pay") == [
        (_KTSHOP_PAYMENT_SERVICE + ':16', 'high_risk', 'sends data to an external service (payments.example.com)'),
        (_KTSHOP_ORDER_SERVICE + ':32', 'low_risk_write', 'writes OrderTable'),
    ]
    assert all(r.where for f in analysis.flows for r in f.reasons)
    assert not any(f.truncated for f in analysis.flows)


def test_ktor_shop_pay_flow_reaches_the_payment_client():
    # handler -> OrderService.pay -> PaymentService.charge -> client.post("https://payments.example.com/charge")
    analysis = run_analysis(KTOR_SHOP)
    pay = next(f for f in analysis.flows if f.name == "POST /orders/{id}/pay")
    assert [
        (s.order, s.depth, s.kind, s.function, s.line, s.effect_kind, s.op, s.resource, s.risk)
        for s in pay.steps
    ] == [
        (1, 0, 'enter', _KTSHOP_ROUTING + '::<POST /orders/{id}/pay>', 56, None, None, None, 'read_only'),
        (2, 1, 'call', _KTSHOP_ORDER_SERVICE + '::OrderService.pay', 59, None, None, None, 'read_only'),
        (3, 2, 'call', _KTSHOP_PAYMENT_SERVICE + '::PaymentService.charge', 30, None, None, None, 'read_only'),
        (4, 2, 'effect', _KTSHOP_PAYMENT_SERVICE + '::PaymentService.charge', 16, 'http_out', 'write', 'http:payments.example.com', 'high_risk'),
        (5, 1, 'effect', _KTSHOP_ORDER_SERVICE + '::OrderService.pay', 32, 'db', 'write', 'db:OrderTable', 'low_risk_write'),
    ]
    assert pay.functions == [
    _KTSHOP_ROUTING + '::<POST /orders/{id}/pay>',
    _KTSHOP_ORDER_SERVICE + '::OrderService.pay',
    _KTSHOP_PAYMENT_SERVICE + '::PaymentService.charge',
    ]
    assert [(r.resource, r.op) for r in pay.resources] == [('db:OrderTable', 'write'), ('http:payments.example.com', 'write')]


def test_ktor_shop_exposure_flags_and_notes():
    # include = read-only AND exposable; writes are exposable but not included; report-only rows are neither.
    analysis = run_analysis(KTOR_SHOP)
    assert {(t.method, t.path): (t.include, t.exposable, t.notes) for t in analysis.tools} == {
    ('GET', '/<LEGACY_ORDERS>'): (False, False, ['route path could not be resolved; set the real path before exposing']),
    ('GET', '/admin/users'): (True, True, []),
    ('GET', '/health'): (True, True, []),
    ('GET', '/orders'): (True, True, []),
    ('POST', '/orders'): (False, True, []),
    ('DELETE', '/orders/{id}'): (False, True, ['no authentication detected on this write']),
    ('PUT', '/orders/{id}'): (False, True, ['no authentication detected on this write']),
    ('POST', '/orders/{id}/pay'): (False, True, []),
    ('GET', '/ping'): (True, True, []),
    ('QUERY', '/search'): (False, False, ["method QUERY isn't concrete; `generate` can't wire it without review"]),
    ('ANY', '/status/{code}'): (False, False, ["method ANY isn't concrete; `generate` can't wire it without review"]),
    }


def test_handler_function_params_match_entry_params():
    result = _analyze("OrderController.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class OrderController {
            @GetMapping
            fun list(@RequestParam(name = "status", required = false) status: String?) = 1
            fun helper(x: Int) = x
        }
    ''')
    [ep] = result.entry_points
    fn = _func(result, "OrderController.list")
    assert [(p.name, p.location, p.required) for p in fn.params] == [("status", "query", False)]
    assert [(p.name, p.location, p.required) for p in ep.params] == [("status", "query", False)]
    assert [(p.name, p.location, p.required) for p in _func(result, "OrderController.helper").params] == [("x", None, True)]


def test_bases_include_constructor_invocation_supertypes():
    result = _analyze("Tables.kt", '''
        package com.shop.table
        object OrderTable : IntIdTable("orders") {
            val status = varchar("status", 32)
        }
        interface OrderRepository : JpaRepository<Order, Long> {
            fun findAllByStatus(status: String): List<Order>
        }
    ''')
    bases = {c.name: c.bases for c in result.module.classes}
    assert bases["OrderTable"] == ["IntIdTable"] and bases["OrderRepository"] == ["JpaRepository"]


def test_exposed_evidence_from_declared_table_base():
    result = _analyze("T.kt", '''
        package com.shop
        object T : Table("t") {
            val x = varchar("x", 8)
        }
        class Repo {
            fun add() = T.insert { it[x] = "v" }
        }
    ''')
    assert _effects(result, "Repo.add") == [("db", "write", "T")]


def test_imported_function_call_is_recorded_with_its_import_path():
    result = _analyze("App.kt", '''
        package com.shop
        import org.springframework.boot.runApplication
        class ShopApplication
        fun main(args: Array<String>) {
            runApplication<ShopApplication>(*args)
        }
    ''')
    assert _func(result, "main").calls == ["org.springframework.boot.runApplication"]


def test_constructor_skip_requires_pascal_case_known_type():
    result = _analyze("Holder.kt", '''
        package com.shop
        import com.shop.other.Thing
        class Holder {
            fun a() {
                Thing()
                thing()
                make()
            }
        }
    ''')
    assert _func(result, "Holder.a").calls == ["make", "thing"]


def test_deeply_nested_tree_does_not_raise():
    code = "package com.shop\nclass Deep {\n    fun chain() {\n        val x = a" + ".b()" * 600 + "\n    }\n    fun after() = 1\n}\n"
    result = _analyze("Deep.kt", code)          # must not raise RecursionError
    names = [f.qualname for f in result.module.functions]
    assert "Deep.after" in names
    result2 = _analyze("Lambdas.kt", "package com.shop\nfun f() {\n" + "    run {\n" * 300 + "    }()\n" * 300 + "}\n")
    assert result2.module is not None


def test_deeply_nested_companion_objects_do_not_raise():
    depth = 2_000
    code = (
        "package com.shop\nclass Deep {\n"
        + "    companion object {\n" * depth
        + "    val deep = 1\n"
        + "    }\n" * depth
        + "    fun after() = 1\n}\n"
    )
    result = _analyze("Deep.kt", code)          # must not raise RecursionError
    assert "Deep.after" in [f.qualname for f in result.module.functions]
    assert "Deep" in [c.name for c in result.module.classes]
    # Declarations below the nesting cap are not read, and the file says so.
    assert "declarations nested deeper than 64 levels were not read" in (result.module.parse_error or "")
    assert "(line " in (result.module.parse_error or "")


def test_companions_within_the_cap_are_fully_read():
    depth = 60
    code = (
        "class Deep {\n"
        + "    companion object {\n" * depth
        + "    fun inner() = 1\n"
        + "    }\n" * depth
        + "}\n"
    )
    result = _analyze("Deep.kt", code)
    assert result.module.parse_error is None
    inner = next(f for f in result.module.functions if f.qualname.endswith(".inner"))
    # The innermost function is recorded under its complete qualname, at its
    # own line (line 62: class line + 60 companion lines + 1).
    assert inner.qualname == "Deep." + "Companion." * depth + "inner"
    assert inner.line == depth + 2


def test_deep_nesting_stays_linear():
    # A file of 8,000 nested classes must not cost quadratic time or memory
    # in the qualified names (item 15): the analyzer caps nesting at 64
    # levels, so the bounds hold for any N of this shape.
    import time
    import tracemalloc

    n = 8_000
    code = "package p\n" + "class C {\n" * n + "fun f() {}\n" + "}\n" * n
    tracemalloc.start()
    start = time.monotonic()
    result = _analyze("Deep.kt", code)
    elapsed = time.monotonic() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 1.0, f"nested declarations too slow: {elapsed:.2f}s"
    assert peak < 50 * 1000 * 1000, f"nested declarations peak {peak / 1e6:.0f}MB"
    assert "declarations nested deeper than 64 levels were not read" in (result.module.parse_error or "")


def test_nesting_cap_boundary_is_pinned():
    # 63 enclosing classes: the innermost function sits exactly at the cap
    # and is recorded; 64: it sits one below and is not, with the cap note.
    # No behavior change -- the exact boundary is pinned (item 45).
    for depth, recorded in ((63, True), (64, False)):
        code = "package p\n" + "class C {\n" * depth + "fun f() {}\n" + "}\n" * depth
        result = _analyze("Deep.kt", code)
        inner = [f for f in result.module.functions if f.qualname.endswith(".f")]
        if recorded:
            assert len(inner) == 1
            assert result.module.parse_error is None
        else:
            assert inner == []
            assert "declarations nested deeper than 64 levels were not read" in (
                result.module.parse_error or ""
            )


def test_guard_handles_adversarial_files_quickly():
    import time
    bad_ws = "class A {\n    fun ok() = 1\n}\n" + "fun" + " " * 200_000 + "x\n)"
    bad_markers = "class A {\n    fun ok() = 1\n}\n" + "@GetMapping\n" * 60_000 + ")\n"
    bad_generic = "fun <" * 50_000 + "\n)"
    prefix = "class A {\n    fun ok() = 1\n}\n" + "@GetMapping\n" * 60_000
    # Exactly MAX_FILE_BYTES bytes: the walker still analyzes a file of this
    # size (it only skips files larger than the limit), so the bound must hold
    # for a malformed file at the limit, not only for the smaller cases.
    bad_1mb = prefix + " " * (MAX_FILE_BYTES - len(prefix) - 2) + ")\n"
    assert len(bad_1mb) == MAX_FILE_BYTES
    for i, code in enumerate((bad_ws, bad_markers, bad_generic, bad_1mb)):
        start = time.monotonic()
        result = _analyze(f"Evil{i}.kt", code)
        assert time.monotonic() - start < 10, f"case {i} too slow"
        assert result.module.parse_error is not None


def test_fun_declaration_regex_matches_the_planned_shapes():
    text = "fun name(a: Int) {\n}\nfun <T> generic(x: T) {\n}\nval f = fun(\n}\n"
    assert [m.group(0) for m in _FUN_DECL_RE.finditer(text)] == ["fun name(", "fun <T> generic(", "fun("]


def test_available_survives_a_broken_native_wheel(monkeypatch):
    import tree_sitter_kotlin

    from legacy2mcp.analysis.analyzers import default_analyzers

    def broken() -> Any:
        raise OSError("bad wheel")

    monkeypatch.setattr(tree_sitter_kotlin, "language", broken)
    monkeypatch.setattr(kotlin, "_AVAILABLE", None)
    monkeypatch.setattr(kotlin, "_PARSER", None)
    assert kotlin.available() is False
    assert not any(isinstance(a, kotlin.KotlinAnalyzer) for a in default_analyzers())


def test_generic_receiver_types_are_classified():
    result = _analyze("Gen.kt", '''
        package com.shop
        import org.springframework.data.repository.CrudRepository
        import org.springframework.kafka.core.KafkaTemplate
        class Svc(private val kafka: KafkaTemplate<String, Order>, private val repo: CrudRepository<Order, Long>) {
            fun send(x: Order) = kafka.send("orders", x)
            fun all() = repo.findAll()
            fun put(o: Order) = repo.save(o)
        }
    ''')
    assert _effects(result, "Svc.send") == [("queue", "write", "orders")]
    assert _effects(result, "Svc.all") == [("db", "read", "CrudRepository")]
    assert _effects(result, "Svc.put") == [("db", "write", "CrudRepository")]


def test_extension_receiver_is_in_scope():
    result = _analyze("Ext.kt", '''
        package com.shop
        fun OrderRepository.purge() = deleteAll()
    ''')
    assert _func(result, "purge").calls == ["com.shop.OrderRepository.OrderRepository.deleteAll"]
    assert _effects(result, "purge") == [("db", "write", "OrderRepository")]


def test_this_call_in_extension_function():
    result = _analyze("Retry.kt", '''
        package com.shop
        fun OrderService.retry() {
            charge()
        }
    ''')
    assert _func(result, "retry").calls == ["com.shop.OrderService.OrderService.charge"]


def test_companion_property_declared_after_use():
    result = _analyze("Svc.kt", '''
        package com.shop
        class Svc {
            fun run() = reg.reset()
            companion object {
                val reg = Registry()
            }
        }
    ''')
    assert _func(result, "Svc.run").calls == ["com.shop.Registry.Registry.reset"]


def test_part_header_cookie_param_locations():
    result = _analyze("Up.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class Up {
            @PostMapping("/up")
            fun up(
                @RequestPart("file") f: MultipartFile,
                @RequestHeader("X-Id") h: String,
                @CookieValue("sid") c: String,
            ) = 1
        }
    ''')
    [ep] = result.entry_points
    assert [(p.name, p.location) for p in ep.params] == [
        ("file", "form"), ("X-Id", "header"), ("sid", "cookie"),
    ]


def test_guard_class_level_detection_handles_modifiers_and_multiline_annotations():
    code = (
        "package p\n"
        '@RequestMapping("/api")\n'
        "internal data class Foo {\n"
        '    @GetMapping("/ok")\n'
        "    fun ok() = 1\n"
        "}\n"
    )
    assert entry_marker_lines(code) == [4]
    code2 = (
        '@RequestMapping(\n'
        '    "/api"\n'
        ")\n"
        "class Bar {\n"
        '    @GetMapping("/ok")\n'
        "    fun ok() = 1\n"
        "}\n"
    )
    assert entry_marker_lines(code2) == [5]


def test_entry_marker_lines_modifier_run_stays_linear():
    # The class-modifier lookahead in `entry_marker_lines` walks words by
    # index -- slicing once per modifier word is quadratic (measured 2.1 s at
    # 40,000 words through the parse-error guard, 25.8 s at the 1 MB file
    # cap). The ceiling is 10x the local time -- CI runs slower.
    import time

    text = '@GetMapping("/x")\n' + "public " * 100_000 + "fun f() {}"
    start = time.monotonic()
    markers = entry_marker_lines(strip_comments(text))
    elapsed = time.monotonic() - start
    assert elapsed < 1.5, f"modifier run too slow: {elapsed:.2f}s"
    assert markers == [1]
    # `class_level` is pinned: a mapping directly above a class declaration
    # is excluded, one above a function is counted.
    assert entry_marker_lines(strip_comments('@GetMapping("/x")\ninternal class C {\n}\n')) == []
    assert entry_marker_lines(strip_comments('@GetMapping("/x")\nfun f() {\n}\n')) == [1]
    # A line of nothing but modifiers is not a declaration: counted, no error.
    assert entry_marker_lines(strip_comments('@GetMapping("/x")\npublic\n')) == [1]


def test_companion_short_form_call():
    result = _analyze("Outer.kt", '''
        package com.shop
        object Outer {
            fun declared() {}
            companion object {
                fun m() {}
            }
        }
        class Caller {
            fun go() {
                Outer.m()
                Outer.declared()
            }
        }
    ''')
    assert _func(result, "Caller.go").calls == [
        "com.shop.Outer.Outer.Companion.m",
        "com.shop.Outer.Outer.declared",
    ]


def test_function_and_entry_lines_agree():
    result = _analyze("Lines.kt", '''
        package com.shop
        class C {
            @GetMapping("/x")
            // a stray comment
            fun x() = 1
        }
    ''')
    fn = _func(result, "C.x")
    [ep] = result.entry_points
    assert fn.line == ep.line == 5


def test_guard_other_count_excludes_lost_entries():
    result = _analyze("A.kt", '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
class A {
    @GetMapping("/ok")
    fun ok() = 1
    context(_: KaSession)
    @PostMapping("/lost")
    fun lost() = 2
    fun gone() = 3
}
''')
    assert "1 entry point not parsed (line 8)" in result.module.parse_error
    assert "; about 1 other declaration not parsed" in result.module.parse_error


def test_kdoc_becomes_docstring():
    result = _analyze("Doc.kt", '''
        package com.shop
        /**
         * Lists orders.
         */
        class C {
            /**
             * Finds orders.
             */
            fun find() = 1
        }
    ''')
    assert _func(result, "C.find").docstring == "Finds orders."
    assert result.module.classes[0].docstring == "Lists orders."


def test_overload_merge_unions_calls_effects_and_call_sites():
    result = _analyze("Svc.kt", '''
        package com.shop
        class Svc(private val repo: OrderRepository) {
            fun save(x: Int): Int = repo.save(x)
            fun save(x: Int, y: Int): Int = repo.saveAll(listOf(x, y))
        }
    ''')
    f = _func(result, "Svc.save")
    assert set(["com.shop.OrderRepository.OrderRepository.save", "com.shop.OrderRepository.OrderRepository.saveAll"]) <= set(f.calls)
    assert [(e.kind, e.op, e.detail) for e in f.side_effects] == [
        ("db", "write", "OrderRepository"),
        ("db", "write", "OrderRepository"),
    ]
    assert f.call_sites.get("com.shop.OrderRepository.OrderRepository.save") == 3
    assert f.call_sites.get("com.shop.OrderRepository.OrderRepository.saveAll") == 4


def test_required_triggers_isolated():
    result = _analyze("Req.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @GetMapping("/a")
            fun a(@RequestParam(required = false) a: String) = 1
            @GetMapping("/b")
            fun b(@RequestParam b: String?) = 2
            @GetMapping("/c")
            fun c(@RequestParam c: String) = 3
        }
    ''')
    eps = {e.name: e for e in result.entry_points}
    assert [(p.name, p.required) for p in eps["GET /a"].params] == [("a", False)]
    assert [(p.name, p.required) for p in eps["GET /b"].params] == [("b", False)]
    assert [(p.name, p.required) for p in eps["GET /c"].params] == [("c", True)]


def test_scope_precedence_innermost_wins():
    result = _analyze("Scope.kt", '''
        package com.shop
        class Consumer(private val repo: A) {
            fun run(repo: B) = repo.fetch()
        }
    ''')
    assert _func(result, "Consumer.run").calls == ["com.shop.B.B.fetch"]


def test_locals_with_declared_and_inferred_types():
    result = _analyze("Locals.kt", '''
        package com.shop
        class B {
            fun go() {}
        }
        class C {
            fun run(a: A) {
                val r = B()
                val s: A = a
                r.go()
                s.jump()
            }
        }
    ''')
    assert _func(result, "C.run").calls == ["com.shop.A.A.jump", "com.shop.B.B.go"]


def test_guard_reports_other_declarations_and_truncates_lines():
    result = _analyze("Many.kt", '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
class A {
    @GetMapping("/ok")
    fun ok() = 1
    context(_: KaSession)
    @PostMapping("/l1")
    fun l1() = 2
    @PostMapping("/l2")
    fun l2() = 3
    @PostMapping("/l3")
    fun l3() = 4
    @PostMapping("/l4")
    fun l4() = 5
    @PostMapping("/l5")
    fun l5() = 6
    @PostMapping("/l6")
    fun l6() = 7
    @PostMapping("/l7")
    fun l7() = 8
    fun gone() = 9
}
''')
    assert "7 entry points not parsed (lines 8, 10, 12, 14, 16, …)" in result.module.parse_error
    assert "; about 1 other declaration not parsed" in result.module.parse_error


def test_guard_reports_lost_scheduled():
    result = _analyze("Job.kt", '''package com.shop
import org.springframework.scheduling.annotation.Scheduled
@Component
class Job {
    @Scheduled(cron = "0 0 * * * *")
    fun alive() = 1
    context(_: KaSession)
    @Scheduled(cron = "0 0 1 * * *")
    fun gone() = 2
}
''')
    assert "1 entry point not parsed (line 8)" in result.module.parse_error
    assert [e.name for e in result.entry_points] == ["job alive"]


def test_marker_lost_while_function_survives():
    assert lost_entry_lines([7], {8}) == [7]


def test_call_on_call_result_recorded_as_written():
    result = _analyze("Chain.kt", '''
        package com.shop
        class C {
            fun go() = build().save()
        }
    ''')
    calls = _func(result, "C.go").calls
    assert "build().save" in calls and any("()" in c for c in calls)


def test_request_mapping_scalar_and_multiple_methods():
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping("/one", method = RequestMethod.POST)
            fun one() = 1
            @RequestMapping("/two", method = [RequestMethod.GET, RequestMethod.POST])
            fun two() = 2
        }
    ''')
    assert [e.name for e in result.entry_points] == ["POST /one", "GET /two", "POST /two"]


def test_request_mapping_repeated_and_unknown_methods():
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping("/dup", method = [RequestMethod.GET, RequestMethod.GET])
            fun dup() = 1
            @RequestMapping("/unk", method = [RequestMethod.FOO])
            fun unk() = 2
            @RequestMapping("/mix", method = [RequestMethod.POST, RequestMethod.FOO, RequestMethod.GET, RequestMethod.POST])
            fun mix() = 3
        }
    ''')
    assert [e.name for e in result.entry_points] == [
        "GET /dup", "ANY /unk", "POST /mix", "GET /mix",
    ]


def test_unknown_method_enum_token_is_not_a_verb():
    # Whole-token match: `GET2` must not yield `GET` (item 20); a list with no
    # known value falls back to ANY.
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping(path = ["/y"], method = [RequestMethod.GET2])
            fun y(): String = "y"
        }
    ''')
    [ep] = result.entry_points
    assert (ep.method, ep.path) == ("ANY", "/y")


def test_comment_inside_method_list_contributes_nothing():
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping(path = ["/y"], method = [RequestMethod.GET /* POST */])
            fun y(): String = "y"
        }
    ''')
    assert [e.method for e in result.entry_points] == ["GET"]


def test_string_literal_in_method_list_is_not_an_enum_reference():
    # `method = ["RequestMethod.GET"]` is a string, not an enum reference
    # (item 42): the verb scan sees code tokens only, so no GET is invented
    # and a list holding none falls back to ANY.
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping(path = ["/y"], method = ["RequestMethod.GET"])
            fun y(): String = "y"
        }
    ''')
    assert [(e.method, e.path) for e in result.entry_points] == [("ANY", "/y")]


def test_whitespace_around_dot_in_method_list_still_matches():
    # A comment between `RequestMethod` and `GET` leaves whitespace behind
    # (item 42): the verb scan allows whitespace around the `.` so the real
    # enum reference is not lost.
    result = _analyze("M.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @RequestMapping(path = ["/y"], method = [RequestMethod /* note */ . GET])
            fun y(): String = "y"
        }
    ''')
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/y")]


def test_path_precedence_over_value():
    result = _analyze("P.kt", '''
        package com.shop
        import org.springframework.web.bind.annotation.*
        @RestController
        class C {
            @GetMapping(path = "/p", value = "/v")
            fun p() = 1
        }
    ''')
    assert [e.name for e in result.entry_points] == ["GET /p"]


def test_webclient_rabbittemplate_and_stripe_wildcard():
    result = _analyze("Out.kt", '''
        package com.shop
        import com.stripe.model.*
        import org.springframework.amqp.rabbit.core.RabbitTemplate
        import org.springframework.web.client.WebClient
        class Out(private val web: WebClient, private val rabbit: RabbitTemplate) {
            fun post(x: String) = web.post().body(x)
            fun queue(x: String) = rabbit.send("q", x)
            fun pay() = Charge.create(mapOf())
        }
    ''')
    assert _effects(result, "Out.post") == [("http_out", "write", "")]
    assert _effects(result, "Out.queue") == [("queue", "write", "q")]
    assert _effects(result, "Out.pay") == [("payment", "write", "Charge")]


def test_exposed_evidence_does_not_apply_to_unknown_variables():
    result = _analyze("NoEv.kt", '''
        package com.shop
        import org.jetbrains.exposed.sql.update
        class C {
            fun f(x: Any) = x.update { }
        }
    ''')
    assert _effects(result, "C.f") == []


def test_receiver_qualified_generic_call_is_recorded_and_classified():
    # tree-sitter-kotlin 1.1.0 parses a generic call on a receiver
    # (`repo.saveAll<Order>(…)`) as a comparison; the analyzer recovers that
    # shape, so the call is recorded and the classifier sees it (db write).
    result = _analyze("Repo.kt", '''
        package com.shop
        class Svc(private val repo: OrderRepository) {
            fun go(x: Order) = repo.saveAll<Order>(listOf(x))
        }
    ''')
    calls = _func(result, "Svc.go").calls
    assert "com.shop.OrderRepository.OrderRepository.saveAll" in calls
    assert ("db", "write", "OrderRepository") in _effects(result, "Svc.go")


def test_bare_generic_call_without_import_is_recorded_as_written():
    result = _analyze("Persist.kt", '''
        package com.shop
        class Svc {
            fun go(x: Order) = persistAll<Order>(listOf(x))
        }
    ''')
    assert "persistAll" in _func(result, "Svc.go").calls


def test_generic_call_sql_argument_is_classified():
    # The recovered call reads its argument from the bare parenthesized
    # expression the mis-parse leaves behind, so a SQL-shaped string argument
    # yields the same effect as the plain call (item 32).
    result = _analyze("Sql.kt", '''
        package com.shop
        class Svc(private val sqlRunner: SqlRunner) {
            fun generic() { sqlRunner.query<Int>("DELETE FROM orders") }
            fun plain() { sqlRunner.query("DELETE FROM orders") }
        }
    ''')
    assert "com.shop.SqlRunner.SqlRunner.query" in _func(result, "Svc.generic").calls
    assert _effects(result, "Svc.generic") == [("db", "write", "orders")]
    assert _effects(result, "Svc.plain") == [("db", "write", "orders")]


def test_real_comparison_is_not_a_generic_call():
    # The right operand of `>` must be a parenthesized expression for the
    # comparison-shaped mis-parse to count as a generic call; `item.remove
    # < x > y` is a real comparison and records nothing (item 17).
    result = _analyze("Cmp.kt", '''
        package com.shop
        class C(private val item: Item) {
            fun f(x: Int, y: Int): Boolean {
                return item.remove < x > y
            }
        }
    ''')
    assert _func(result, "C.f").calls == []
    assert _effects(result, "C.f") == []


def test_generic_call_spread_over_lines_is_still_recovered():
    # Whitespace and newlines between the tokens do not matter: the mis-parse
    # shape (callee < Type > ( args )) is recovered across line breaks too.
    result = _analyze("Lines.kt", '''
        package com.shop
        class Svc(private val repo: OrderRepository) {
            fun go(x: Order) = repo.saveAll<Order>
                (listOf(x))
        }
    ''')
    assert "com.shop.OrderRepository.OrderRepository.saveAll" in _func(result, "Svc.go").calls
    assert ("db", "write", "OrderRepository") in _effects(result, "Svc.go")


def test_inferred_local_with_unknown_type_as_receiver():
    result = _analyze("S.kt", '''
        package com.shop
        class A {
            fun f() {
                val s = "hello"
                s.trim()
            }
        }
    ''')
    assert _func(result, "A.f").calls == ["s.trim"]
    assert _effects(result, "A.f") == []


def test_call_result_as_receiver_does_not_crash():
    result = _analyze("X.kt", '''
        package com.shop
        class A(private val repo: OrderRepository) {
            fun f() {
                val x = repo.find(1)
                x.touch()
            }
        }
    ''')
    assert "x.touch" in _func(result, "A.f").calls


def test_nested_block_comment_in_receiver_still_resolves():
    # Kotlin block comments nest: one left-to-right scan strips every
    # level, so the receiver keeps its identifier path and the effect
    # survives (item 19).
    result = _analyze("N.kt", '''
        package com.shop
        class C(private val orders: OrderRepository) {
            fun a(o: Order) {
                orders /* a /* b */ c */ .save(o)
            }
        }
    ''')
    assert "com.shop.OrderRepository.OrderRepository.save" in _func(result, "C.a").calls
    assert _effects(result, "C.a") == [("db", "write", "OrderRepository")]


def test_line_comment_rule_spares_strings_in_a_receiver():
    # `//` inside a string literal is not a comment (item 29): the receiver
    # keeps its URL and the call is recorded whole.
    result = _analyze("Cache.kt", '''
        package com.shop
        class C(private val cache: Cache) {
            fun f() {
                cache["https://api.example.com"].evict()
            }
        }
    ''')
    assert _func(result, "C.f").calls == ['cache["https://api.example.com"].evict']


def test_block_comment_inside_a_string_in_a_receiver_is_kept():
    # `/* … */` inside a string literal is literal text, like `//` (item 42):
    # the receiver keeps the string contents whole.
    result = _analyze("Cache.kt", '''
        package com.shop
        class C(private val cache: Cache) {
            fun f() {
                cache["/* keep */"].evict()
            }
        }
    ''')
    assert _func(result, "C.f").calls == ['cache["/* keep */"].evict']


def test_call_result_after_this_is_not_a_member_lookup():
    # A receiver containing `(` is a call result: recorded as written, with no
    # property lookup of `build()` on the class chain (item 19).
    result = _analyze("B.kt", '''
        package com.shop
        class C(private val build: OrderRepository, private val orders: OrderRepository) {
            fun b(o: Order) {
                this.build().save(o)
            }
        }
    ''')
    assert "this.build().save" in _func(result, "C.b").calls
    assert _effects(result, "C.b") == []


def test_lone_surrogate_does_not_crash():
    result = _analyze("S.kt", "fun a() = 1\n\ud800\nfun b() = 2\n")
    names = [f.qualname for f in result.module.functions]
    assert "a" in names and "b" in names
    assert result.module.parse_error is not None


def test_leading_bom_is_ignored():
    result = _analyze("Bom.kt", "\ufeffpackage com.shop\n\nclass B {\n    fun ok() = 1\n}\n")
    assert result.module.parse_error is None
    assert _func(result, "B.ok").line == 4


def test_long_call_chain_is_linear():
    import time

    code = "package com.shop\nclass Deep {\n    fun chain() {\n        val x = a" + ".b()" * 20_000 + "\n    }\n}\n"
    start = time.monotonic()
    result = _analyze("Deep.kt", code)
    assert time.monotonic() - start < 5, "long chain too slow"
    assert all(len(c) <= 120 for f in result.module.functions for c in f.calls)


def test_receiver_text_fast_path_skips_the_stripping_passes():
    # `_receiver_text` runs once per recorded call; the comment-stripping and
    # whitespace passes cost ~30x the rest on comment-free, single-line
    # receivers (item 35). Text with no `/` must not reach the stripper at
    # all -- counted, not timed (item 47) -- and text with `/` still uses it.
    calls = {"n": 0}
    original = kotlin._strip_comments_text

    def counting(text: str) -> str:
        calls["n"] += 1
        return original(text)

    kotlin._strip_comments_text = counting
    try:
        assert kotlin._receiver_text("orders.save(o)") == "orders.save(o)"
        assert kotlin._receiver_text("a.b.c.") == "a.b.c"
        raw = "a" + ".b" * 100  # no `/`, no whitespace
        for _ in range(1_000):
            kotlin._receiver_text(raw)
        assert calls["n"] == 0, "comment-free receiver reached the stripper"
        assert kotlin._receiver_text("orders /* c */ .save(o)") == "orders.save(o)"
        assert calls["n"] == 1, "receiver with a comment must use the stripper"
    finally:
        kotlin._strip_comments_text = original


def test_char_literal_quote_does_not_open_a_string_in_a_receiver():
    # A `'"'` char literal must not flip the string tracker (item 49): the
    # comment after it is still a comment and the receiver keeps its path.
    assert kotlin._receiver_text("q['\"'] /* c */ .f") == "q['\"'].f"


def test_overload_merging_is_linear():
    import time

    overloads = "".join(
        "    fun go(p%d: Int) {\n" % i + "".join("        g%d_%d()\n" % (i, j) for j in range(20)) + "    }\n"
        for i in range(2_000)
    )
    code = "package com.shop\nclass C {\n" + overloads + "}\n"
    start = time.monotonic()
    result = _analyze("Overloads.kt", code)
    assert time.monotonic() - start < 3, "overload merging too slow"
    assert len(_func(result, "C.go").calls) == 40_000


def test_long_import_alias_has_one_capped_detail():
    # An import alias to a long type name: the simple name is computed once
    # per import and shared, and every effect's detail is capped (item 16) --
    # the alias rows must cost like the spelled-out rows, not 10x more.
    name = "R" * 79_990 + "Repository"
    code = (
        "package p\n"
        f"import a.{name} as R\n"
        "class C(private val r: R) {\n"
        "    fun f() {\n"
        "        r.save(1); r.save(2); r.save(3)\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("C.kt", code)
    effects = _func(result, "C.f").side_effects
    assert len(effects) == 3
    assert all(len(e.detail) <= 120 and e.detail.endswith("…") for e in effects)
    assert len({e.detail for e in effects}) == 1
    # The call is capped the same way and recorded as written (never the
    # unresolvable module-qualified 80k string).
    assert _func(result, "C.f").calls == ["r.save"]


def test_long_class_name_has_one_capped_call_display():
    # A member extension in a class whose name is 20,000 characters: every
    # bare call used to rebuild `f"{enclosing}.{method}"` for its effect,
    # 800 x 20,010 chars (item 39). The display text is capped like
    # `detail`, and the long string is never built when it would be
    # truncated.
    name = "C" * 20_000
    code = (
        f"class {name} {{\n"
        "    fun OrderRepository.purge() {\n"
        "        " + "deleteAll(); " * 800 + "\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("C.kt", code)
    # Past `_QUALNAME_PREFIX_CAP` the member's qualname is bounded (item
    # 50): the prefix is cut to the cap with a `…` marker, the member name
    # kept as its own trailing segment.
    effects = _func(result, "C" * kotlin._QUALNAME_PREFIX_CAP + "….purge").side_effects
    assert len(effects) == 800
    assert all(len(e.call) <= 120 and e.call.endswith("…") for e in effects)
    # Nothing else changes: the classified effect is untouched.
    assert all(
        (e.kind, e.op, e.detail, e.verb) == ("db", "write", "OrderRepository", "deleteAll")
        for e in effects
    )


def test_display_call_truncation_keeps_part_of_the_method():
    # `_display_call`'s middle branch used to keep none of the method name
    # when the prefix filled the room (len(prefix) == 118 -> `prefix.…`):
    # the truncated form now always keeps at least one character of it
    # (item 55). A bare member call with a SQL-looking argument displays
    # through the enclosing class, so the shape is observable.
    name = "C" * 118
    code = (
        f"class {name} {{\n"
        "    fun execute(sql: String) = sql\n"
        "    fun f() {\n"
        "        execute(\"DELETE FROM orders\")\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("C.kt", code)
    effects = _func(result, f"{name}.f").side_effects
    assert len(effects) == 1
    assert effects[0].call == name[: kotlin._CALL_NAME_CAP - 3] + ".e…"
    assert len(effects[0].call) == kotlin._CALL_NAME_CAP


def test_long_type_reference_is_resolved_once_per_file():
    # `_type_module`/`_type_fqn` re-split the type text on every call: a
    # 200,000-character type with 2,000 calls took 3.4 s, and a 1 MB file of
    # this shape about three minutes (item 43). The derived classifier facts
    # are memoized per file keyed by the type text, and the declaration walks
    # do not descend into a type reference's identifier list.
    import time

    long_type = "a." * 99_998 + "Foo"
    code = (
        "class C(private val x: " + long_type + ") {\n"
        "    fun f() {\n"
        "        " + "x.save(1); " * 2_000 + "\n"
        "    }\n"
        "}\n"
    )
    # Deterministic pin: the 2,000-call file resolves the type text once,
    # not once per call (the pre-fix code called it 2,000+ times).
    counts = {"module": 0, "fqn": 0}
    original = (kotlin._type_module, kotlin._type_fqn)

    def count_module(*args, **kwargs):
        counts["module"] += 1
        return original[0](*args, **kwargs)

    def count_fqn(*args, **kwargs):
        counts["fqn"] += 1
        return original[1](*args, **kwargs)

    kotlin._type_module = count_module
    kotlin._type_fqn = count_fqn
    try:
        result = _analyze("C.kt", code)
    finally:
        kotlin._type_module, kotlin._type_fqn = original
    assert counts == {"module": 1, "fqn": 1}
    assert _func(result, "C.f").calls == ["x.save"]

    # Bound: with the memo, the whole 1 MB shape stays around its parse cost
    # (measured ~0.15 s / ~0.85 s here; the pre-fix pair measured 3.4 s and ~
    # three minutes at the 200k x 2,000 size alone). Ceilings are at least
    # 9x the local time -- CI runs slower (item 54) -- while the broken
    # implementations took minutes to hours, so the regressions stay pinned.
    for tlen, n, ceiling in ((200_000, 2_000, 1.0), (500_000, 45_000, 8.0)):
        code = (
            "class C(private val x: " + "a." * (tlen // 2 - 2) + "Foo) {\n"
            "    fun f() {\n"
            "        " + "x.save(1); " * n + "\n"
            "    }\n"
            "}\n"
        )
        start = time.monotonic()
        result = _analyze("C.kt", code)
        elapsed = time.monotonic() - start
        assert elapsed < ceiling, f"type {tlen} x {n} calls too slow: {elapsed:.2f}s"
        assert _func(result, "C.f").calls == ["x.save"]


def test_long_url_details_stay_whole_and_distinct():
    # Literal-derived details (a URL, a queue topic, a table name parsed out
    # of SQL) are resource labels: rules key on `detail.startswith("/")` and
    # the graph labels resources by `detail`, so two URLs sharing their first
    # 119 characters must stay two distinct, whole details (item 44). Only
    # type-name-derived details are capped.
    base = "https://api.example.com/v1/" + "a" * 100
    assert len(base) + 4 > 120  # the case only exists past the cap
    code = (
        "package com.shop\n"
        "import org.springframework.web.client.RestTemplate\n"
        "class C(private val rest: RestTemplate) {\n"
        "    fun f() {\n"
        f'        rest.getForObject("{base}/one", String::class.java)\n'
        f'        rest.getForObject("{base}/two", String::class.java)\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("C.kt", code)
    effects = _func(result, "C.f").side_effects
    assert [(e.kind, e.op) for e in effects] == [
        ("http_out", "read"),
        ("http_out", "read"),
    ]
    assert effects[0].detail == base + "/one"
    assert effects[1].detail == base + "/two"


def test_long_import_alias_peak_is_bounded():
    import time
    import tracemalloc

    name = "R" * 79_990 + "Repository"
    calls = "; ".join(f"r.save({i})" for i in range(800))
    code = (
        "package p\n"
        f"import a.{name} as R\n"
        "class C(private val r: R) {\n"
        f"    fun f() {{\n        {calls}\n    }}\n"
        "}\n"
    )
    tracemalloc.start()
    start = time.monotonic()
    result = _analyze("C.kt", code)
    elapsed = time.monotonic() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 5, f"long alias too slow: {elapsed:.2f}s"
    # Before the per-file simple-name cache and the detail cap, 800 effects
    # each retained their own 80k-char string (tens of MB); now they share
    # one capped one.
    assert peak < 10 * 1000 * 1000, f"long alias peak {peak / 1e6:.0f}MB"
    assert all(
        len(e.detail) <= 120 for f in result.module.functions for e in f.side_effects
    )


def test_long_class_qualname_peak_is_bounded():
    # A class whose name is 80,000 characters with 200 mapped members (item
    # 50): `qualname = prefix + name` copied the prefix into every member's
    # Function record and every entry point's handler built from it -- 34 MB
    # peak here. Past `_QUALNAME_PREFIX_CAP` the member qualname is bounded,
    # with the length check made before the string is built.
    import time
    import tracemalloc

    name = "C" * 80_000
    members = "".join(
        f'    @GetMapping("/x{i}")\n    fun f{i}() {{}}\n' for i in range(200)
    )
    code = f"class {name} {{\n{members}}}\n"
    tracemalloc.start()
    start = time.monotonic()
    result = _analyze("C.kt", code)
    elapsed = time.monotonic() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 8, f"long class too slow: {elapsed:.2f}s"
    assert peak < 10 * 1000 * 1000, f"long class peak {peak / 1e6:.0f}MB"
    # Members stay distinct through their own names, and no retained string
    # repeats the prefix: qualnames and handlers are bounded.
    qualnames = [f.qualname for f in result.module.functions]
    assert len(qualnames) == 200
    assert len(set(qualnames)) == 200
    assert qualnames[0] == "C" * kotlin._QUALNAME_PREFIX_CAP + "….f0"
    assert all(len(q) <= kotlin._QUALNAME_PREFIX_CAP + 12 for q in qualnames)
    handlers = [e.handler for e in result.entry_points]
    assert len(handlers) == 200
    assert len(set(handlers)) == 200
    assert all(len(h) <= kotlin._QUALNAME_PREFIX_CAP + 20 for h in handlers)


def test_nested_block_comment_in_method_spec_stays_linear():
    # Nested block comments inside `method = […]`: one left-to-right scan
    # strips every nesting level, with identical results; the pre-fix
    # stripper substituted the innermost pair once per level, which cost
    # quadratic time (depth 1600 took 0.8 s; a 1 MB file would have taken
    # hours -- item 37). Ceiling at least 9x the local time for CI (item 54).
    import time

    for depth, ceiling in ((1600, 0.5), (100_000, 6.0)):
        code = (
            'package p\n@RestController\nclass C {\n'
            '    @RequestMapping(path = ["/x"], method = [RequestMethod.GET '
            + "/* " * depth + "*/" * depth + '])\n'
            '    fun x(): String = "x"\n}\n'
        )
        start = time.monotonic()
        result = _analyze("C.kt", code)
        elapsed = time.monotonic() - start
        assert elapsed < ceiling, f"depth {depth} too slow: {elapsed:.2f}s"
        assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/x")]


def test_rejected_annotation_chain_stays_linear():
    # An annotation chain whose terminal matches no recovered shape: the
    # type scan and the declaration walk each re-classified every chain
    # suffix (N=5000 took 6 s; a 1 MB file would take hours -- item 38).
    # Each chain is classified once at its head; the safety net still names
    # the unrecovered declaration, once.
    import time

    for n, ceiling in ((5_000, 1.0), (50_000, 8.0)):
        code = "val a = 1\n// c\n" + "@A " * n + "class C unknown {\n    fun f() {}\n}\n"
        start = time.monotonic()
        result = _analyze("C.kt", code)
        elapsed = time.monotonic() - start
        assert elapsed < ceiling, f"N={n} too slow: {elapsed:.2f}s"
        assert "1 declaration not parsed (line 3)" in (result.module.parse_error or "")
        assert result.module.classes == []

    # Deterministic count pin (item 38, like the type-memo pin in
    # `test_long_type_reference_is_resolved_once_per_file`): the file has
    # one chain head, and `_wrapped_class` runs exactly once per pass that
    # classifies chains -- the module-name pass, the type scan and the
    # declaration walk: three calls total, independent of N. The pre-fix
    # walk called it once per chain suffix (N times here).
    counts = {"n": 0}
    original = kotlin._wrapped_class

    def counting(node: Any) -> Any:
        counts["n"] += 1
        return original(node)

    kotlin._wrapped_class = counting
    try:
        result = _analyze(
            "C.kt", "val a = 1\n// c\n" + "@A " * 5_000 + "class C unknown {\n    fun f() {}\n}\n"
        )
    finally:
        kotlin._wrapped_class = original
    assert counts["n"] == 3, counts["n"]
    assert "1 declaration not parsed (line 3)" in (result.module.parse_error or "")


def test_sql_literal_only_counts_for_sql_executing_calls():
    result = _analyze("Sql.kt", '''
        package com.shop
        import org.springframework.jdbc.core.JdbcTemplate
        class A(private val jdbc: JdbcTemplate) {
            fun log() = println("DELETE FROM orders")
            fun clear() = jdbc.update("delete from audit_log")
        }
    ''')
    assert _effects(result, "A.log") == []
    assert _effects(result, "A.clear") == [("db", "write", "audit_log")]


def test_sql_literal_gate_keys_on_the_resolved_type_name():
    # The gate reads the resolved simple type name, so an import alias and
    # the plain name behave identically -- and a non-repository type still
    # counts as print noise (item 28).
    result = _analyze("Repos.kt", '''
        package com.shop
        import com.shop.repository.OrderRepository as Orders
        class A(private val repo: Orders) {
            fun f() { repo.log("DELETE FROM orders") }
        }
        class B(private val repo: OrderRepository) {
            fun f() { repo.log("DELETE FROM orders") }
        }
        class C(private val service: OrderService) {
            fun f() { service.log("DELETE FROM orders") }
        }
    ''')
    assert _effects(result, "A.f") == [("db", "write", "orders")]
    assert _effects(result, "B.f") == [("db", "write", "orders")]
    assert _effects(result, "C.f") == []


def test_file_declared_type_shadows_known_client_type():
    result = _analyze("Shadow.kt", '''
        package com.shop
        class HttpClient {
            fun get() = 1
        }
        class Client(private val client: HttpClient) {
            fun fetch() = client.get()
        }
    ''')
    assert _effects(result, "Client.fetch") == []


def test_markers_inside_strings_are_not_reported():
    code = 'val s = """\n@GetMapping("/not-a-route")\n"""\nval t = "@GetMapping(\\"/also-no\\")"\n'
    stripped = strip_noncode(code)
    assert entry_marker_lines(stripped) == []
    assert "GetMapping" not in stripped


def test_guard_names_fully_qualified_lost_route():
    result = _analyze("Fq.kt", '''package com.shop
import org.springframework.web.bind.annotation.*
@RestController
class BController {
    @GetMapping("/ok")
    fun ok() = 1
    fun mid(x: Any, flag: Boolean): Int = when (x) {
        is String if flag -> 1
        else -> 0
    }

    @org.springframework.web.bind.annotation.PostMapping("/lost")
    fun lost() = 2
}
''')
    assert "1 entry point not parsed (line 12)" in result.module.parse_error


def test_guard_reports_non_ascii_alias_under_parse_error():
    # The marker regex uses the same Unicode `\w` identifier rule as the AST
    # path, so a lost entry point marked with a non-ASCII alias is reported by
    # the guard after a parse error (item 18).
    result = _analyze("U.kt", '''package com.shop
import org.springframework.web.bind.annotation.GetMapping as Öffnung
import org.springframework.web.bind.annotation.GetMapping
@RestController
class UController {
    @GetMapping("/ok")
    fun ok() = 1

    @Öffnung("/lost")
    fun lost(x: Any, flag: Boolean): Int = when (x) {
        is String if flag -> 1
        else -> 0
    }
}
''')
    assert result.module.parse_error is not None
    # The marker at line 9 was found only because the guard regex matches the
    # non-ASCII alias; its `fun` line is the lost declaration named below.
    assert "1 entry point not parsed (line 9)" in result.module.parse_error


def test_guard_reports_a_lost_marker_spelled_with_the_alias():
    # Item 10's guard half: under a parse error, a lost entry point whose
    # marker is an import alias is found and named by line, like a plain one.
    result = _analyze("AliasLost.kt", '''package com.shop
import org.springframework.web.bind.annotation.GetMapping as Get
import org.springframework.web.bind.annotation.RestController
@RestController
class AliasLost {
    @Get("/ok")
    fun ok() = 1
    context(_: KaSession)
    @Get("/lost")
    fun lost() = 2
}
''')
    assert result.module.parse_error is not None
    assert "1 entry point not parsed (line 9)" in result.module.parse_error
    assert [e.name for e in result.entry_points] == ["GET /ok"]


def test_orphaned_class_annotations_are_adopted():
    result = _analyze("PetController.kt", '''
        package com.shop
        private const val VIEWS = "pets/form"

        /** Form views. */
        @Controller
        @RequestMapping("/owners/{ownerId}")
        class PetController(private val pets: PetRepository) {
            @GetMapping("/pets/new")
            fun initCreationForm() = 1
        }
    ''')
    assert "GET /owners/{ownerId}/pets/new" in [e.name for e in result.entry_points]
    assert "spring" in result.frameworks


def test_orphaned_class_security_propagates():
    result = _analyze("Admin.kt", '''
        package com.shop
        private const val X = 1

        @PreAuthorize("hasRole('ADMIN')")
        @RestController
        class Admin {
            @GetMapping("/x")
            fun x() = 1
        }
    ''')
    assert result.entry_points[0].middleware == ["spring_security.PreAuthorize"]


def test_top_level_function_annotations_take_the_normal_path():
    # A top-level multi-annotation `fun` keeps its `modifiers` node and emits
    # the entry through the normal path -- this pins that the `adopted`
    # fallback is not what usually handles functions. (A real function-level
    # orphan exists only inside a class body the grammar wrapped in an
    # expression; `test_class_wrapped_in_expression_is_treated_as_a_class`
    # covers that one.)
    result = _analyze("Job.kt", '''
        package com.shop
        fun first() = 1

        /** Nightly. */
        @Transactional
        @Scheduled(cron = "0 0 * * * *")
        fun job() = 2
    ''')
    [ep] = result.entry_points
    assert (ep.kind, ep.name) == ("scheduled_job", "job job")
    # The KDoc stays on the modifiers: the normal path, not adoption.
    assert _func(result, "job").docstring == "Nightly."


def test_class_wrapped_in_expression_is_treated_as_a_class():
    # Grammar quirk: after a top-level `const`/comment boundary, a two-
    # annotation class group can wrap the whole `class Ctl { … }` in an
    # `infix_expression` inside the annotation expression, dropping the class
    # and promoting its members to top level. The analyzer treats that shape
    # as the class declaration it is: the annotations are its modifiers and
    # the lambda literal is its class body. The method annotation inside the
    # body is a real function-level orphan and is adopted from there.
    result = _analyze("Ctl.kt", '''
        package p
        const val X = 1
        // header comment
        @Controller
        @RequestMapping("/api")
        class Ctl {
            @GetMapping("/a")
            fun a(): String = "a"
        }
        const val Y = 1
        // header comment
        @RestController
        @RequestMapping("/api2")
        class Ctl2 {
            @GetMapping("/b")
            fun b(): String = "b"
        }
    ''')
    assert result.module.parse_error is None
    assert [c.name for c in result.module.classes] == ["Ctl", "Ctl2"]
    assert [f.qualname for f in result.module.functions] == ["Ctl.a", "Ctl2.b"]
    routes = [(e.method, e.path, e.handler) for e in result.entry_points]
    assert routes == [
        ("GET", "/api/a", "Ctl.kt::Ctl.a"),
        ("GET", "/api2/b", "Ctl.kt::Ctl2.b"),
    ]
    assert result.frameworks == {"spring"}


@pytest.mark.parametrize("decl", [
    "internal class Ctl", "private class Ctl", "abstract class Ctl", "open class Ctl",
    "enum class Ctl", "sealed class Ctl", "interface Ctl",
    # Detached spellings (item 34): with a primary constructor the grammar
    # parks the annotations in an expression beside a normal class_declaration
    # that keeps its own `modifiers` (the bare keyword); the class-level
    # annotations must still be adopted for its route.
    "data class Ctl(val x: Int)", "internal class Ctl(private val orders: OrderRepository)",
])
def test_wrapped_class_spelling_variants_are_recovered(decl: str):
    # A modifier or the `interface` keyword in the wrapped position must not
    # make the class vanish (item 27); the modifier+constructor spellings
    # must not lose the adopted route either (item 34): every spelling is
    # recovered like the plain one -- class, member function and the
    # `/api`-prefixed route.
    result = _analyze("Ctl.kt", f'''
        package p
        const val X = 1
        // header comment
        /** Ctl docs. */
        @Controller
        @RequestMapping("/api")
        {decl} {{
            @GetMapping("/a")
            fun a(): String = "a"
        }}
        const val Y = 1
        // header comment
        @RestController
        @RequestMapping("/api2")
        class Ctl2 {{
            @GetMapping("/b")
            fun b(): String = "b"
        }}
    ''')
    assert result.module.parse_error is None
    cls = next(c for c in result.module.classes if c.name == "Ctl")
    if "(" not in decl:  # the wrapped shape carries the KDoc; the detached one parks it outside the class node
        assert cls.docstring == "Ctl docs."
    assert "Ctl.a" in [f.qualname for f in result.module.functions]
    routes = [(e.method, e.path, e.handler) for e in result.entry_points]
    assert ("GET", "/api/a", "Ctl.kt::Ctl.a") in routes
    assert ("GET", "/api2/b", "Ctl.kt::Ctl2.b") in routes


def test_unrecoverable_wrapped_declaration_is_named_in_parse_error():
    # Safety net (item 27): a declaration the parser swallowed into an
    # annotation expression and that matches no recovered shape still names
    # its line in `parse_error` instead of vanishing silently.
    result = _analyze("Ctl.kt", '''
        package p
        const val X = 1
        // header comment
        @Controller
        @RequestMapping("/api")
        class Ctl unknown {
            @GetMapping("/a")
            fun a(): String = "a"
        }
    ''')
    assert "1 declaration not parsed (line 6)" in (result.module.parse_error or "")


def test_modifier_led_unrecovered_terminal_is_named_in_parse_error():
    # The plain `class C unknown { … }` terminal is reported (item 27). A
    # modifier-led spelling (`internal class C unknown { … }`) groups the
    # modifier, the keyword and the name into an inner infix expression and
    # used to slip past the safety net (item 41): reported by line like the
    # others.
    result = _analyze("Ctl.kt", '''
        val anchor = 1
        // c
        @Controller
        @RequestMapping("/api")
        internal class C unknown { @GetMapping("/x") fun x() = 1 }
    ''')
    assert "1 declaration not parsed (line 5)" in (result.module.parse_error or "")


@pytest.mark.parametrize("decl", ["internal data class", "private open class"])
def test_multi_modifier_unrecovered_terminal_is_named_in_parse_error(decl):
    # Two modifiers group along the terminal's left spine -- flat for two
    # (`internal data class`), nested for three -- and used to slip past
    # the safety net silently (item 51): reported by line like the other
    # spellings.
    result = _analyze("Ctl.kt", f'''
        val anchor = 1
        // c
        @Controller
        @RequestMapping("/api")
        {decl} C unknown {{ @GetMapping("/x") fun x() = 1 }}
    ''')
    assert "1 declaration not parsed (line 5)" in (result.module.parse_error or "")


def test_property_between_group_and_class_breaks_adoption():
    # A pending group is adopted only by the declaration that follows it
    # directly (comments may sit between -- item 40): `val fence` between
    # the stale group and the class clears the group, so the class keeps no
    # `/stale` route prefix.
    result = _analyze("Fence.kt", '''
        val anchor = 1
        // boundary
        @Controller
        @RequestMapping("/stale");
        val fence = 1
        internal class C(val n: Int) {
            @GetMapping("/ok")
            fun ok() = 1
        }
    ''')
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/ok")]
    assert result.module.parse_error is None


def test_parser_error_between_group_and_class_keeps_adoption():
    # An ERROR node is parser debris on a broken file, not an unrelated
    # declaration (item 52): it must not clear a pending group whose class
    # follows it, or the class silently loses its `/stale` route prefix.
    # The root here holds [annotated_expression(group), line_comment,
    # ERROR(`= )`), class_declaration] -- the comment is tolerated, so the
    # ERROR is the first sibling that used to break the group's adjacency
    # (verified against the real tree).
    result = _analyze("Err.kt", '''
        val anchor = 1
        @Controller
        @RequestMapping("/stale")
        // boundary comment
        = )
        class C {
            @GetMapping("/ok")
            fun ok() = 1
        }
    ''')
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/stale/ok")]


def test_bodyless_wrapped_classes_are_recovered():
    # Real-file shape (okhttp GraalSvm.kt, item 36): body-less `class Target…`
    # declarations under two annotations each. The grammar nests the whole
    # rest of the file inside one annotation-expression chain whose terminal
    # is `infix_expression(class, Name, …)`; every spelling is recovered as
    # an empty class, the chain's trailing declarations are processed
    # normally, and no parse-error note is needed.
    result = _analyze("GraalSvm.kt", '''
        package okhttp3.internal.graal

        import org.graalvm.nativeimage.hosted.TargetClass

        // generated boundary comment
        @TargetClass(okhttp3.internal.platform.BouncyCastlePlatform::class)
        @Delete
        class TargetDeleteAccount

        @TargetClass(okhttp3.internal.platform.ConscryptPlatform::class)
        @Delete
        class TargetPutAccount

        @TargetClass(okhttp3.internal.platform.Jdk9Platform::class)
        @Delete
        class TargetGetAccount

        @TargetClass(okhttp3.internal.platform.Jdk8Platform::class)
        @Delete
        class TargetPostAccount
    ''')
    assert result.module.parse_error is None
    assert [(c.name, c.line) for c in result.module.classes] == [
        ("TargetDeleteAccount", 6),
        ("TargetPutAccount", 10),
        ("TargetGetAccount", 14),
        # The last chain head starts at its second annotation: the quirk
        # splits the final chain after the `::class` argument.
        ("TargetPostAccount", 19),
    ]
    assert result.module.functions == []
    assert result.frameworks == set()
    assert result.module.name == "okhttp3.internal.graal.TargetDeleteAccount"


def test_classes_on_one_line_sort_by_name():
    # Emission is already in source order -- every class is appended in its
    # parent frame's forward loop, a recovered wrapped class included -- so
    # removing the (line, name) sort cannot be caught by sequence tests. Its
    # only observable case is siblings declared on one line, which sort by
    # name (round-4 decision): Zeta is declared first, Alpha sorts first.
    result = _analyze("One.kt", '''
        package p
        class Outer {
            class Zeta; class Alpha
        }
    ''')
    assert [(c.name, c.line) for c in result.module.classes] == [
        ("Outer", 2),
        ("Outer.Alpha", 3),
        ("Outer.Zeta", 3),
    ]


def test_recovered_class_counts_for_module_name_and_type_index():
    # A class recovered from the wrapped expression is a type of this file
    # like any other (item 30): as the first type it names the module, and it
    # shadows a same-named framework type (R5) so `client.get()` is not an
    # HTTP read.
    result = _analyze("Client.kt", '''
        package p
        const val X = 1
        // header comment
        @Controller
        @RequestMapping("/api")
        internal class HttpClient {
            fun get(): Int = 1
        }
        class Client(private val client: HttpClient) {
            fun fetch() = client.get()
        }
    ''')
    assert result.module.name == "p.HttpClient"
    assert "HttpClient" in [c.name for c in result.module.classes]
    assert _effects(result, "Client.fetch") == []
    assert "p.HttpClient.HttpClient.get" in _func(result, "Client.fetch").calls


def test_declared_modifiers_are_not_double_applied():
    result = _analyze("Norm.kt", '''
        package com.shop
        /** Doc. */
        @PreAuthorize("hasRole('ADMIN')")
        @RestController
        @RequestMapping("/admin")
        class Admin {
            @GetMapping("/x")
            fun x() = 1
            @GetMapping("/y")
            fun y() = 2
        }
    ''')
    assert result.frameworks == {"spring"}
    eps = result.entry_points
    assert len(eps) == 2
    assert all(e.middleware == ["spring_security.PreAuthorize"] for e in eps)

    # The same guard with a real detached group: a two-annotation group the
    # grammar parked in an expression sits beside a class that carries an
    # annotation of its own (item 46). Adoption must not fire -- the group's
    # `/stale` prefix must not stack onto the class on top of its own
    # modifiers.
    result = _analyze("Own.kt", '''
        val anchor = 1
        // boundary
        @Controller
        @RequestMapping("/stale")
        @RestController
        class Own(private val x: Int) {
            @GetMapping("/ok")
            fun ok() = 1
        }
    ''')
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/ok")]
    assert all(e.middleware == [] for e in result.entry_points)


# ---------------------------------------------------------------------------
# PR 2 Task 1: Ktor route discovery seam (`_ktor_routes`). The pass finds
# `routing` roots and walks their builder bodies, returning ordered route
# occurrences; it emits no entry points (that is Task 2).
# ---------------------------------------------------------------------------


def _routes(code: str):
    """Discovery seam under test: parse the snippet and run the Task 1 pass."""
    text = textwrap.dedent(code).lstrip("\n")
    assert kotlin.available()
    tree = kotlin._PARSER.parse(text.encode("utf-8"))
    return kotlin._ktor_routes(tree.root_node, text).routes


def test_ktor_routing_root_prefix_and_all_verbs():
    routes = _routes('''
        fun Application.module() {
            routing {
                get("/orders") {
                }
                post("/orders") {
                }
                put("/orders/{id}") {
                }
                patch("/orders/{id}") {
                }
                delete("/orders/{id}") {
                }
                head("/orders/{id}") {
                }
                options("/orders") {
                }
                query("/search") {
                }
                route("/api") {
                    route("v1") {
                        get("/users") {
                        }
                    }
                    get {
                    }
                }
                get {
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/orders"), ("POST", "/orders"), ("PUT", "/orders/{id}"),
        ("PATCH", "/orders/{id}"), ("DELETE", "/orders/{id}"), ("HEAD", "/orders/{id}"),
        ("OPTIONS", "/orders"), ("QUERY", "/search"), ("GET", "/api/v1/users"),
        ("GET", "/api"), ("GET", "/"),
    ]
    assert routes[0].line == 3
    assert routes[2].path_names == ("{id}",)


def test_ktor_routing_bootstrap_lambda_is_a_root():
    routes = _routes('''
        fun main() {
            embeddedServer(Netty, port = 8080) {
                routing {
                    get("/health") {
                        call.respondText("ok")
                    }
                }
            }.start(wait = true)
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/health")]
    assert routes[0].line == 4
    assert routes[0].owner == "main"


def test_ktor_routing_handle_takes_the_method_or_any():
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/anything") {
                    handle {
                        call.respondText("any")
                    }
                }
                route("/status/{codes}") {
                    for (method in listOf(HttpMethod.Get, HttpMethod.Post)) {
                        method(method) {
                            handle {
                                call.respondText("status")
                            }
                        }
                    }
                }
                route("/hello", HttpMethod.Get) {
                    handle {
                        call.respondText("hello")
                    }
                }
                route("/known-methods") {
                    method(CUSTOM_METHOD) {
                        handle {
                            call.respondText("custom")
                        }
                    }
                    method(HttpMethod.Put) {
                        handle {
                            call.respondText("put")
                        }
                    }
                }
                route("/two", HttpMethod.Get) {
                    method(HttpMethod.Post) {
                        handle {
                            call.respondText("two")
                        }
                    }
                }
                route("/multi", HttpMethod.Get, HttpMethod.Post) {
                    handle {
                        call.respondText("multi")
                    }
                }
                route("/fq", io.ktor.http.HttpMethod.Delete) {
                    handle {
                        call.respondText("fq")
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("ANY", "/anything"), ("ANY", "/status/{codes}"), ("GET", "/hello"),
        ("ANY", "/known-methods"), ("PUT", "/known-methods"), ("POST", "/two"),
        ("ANY", "/multi"), ("ANY", "/fq"),
    ]
    # The `handle` call's own line is the registration line.
    assert routes[0].line == 4


def test_ktor_routing_templates_and_dynamic_arguments():
    routes = _routes(r'''
        fun Application.module() {
            routing {
                get("$base/orders") {
                }
                get("/orders/${id}") {
                }
                get("/a/\$x") {
                }
                get("""/raw/$x""") {
                }
                get(ORDERS) {
                }
                get("/orders/" + id) {
                }
                get(makePath()) {
                }
                get("/o/$y.z") {
                }
                get("/a$$b") {
                }
                get("/cost-$") {
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/<base>/orders"), ("GET", "/orders/<id>"), ("GET", "/a/$x"),
        ("GET", "/raw/<x>"), ("GET", "/<ORDERS>"), ("GET", "/<\"/orders/\" + id>"),
        ("GET", "/<makePath()>"), ("GET", "/o/<y>.z"), ("GET", "/a$<b>"),
        ("GET", "/cost-$"),
    ]
    assert all(r.path_names == () for r in routes)


def test_ktor_routing_path_names_keep_their_spelling():
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/o/{id}") {
                    get("{sub...}") {
                    }
                    get("{opt?}") {
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/o/{id}/{sub...}"), ("GET", "/o/{id}/{opt?}"),
    ]
    assert routes[0].path_names == ("{id}", "{sub...}")
    assert routes[1].path_names == ("{id}", "{opt?}")

    # Fix round 1c, T3: braces inside a dynamic marker are not path inputs.
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/o/{id}") {
                    get("/x/${cfg("{x}")}") {
                    }
                    get("{a}" + x) {
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/o/{id}/x/<cfg(\"{x}\")>"), ("GET", "/o/{id}/<\"{a}\" + x>"),
    ]
    assert routes[0].path_names == ("{id}",)
    assert routes[1].path_names == ("{id}",)


def test_ktor_routing_rejects_regex_typed_and_other_dsl():
    routes = _routes('''
        fun Application.module() {
            routing {
                get(Regex("/y")) {
                }
                route(Regex("/x")) {
                    get {
                    }
                }
                post<Order>("/orders") { order ->
                }
                webSocket("/ws") {
                }
                client.get("/k") {
                }
                get("/y".toRegex()) {
                }
                route("/x".toRegex()) {
                    get {
                    }
                }
                get(kotlin.text.Regex("/fq")) {
                }
                get(Regex.fromLiteral("/lit")) {
                }
                get(ORDERS.toRegex()) {
                }
                get(Regex.escape("/x")) {
                }
                get(kotlin.text.Regex.fromLiteral("/x")) {
                }
                get(Regex.Companion.fromLiteral("/x")) {
                }
                get(Config.Regex) {
                }
                get(toRegex("/x")) {
                }
                get(SomeObject.Companion.fromLiteral("/x")) {
                }
                get(kotlin.text.Regex.escape("/x")) {
                }
                get(ROUTES.orders) {
                }
            }
        }
    ''')
    # The regex shapes give no entry; the other four shapes are markers
    # (`Regex.escape` and `kotlin.text.Regex.escape` return a String, fix
    # round 1c N1). Every regex shape above is rejected -- including the two
    # left-nested callee chains of fix round 1d, D4
    # (`kotlin.text.Regex.fromLiteral`, `Regex.Companion.fromLiteral`) and,
    # per ruling L (fix round 1e E2), a navigation path ending in `Regex`
    # (`Config.Regex`) and a call whose callee chain ends in `toRegex`
    # (`toRegex("/x")`). The markers keep their source text.
    assert [(r.method, r.path) for r in routes] == [
        ('GET', '/<Regex.escape("/x")>'),
        ('GET', '/<SomeObject.Companion.fromLiteral("/x")>'),
        ('GET', '/<kotlin.text.Regex.escape("/x")>'),
        ('GET', '/<ROUTES.orders>'),
    ]


def test_ktor_routing_never_enters_a_non_builder_lambda():
    # C17 (OpenAPI describe chain), C18 (HTMX) and C19 (HTML DSL), verbatim
    # from scratch/ktor-probes/probe_task01.py.
    c17 = _routes('''
        fun Application.module() {
            routing {
                get("/bytes/{numbytes}") {
                    call.respondBytes(Random.nextBytes(16))
                }.describe {
                    tag("Dynamic data")
                    parameters {
                        query("seed") {
                            schema = jsonSchema<Int>()
                        }
                    }
                }
                query("/search") {
                    call.respondText("q")
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in c17] == [
        ("GET", "/bytes/{numbytes}"), ("QUERY", "/search"),
    ]
    c18 = _routes('''
        fun Application.configureHtmx() {
            routing {
                route("data") {
                    get {
                        call.respondText("Please use HTMX to load this data")
                    }
                    hx.get {
                        call.respondText("<p>Data loaded via HTMX!</p>")
                    }
                    hx {
                        target("#result") {
                            get {
                                call.respondText("<p>Data for #result element</p>")
                            }
                        }
                        trigger("#load-button") {
                            get {
                                call.respondText("<p>Data loaded by #load-button</p>")
                            }
                        }
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in c18] == [("GET", "/data")]
    c19 = _routes('''
        fun Application.module() {
            routing {
                get("/") {
                    call.respondHtml {
                        head {
                            title("Message Board")
                        }
                        body {
                            h1 { +"Hello" }
                        }
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in c19] == [("GET", "/")]


def test_ktor_routing_ignores_calls_that_are_not_the_statement():
    routes = _routes('''
        fun Application.module() {
            routing {
                listOf("a").forEach {
                    get(it) {
                    }
                }
                val r = get("/h") {
                }
                return@routing get("/i") {
                }
            }
        }
    ''')
    assert routes == []


def test_ktor_routing_annotated_statements_are_transparent():
    # Walk rule T: an `annotated_expression` met as a statement is
    # transparent -- the statement is its last named child that is not an
    # `annotation`, unwrapped iteratively (one level per annotation -- the
    # grammar nests them), then handled exactly as before. Nothing else is
    # entered (the annotation's own arguments are never statements), and the
    # registration line is the verb's line, never the annotation's.
    rows = [
        ('@OptIn(X::class) get("/a") { }', [("GET", "/a", ())]),
        ('@Suppress("x") route("/r") { get("/q") { } }', [("GET", "/r/q", ())]),
        ('@X authenticate { get("/b") { } }', [("GET", "/b", ("ktor.authenticate",))]),
        ('@A @B get("/a") { }', [("GET", "/a", ())]),
        ('@OptIn(X::class) get("/a") { }.describe { }', [("GET", "/a", ())]),
        (
            'route("/p", HttpMethod.Post) { @X handle(handler = { a.one() }) }',
            [("POST", "/p", ())],
        ),
        (
            'if (flag) { @OptIn(X::class) get("/a") { } }\n        get("/b") { }',
            [("GET", "/a", ()), ("GET", "/b", ())],
        ),
        (
            '@OptIn(X::class) authenticate { get("/a") { } }',
            [("GET", "/a", ("ktor.authenticate",))],
        ),
        (
            '@OptIn(X::class) authenticate(optional = true) { get("/a") { } }',
            [("GET", "/a", ("ktor.authenticate_optional",))],
        ),
    ]
    for shape, expected in rows:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n"
            f"        {shape}\n"
            f"    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == expected, shape
    assert _routes('''
        fun Application.module() {
            routing {
                route("/p", HttpMethod.Post) { @X handle(handler = { a.one() }) }
            }
        }
    ''')[0].handler.type == "lambda_literal"

    # Controls, already right today: the annotation on its own line inside a
    # builder body, and the annotation on the `routing` statement line.
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/p") {
                    @OptIn(X::class)
                    get("/q") { }
                }
            }
        }
    ''')
    assert [(r.method, r.path, r.middleware) for r in routes] == [("GET", "/p/q", ())]
    routes = _routes(
        'fun Application.module() {\n    @OptIn(X::class) routing { get("/r") { } }\n}\n'
    )
    assert [(r.method, r.path, r.middleware) for r in routes] == [("GET", "/r", ())]

    # The registration line is the verb's line (the call), never the
    # annotation's.
    routes = _routes(
        'fun Application.module() {\n    routing {\n'
        '        @OptIn(X::class) get("/a") { }\n'
        '        get("/b") { }\n    }\n}\n'
    )
    assert [r.line for r in routes] == [3, 4]

    # The verb's line even when the annotation starts one line above it.
    routes = _routes(
        'fun Application.module() {\n    routing {\n'
        '        @OptIn(\n            X::class) get("/a") { }\n'
        '        get("/b") { }\n    }\n}\n'
    )
    assert [r.line for r in routes] == [4, 5]

    # An annotation's own arguments are never statements: a route call inside
    # them is not read.
    routes = _routes(
        'fun Application.module() {\n    routing {\n'
        '        @X(route("/r") { get("/q") { } })\n'
        '        get("/b") { }\n    }\n}\n'
    )
    assert [(r.method, r.path, r.middleware) for r in routes] == [("GET", "/b", ())]


def test_ktor_routing_each_routing_body_is_walked_once():
    routes = _routes('''
        fun Application.a() {
            routing {
                get("/a") {
                }
            }
        }
        fun Application.b() {
            routing {
                get("/a") {
                }
            }
        }
        fun Application.module() {
            routing {
                route("/outer") {
                    routing {
                        get("/nested") {
                        }
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/a"), ("GET", "/a"), ("GET", "/outer/nested"),
    ]


def test_ktor_routing_owner_is_the_enclosing_declaration():
    routes = _routes('''
        val server = embeddedServer(Netty, port = 8080) {
            routing {
                get("/prop") {
                }
            }
        }
        class Boot {
            fun start() {
                routing {
                    get("/cls") {
                    }
                }
            }
        }
        fun Application.module() {
            routing {
                get("/mod") {
                }
            }
        }
    ''')
    assert [r.owner for r in routes] == ["server", "Boot.start", "module"]


def test_ktor_routing_qualified_routing_is_a_root():
    routes = _routes('''
        fun Application.module() {
            testApplication {
                application.routing {
                    get("/x") {
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/x")]


def test_ktor_routing_no_root_no_route():
    routes = _routes('''
        fun Application.module() {
            get("/x") {
            }
            route("/y") {
                get {
                }
            }
        }
    ''')
    assert routes == []


def test_ktor_routing_callback_or_reference():
    routes = _routes('''
        fun Application.module() {
            routing {
                get("/a", ::listOrders)
                get("/svc", ::Service.list)
                get("/a::b")
                get("/x", h = ::Service.list)
                get("/y", (::listOrders))
                get("/z", ::Outer.Inner.list)
                get("/c", /* :: */ ::listOrders)
                get("/w", ::Outer.
                    Inner.list)
                get("/u", ::Outer./* c */Inner.list)
                get("/t", h /* c */ = ::x)
                get("/s", h = /* :: */ ::x)
                get("/r", ( /* :: */ ::listOrders ))
                get("/b") {
                    listOrders(it)
                }
                route("/h", HttpMethod.Get) {
                    handle {
                    }
                }
            }
        }
    ''')
    assert routes[0].reference == "listOrders" and routes[0].handler is None
    assert routes[1].reference == "Service.list" and routes[1].handler is None
    # A path that merely contains `::` carries no reference (fix round 1c N2).
    assert routes[2].reference is None and routes[2].handler is None
    # Fix round 1d, D3: exotic reference spellings are found. A named
    # argument's label is skipped (`h = ::Service.list`), one
    # `parenthesized_expression` layer is unwrapped (`(::listOrders)` --
    # never `listOrders)`), and a left-nested navigation chain is walked
    # (`::Outer.Inner.list`), the text ending where the chain ends.
    assert routes[3].reference == "Service.list" and routes[3].handler is None
    assert routes[4].reference == "listOrders" and routes[4].handler is None
    assert routes[5].reference == "Outer.Inner.list" and routes[5].handler is None
    # Fix round 1e, E3/E4 (ruling M): a comment never decides a shape, and
    # the reference text goes through `_receiver_text`, so comments and line
    # breaks never survive in it.
    assert [(r.path, r.reference, r.handler) for r in routes[6:12]] == [
        ("/c", "listOrders", None), ("/w", "Outer.Inner.list", None), ("/u", "Outer.Inner.list", None),
        ("/t", "x", None), ("/s", "x", None), ("/r", "listOrders", None),
    ]
    for route in routes[12:]:
        assert route.handler is not None and route.handler.type == "annotated_lambda"
        assert route.reference is None
    # Fix round 1d, D2: the reference cap is pinned (mutant: drop
    # `_ktor_cap` from the reference text).
    capped = _routes(f'''
        fun Application.module() {{
            routing {{
                get("/r", ::{"a" * 500})
            }}
        }}
    ''')
    assert capped[0].reference == "a" * 120 + "…"


def test_ktor_routing_marker_is_capped():
    routes = _routes(f'''
        fun Application.module() {{
            routing {{
                get({"a" * 500}) {{
                }}
            }}
        }}
    ''')
    assert routes[0].path == "/<" + "a" * 120 + "…>"


def test_ktor_routing_deep_nesting_does_not_recurse():
    # With the builder nesting cap (fix F7) a 2,000-deep nest is truncated at
    # 64 bodies, so nothing beyond the 65th `route` is read: the test pins
    # that the walk terminates without exception, yields no occurrence, and
    # reports the 65th `route`'s line (line 2 + 65) as the cap line.
    import time

    depth = 2000
    body = (
        "fun Application.module() {\n    routing {\n"
        + '        route("d") {\n' * depth
        + '            get("/x") {\n            }\n'
        + "        }\n" * depth
        + "    }\n}\n"
    )
    start = time.monotonic()
    assert kotlin.available()
    tree = kotlin._PARSER.parse(body.encode("utf-8"))
    assert not tree.root_node.has_error
    discovery = kotlin._ktor_routes(tree.root_node, body)
    assert time.monotonic() - start < 6.0
    assert discovery.routes == []
    assert discovery.nesting_cap_line == 67


def test_ktor_routing_deep_nesting_stays_linear():
    # Fix F1: entering a `route` body must cost O(1), not a prefix copy; the
    # builder nesting cap (fix F7) truncates the walk at 64 bodies, so deep
    # nests parse + walk fast and yield no occurrence.
    import time

    for depth, ceiling in ((4_000, 2.0), (32_000, 6.0)):
        body = (
            "fun Application.module() {\n    routing {\n"
            + '    route("d") {\n' * depth
            + '        get("/x") {\n        }\n'
            + "    }\n" * depth
            + "    }\n}\n"
        )
        start = time.monotonic()
        assert kotlin.available()
        tree = kotlin._PARSER.parse(body.encode("utf-8"))
        discovery = kotlin._ktor_routes(tree.root_node, body)
        elapsed = time.monotonic() - start
        assert elapsed < ceiling, f"depth {depth} too slow: {elapsed:.2f}s"
        assert discovery.routes == []
        assert discovery.nesting_cap_line == 67  # the 65th `route`, line 2 + 65


def test_ktor_routing_comment_run_stays_linear():
    # Fix round 1f, F1: `_ktor_arg_parts` (the label skip shared by
    # `_ktor_reference_span` and `_ktor_first_arg`) must walk a run of
    # comment nodes by index and slice once -- a `rest[1:]` per comment
    # copies the list each time, which is quadratic (about 3 s at 50,000
    # comments before the fix).
    import time

    n = 50_000
    code = (
        "fun Application.module() {\n    routing {\n"
        + '    get("/x", h ' + "/**/" * n + " = ::y)\n"
        + "    }\n}\n"
    )
    start = time.perf_counter()
    assert kotlin.available()
    tree = kotlin._PARSER.parse(code.encode("utf-8"))
    assert tree.root_node.has_error is False
    discovery = kotlin._ktor_routes(tree.root_node, code)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.5, f"comment run too slow: {elapsed:.2f}s"
    assert [(r.method, r.path, r.reference) for r in discovery.routes] == [
        ("GET", "/x", "y")
    ]

    # Fix round 1g, X5.3: `_ktor_arg_parts` also governs `_ktor_first_arg`'s
    # label skip -- a comment run between a named path and its `=` must not
    # slow the path read either.
    code2 = (
        "fun Application.module() {\n    routing {\n"
        + '    get(path ' + "/**/" * n + ' = "/x") { }\n'
        + "    }\n}\n"
    )
    start = time.perf_counter()
    tree = kotlin._PARSER.parse(code2.encode("utf-8"))
    assert tree.root_node.has_error is False
    discovery = kotlin._ktor_routes(tree.root_node, code2)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.5, f"comment run too slow: {elapsed:.2f}s"
    assert [(r.method, r.path) for r in discovery.routes] == [("GET", "/x")]


def test_ktor_routing_wrapped_lambda_arguments_count():
    # Ruling Q: one reader (`_ktor_arg_lambda`) decides what a lambda
    # argument is -- past parentheses and annotations too. One wrapped lambda
    # argument is the handler; two lambda arguments are ambiguous and give
    # no handler; builder bodies are entered past the wrappers.
    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = ({ a.one() }))
            }
        }
    ''')
    assert [(x.method, x.path, x.reference) for x in r] == [("GET", "/a", None)]
    assert [x.handler.type for x in r] == ["lambda_literal"]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = @X { a.one() })
            }
        }
    ''')
    assert [(x.method, x.path, x.reference) for x in r] == [("GET", "/a", None)]
    assert [x.handler.type for x in r] == ["lambda_literal"]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = (@X { a.one() }))
            }
        }
    ''')
    assert [(x.method, x.path, x.reference) for x in r] == [("GET", "/a", None)]
    assert [x.handler.type for x in r] == ["lambda_literal"]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = ({ a.one() }), other = { b.two() })
            }
        }
    ''')
    assert [(x.method, x.path) for x in r] == [("GET", "/a")]
    assert [x.handler for x in r] == [None]
    assert [x.reference for x in r] == [None]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = @X { a.one() }, other = { b.two() })
            }
        }
    ''')
    assert [(x.method, x.path) for x in r] == [("GET", "/a")]
    assert [x.handler for x in r] == [None]
    assert [x.reference for x in r] == [None]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = { a.one() }, other = @Y { b.two() })
            }
        }
    ''')
    assert [(x.method, x.path) for x in r] == [("GET", "/a")]
    assert [x.handler for x in r] == [None]
    assert [x.reference for x in r] == [None]

    r = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = (@X { a.one() }), other = ({ b.two() }))
            }
        }
    ''')
    assert [(x.method, x.path) for x in r] == [("GET", "/a")]
    assert [x.handler for x in r] == [None]
    assert [x.reference for x in r] == [None]

    r = _routes('''
        fun Application.module() {
            routing {
                route("/p", build = @X { handle { } })
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("ANY", "/p", "annotated_lambda")]

    r = _routes('''
        fun Application.module() {
            routing {
                route("/p", build = (@X { handle { } }))
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("ANY", "/p", "annotated_lambda")]

    r = _routes('''
        fun Application.module() {
            routing {
                method(HttpMethod.Get, body = ({ handle { } }))
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("GET", "/", "annotated_lambda")]

    r = _routes('''
        fun Application.module() {
            routing {
                authenticate("x", build = ({ get("/s") { } }))
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("GET", "/s", "annotated_lambda")]

    r = _routes(
        'fun Application.module() { routing(build = @X { get("/r") { } }) }'
    )
    assert [(x.method, x.path, x.handler.type) for x in r] == [("GET", "/r", "annotated_lambda")]


def test_ktor_routing_labeled_lambda_arguments_count():
    # Ruling Q′ (extends ruling Q): a `labeled_expression` (`handler =
    # loop@{ … }`) is a lambda wrapper too -- the lambda is the wrapper's
    # last named child. One labeled lambda argument is the handler; two
    # lambda arguments are ambiguous and give no handler; builder and root
    # bodies are entered past the label.
    rows = [
        ('get("/a", handler = loop@{ a.one() })', ("GET", "/a", "lambda_literal")),
        ('get(handler = loop@{ a.one() })', ("GET", "/", "lambda_literal")),
        ('get("/a", handler = loop@{ a.one() }, other = { b.two() })', ("GET", "/a", None)),
        ('route("/p", build = loop@{ handle { } })', ("ANY", "/p", "annotated_lambda")),
    ]
    for shape, expected in rows:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n"
            f"        {shape}\n"
            f"    }}\n}}\n"
        )
        assert [
            (r.method, r.path, r.handler.type if r.handler is not None else None)
            for r in routes
        ] == [expected], shape
    routes = _routes('''
        fun Application.module() {
            routing(build = lbl@{ get("/r") { } })
        }
    ''')
    assert [(r.method, r.path, r.handler.type) for r in routes] == [
        ("GET", "/r", "annotated_lambda"),
    ]

    # Controls, already right today: trailing labeled lambdas.
    routes = _routes('''
        fun Application.module() {
            routing {
                get("/x") loop@{ a.one() }
            }
        }
    ''')
    assert [(r.method, r.path, r.handler.type) for r in routes] == [
        ("GET", "/x", "annotated_lambda"),
    ]
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/p") tag@{ get("/q") { } }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/p/q")]
    routes = _routes('''
        fun Application.module() {
            routing {
                authenticate("x") lbl@{ get("/s") { } }
            }
        }
    ''')
    assert [(r.method, r.path, r.middleware) for r in routes] == [
        ("GET", "/s", ("ktor.authenticate",)),
    ]


def test_ktor_routing_path_and_selector_skip_lambda_arguments():
    # Rulings O and P: the path of a verb or a `route` is never a lambda
    # argument (ruling P: the path argument is the first non-lambda argument
    # whose label is not `method`), and a `route`'s selector
    # arguments are its non-lambda arguments except the path argument (by
    # identity). Named arguments may stand in any order.
    cases = [
        ('route(build = { handle { } })', ("ANY", "/")),
        ('route(build = { get("/q") { } }, path = "/p")', ("GET", "/p/q")),
        ('get(handler = { a.one() })', ("GET", "/")),
        ('get(build = { a.one() }, path = "/q")', ("GET", "/q")),
        ('route("/p", method = HttpMethod.Put, build = { handle { } })', ("PUT", "/p")),
        ('route(build = { handle { } }, method = HttpMethod.Put, path = "/p")', ("PUT", "/p")),
        ('method(body = { handle { } }, method = HttpMethod.Get)', ("GET", "/")),
        ('route(method = HttpMethod.Put) { handle { } }', ("PUT", "/")),
        # The only pin where the comment before the selector's `=` is
        # load-bearing: the label is matched past the comment, so the method
        # argument never becomes the path.
        ('route(method /* c */ = HttpMethod.Put) { handle { } }', ("PUT", "/")),
        ('route("/p", method /* c */ = HttpMethod.Put) { handle { } }', ("PUT", "/p")),
        ('route(method = HttpMethod.Put, "/p") { handle { } }', ("PUT", "/p")),
        # Ruling M extended: the label's backticks are stripped, so a
        # backticked `method` selects PUT instead of becoming the path; the
        # positional-path shape is the control.
        ('route(`method` = HttpMethod.Put, "/p") { handle { } }', ("PUT", "/p")),
        ('route("/p", `method` = HttpMethod.Put) { handle { } }', ("PUT", "/p")),
    ]
    for shape, expected in cases:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n"
            f"        {shape}\n"
            f"    }}\n}}\n"
        )
        assert [(r.method, r.path) for r in routes] == [expected], shape

    # Controls, unchanged.
    controls = [
        ('route { handle { } }', ("ANY", "/")),
        ('get { a.one() }', ("GET", "/")),
        ('route(path = "/p", build = { get("/q") { } })', ("GET", "/p/q")),
        ('route("/p") { handle { } }', ("ANY", "/p")),
        ('route("/p", HttpMethod.Put) { handle { } }', ("PUT", "/p")),
        ('route("/p", method = X.Put) { handle { } }', ("ANY", "/p")),
        ('route("/p", HttpMethod.Put, HttpMethod.Get) { handle { } }', ("ANY", "/p")),
        ('get("/q", name = "x")', ("GET", "/q")),
    ]
    for shape, expected in controls:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n"
            f"        {shape}\n"
            f"    }}\n}}\n"
        )
        assert [(r.method, r.path) for r in routes] == [expected], shape

    # Pins for decision Q7: a comment may sit anywhere around a selector
    # argument -- between the label and its `=`, before or after the
    # expression -- without changing what the expression resolves to; and
    # the expression is read structurally (the argument's expression, never
    # its whole text), so anything that is not exactly `HttpMethod.<Member>`
    # -- another object, a parenthesized layer, an `if` -- leaves the
    # selector unresolved (ANY).
    resolved = [
        ('route("/p", method = /* c */ HttpMethod.Put) { handle { } }', ("PUT", "/p")),
        ('route("/p", HttpMethod.Put /* c */) { handle { } }', ("PUT", "/p")),
        ('route("/p", /* c */ HttpMethod.Put /* c */) { handle { } }', ("PUT", "/p")),
        (
            'route("/p", method /* c */ = /* c */ HttpMethod.Put /* c */) { handle { } }',
            ("PUT", "/p"),
        ),
    ]
    unresolved = [
        ('route("/p", method = /* c */ X.Put) { handle { } }', ("ANY", "/p")),
        ('route("/p", /* c */ m ?: HttpMethod.Put) { handle { } }', ("ANY", "/p")),
        ('route("/p", (HttpMethod.Put)) { handle { } }', ("ANY", "/p")),
        (
            'route("/p", if (c) HttpMethod.Put else HttpMethod.Get) { handle { } }',
            ("ANY", "/p"),
        ),
    ]
    for shape, expected in resolved + unresolved:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n"
            f"        {shape}\n"
            f"    }}\n}}\n"
        )
        assert [(r.method, r.path) for r in routes] == [expected], shape


def test_ktor_routing_named_lambda_pins_for_handle_and_route_selector():
    # Pins: a `handle`'s named lambda argument is its handler (ruling N), and
    # a `route`'s named body lambda never counts as a selector argument
    # (`_ktor_route_selector` reads non-lambda arguments only).
    r = _routes('''
        fun Application.module() {
            routing {
                handle(handler = { a.one() })
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type, x.reference) for x in r] == [
        ("ANY", "/", "lambda_literal", None),
    ]
    r = _routes('''
        fun Application.module() {
            routing {
                route("/p", HttpMethod.Post) {
                    handle(handler = { a.two() })
                }
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("POST", "/p", "lambda_literal")]
    r = _routes('''
        fun Application.module() {
            routing {
                route("/p", HttpMethod.Post, build = { handle { } })
            }
        }
    ''')
    assert [(x.method, x.path, x.handler.type) for x in r] == [("POST", "/p", "annotated_lambda")]


def test_ktor_routing_deep_control_nesting_is_read():
    # Fix F7's scope: the cap counts builder bodies only, so 20,000 nested
    # `if` blocks are all transparent and the leaf route is still found.
    import time

    depth = 20_000
    body = (
        "fun Application.module() {\n    routing {\n"
        + '    if (c) {\n' * depth
        + '        get("/x") {\n        }\n'
        + "    }\n" * depth
        + "    }\n}\n"
    )
    start = time.monotonic()
    assert kotlin.available()
    tree = kotlin._PARSER.parse(body.encode("utf-8"))
    assert not tree.root_node.has_error
    discovery = kotlin._ktor_routes(tree.root_node, body)
    elapsed = time.monotonic() - start
    assert elapsed < 3.0, f"deep control nesting too slow: {elapsed:.2f}s"
    assert [(r.method, r.path) for r in discovery.routes] == [("GET", "/x")]
    assert discovery.nesting_cap_line is None


def test_ktor_routing_nesting_cap_is_reported():
    # Fix F7: builder bodies nested deeper than 64 levels are not entered and
    # `analyze` names the first unread builder call in `parse_error`.
    def nest(depth: int) -> str:
        return (
            "fun Application.module() {\n    routing {\n"
            + '    route("d") {\n' * depth
            + '        get("/x") {\n        }\n'
            + "    }\n" * depth
            + "    }\n}\n"
        )

    body = nest(65)
    result = _analyze("Cap.kt", body)
    assert result.module.parse_error == (
        "Ktor routing nested deeper than 64 levels was not read (line 67)"
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    assert discovery.routes == []
    assert discovery.nesting_cap_line == 67

    body = nest(64)
    result = _analyze("Cap64.kt", body)
    assert result.module.parse_error is None
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    assert discovery.nesting_cap_line is None
    assert [(r.method, r.path) for r in discovery.routes] == [("GET", "/d" * 64 + "/x")]

    # Fix round 1c, N3: the cap line names only a body that would have been
    # walked. At depth 64, `authenticate(handler)` (no lambda) and a regex
    # `route` are skipped by their own rules before the cap check, so the
    # reported line is the readable `route("/deep")` call.
    body = (
        "fun Application.module() {\n    routing {\n"
        + '    route("d") {\n' * 64
        + "    authenticate(handler)\n"
        + '    route(Regex("x")) { }\n'
        + '    route("/deep") {\n        get("/x") {\n        }\n    }\n'
        + "    }\n" * 64
        + "    }\n}\n"
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    assert discovery.routes == []
    assert discovery.nesting_cap_line == 2 + 64 + 3  # the `route("/deep") {` line


def test_ktor_routing_long_prefix_is_cut_once_per_file():
    # Fix Q4: the long literal prefix is composed once per builder body; every
    # verb under it finalizes its own cut copy of the display path (256
    # characters, `<…>` tail), the first cut emission's line is reported once
    # per file, and `_emit_ktor`'s capped base keeps the identities and the
    # ` #n` suffixes stable.
    long = "a" * 300
    cut = "/" + "a" * 252 + "<…>"
    body = (
        "fun Application.module() {\n"          # 1
        "    routing {\n"                        # 2
        f'    route("{long}") {{\n'              # 3
        '        get("/x") {\n'                  # 4
        "        }\n"                            # 5
        '        get("/y") {\n'                  # 6
        "        }\n"                            # 7
        "    }\n"                                # 8
        "    }\n"                                # 9
        "    routing {\n"                        # 10
        f'        get("{long}") {{\n'            # 11
        "        }\n"                            # 12
        "    }\n"                                # 13
        "}\n"                                    # 14
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    routes = discovery.routes
    assert [(r.line, r.method, r.path) for r in routes] == [
        (4, "GET", cut),
        (6, "GET", cut),
        (11, "GET", cut),
    ]
    assert all(r.path_names == () for r in routes)
    assert discovery.path_cap_line == 4
    assert discovery.nesting_cap_line is None
    result = _analyze("Long.kt", body)
    assert result.module.parse_error == (
        "Ktor route path truncated to 256 characters (line 4)"
    )
    assert [(e.name, e.handler, e.line) for e in result.entry_points] == [
        ("GET " + cut, "Long.kt::<GET /" + "a" * 114 + "…>", 4),
        ("GET " + cut, "Long.kt::<GET /" + "a" * 114 + "…> #2", 6),
        ("GET " + cut, "Long.kt::<GET /" + "a" * 114 + "…> #3", 11),
    ]


def test_ktor_routing_display_path_boundary_keeps_whole_paths():
    # Fix Q4, D2/D8: a path of exactly 256 characters stays whole, 257 is
    # cut. The empty `get { }` segment drops the prefix's trailing slash, so
    # the verb's own display recovers 257 -> 256, while the walk state keeps
    # 257 and the `handle` under the same `route` is cut again.
    cut = "/" + "a" * 252 + "<…>"
    body = (
        "fun Application.module() {\n"                # 1
        "    routing {\n"                              # 2
        '        get("' + "a" * 255 + '") {\n'         # 3
        "        }\n"                                  # 4
        '        get("' + "a" * 256 + '") {\n'         # 5
        "        }\n"                                  # 6
        '        route("' + "a" * 255 + '/") {\n'      # 7
        "            get {\n"                          # 8
        "            }\n"                              # 9
        "            handle {\n"                       # 10
        "            }\n"                              # 11
        "        }\n"                                  # 12
        '        get("/s") {\n'                        # 13
        "        }\n"                                  # 14
        "    }\n"                                      # 15
        "}\n"                                          # 16
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    routes = discovery.routes
    assert [(r.line, r.method, r.path, len(r.path)) for r in routes] == [
        (3, "GET", "/" + "a" * 255, 256),
        (5, "GET", cut, 256),
        (8, "GET", "/" + "a" * 255, 256),
        (10, "ANY", cut, 256),
        (13, "GET", "/s", 2),
    ]
    assert discovery.path_cap_line == 5
    assert discovery.nesting_cap_line is None


def test_ktor_routing_cut_handle_inherits_method_and_auth():
    # Fix Q4: a cut `handle` finalizes the current state as it is -- the
    # selector and the `authenticate` marker ride the subtree exactly as
    # they do for a whole path.
    cut = "/" + "a" * 252 + "<…>"
    body = (
        "fun Application.module() {\n"                  # 1
        "    routing {\n"                                # 2
        '        route("' + "a" * 300 + '") {\n'         # 3
        "            method(HttpMethod.Get) {\n"         # 4
        '                authenticate("session") {\n'    # 5
        "                    handle {\n"                 # 6
        "                    }\n"                        # 7
        "                }\n"                            # 8
        "            }\n"                                # 9
        "            handle {\n"                         # 10
        "            }\n"                                # 11
        "        }\n"                                    # 12
        '        get("/s") {\n'                          # 13
        "        }\n"                                    # 14
        "    }\n"                                        # 15
        "}\n"                                            # 16
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    routes = discovery.routes
    assert [(r.line, r.method, r.path, r.middleware) for r in routes] == [
        (6, "GET", cut, ("ktor.authenticate",)),
        (10, "ANY", cut, ()),
        (13, "GET", "/s", ()),
    ]
    assert discovery.path_cap_line == 6
    assert discovery.nesting_cap_line is None


def test_ktor_routing_cut_note_appends_to_parse_error():
    # Fix Q4, D5: the truncation note is appended to an existing parse
    # error. The extra brace makes the parser report syntax errors, but it
    # recovers and the route survives.
    body = (
        "fun Application.module() {\n"                 # 1
        "    routing {\n"                               # 2
        '        get("' + "a" * 300 + '") {\n'          # 3
        "        }\n"                                   # 4
        "    }\n"                                       # 5
        "}\n"                                           # 6
        "}\n"                                           # 7 (one extra)
    )
    result = _analyze("Cut.kt", body)
    assert result.module.parse_error == (
        "tree-sitter reported syntax errors; parsed partially; "
        "Ktor route path truncated to 256 characters (line 3)"
        "; Ktor routes without a path literal in this file were not checked"
    )


def test_ktor_routing_cut_note_appends_after_nesting_note():
    # Fix Q4, D5: the truncation note is appended after the nesting note.
    # The 65th `route` body is not read while its sibling verb's cut path is
    # still emitted and names the path-cap line.
    cut = "/" + "a" * 252 + "<…>"
    body = (
        "fun Application.module() {\n"                # 1
        "    routing {\n"                              # 2
        '    route("' + "a" * 300 + '") {\n'           # 3
        + '    route("d") {\n' * 63                    # 4-66
        + '    route("d") { get("/unread") { } }\n'    # 67
        + '    get("/x") { }\n'                        # 68
        + "    }\n" * 64                               # 69-132
        + "    }\n"                                    # 133
        "}\n"                                          # 134
    )
    result = _analyze("Deep.kt", body)
    assert result.module.parse_error == (
        "Ktor routing nested deeper than 64 levels was not read (line 67); "
        "Ktor route path truncated to 256 characters (line 68)"
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    assert discovery.nesting_cap_line == 67
    assert discovery.path_cap_line == 68
    assert [(r.line, r.path) for r in discovery.routes] == [(68, cut)]


def test_ktor_routing_cut_path_names_keep_visible_tokens():
    # Fix Q4, D4: a whole path keeps every `{...}` token; a cut path keeps
    # only the tokens that end within the kept 253 characters -- exactly the
    # tokens a reader can still see, and exactly what `_ktor_path_params`
    # turns into path parameters.
    def routes_with(arg: str):
        return _routes(
            "fun Application.module() {\n"
            "    routing {\n"
            "        get(" + arg + ") {\n"
            "        }\n"
            "    }\n"
            "}\n"
        )

    # a. the cut hides `{split}` mid-token: only `{keep}` stays visible.
    routes = routes_with('"/{keep}/' + "a" * 243 + '{split}/{hidden}"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{keep}/" + "a" * 243 + "{s<…>", ("{keep}",),
    )

    # b. a dynamic `$base` marker never yields a `{...}` token, visible or not.
    routes = routes_with('"' + "a" * 250 + '${base}/x"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 250 + "<b<…>", (),
    )

    # c. `{split}` ends at 254, past the 253 kept characters: dropped.
    routes = routes_with('"/{keep}/' + "a" * 239 + '{split}/yy"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{keep}/" + "a" * 239 + "{split<…>", ("{keep}",),
    )

    # d. `{split}` ends exactly at 253: kept.
    routes = routes_with('"/{keep}/' + "a" * 238 + '{split}/yyy"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{keep}/" + "a" * 238 + "{split}<…>", ("{keep}", "{split}"),
    )

    # e. `{ab}` ends past the cap, so the state itself drops it.
    routes = routes_with('"/{k}/' + "a" * 248 + '{ab}"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{k}/" + "a" * 248 + "<…>", ("{k}",),
    )

    # f. whole control: 256 characters keep every token and no cut line.
    body = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/{k}/' + "a" * 247 + '{ab}") {\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(body.encode("utf-8")).root_node, body)
    assert (discovery.routes[0].path, discovery.routes[0].path_names) == (
        "/{k}/" + "a" * 247 + "{ab}", ("{k}", "{ab}"),
    )
    assert discovery.path_cap_line is None

    # g-j: a dynamic marker occupies `<` + text + `>` in the joined text, so
    # a token after it sits two characters later than its source offset --
    # the buggy fold advanced `pos` by the source length and kept `{id}` on
    # every one of these paths.
    # g. D4's 1-based end of `{id}` is 254 (`/` + 242 a's + `<base>` (6) +
    # `/` = 250 characters before it), past the shown 253 -- the display
    # ends `…/{id<…>`, the closing brace is not visible, so it is dropped,
    # exactly like row c's `{split}` at the same offset.
    routes = routes_with('"/' + "a" * 242 + '${base}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 242 + "<base>/{id<…>", (),
    )

    # h. end 255: dropped.
    routes = routes_with('"/' + "a" * 243 + '${base}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 243 + "<base>/{i<…>", (),
    )

    # i. two markers: the offset counts both bracket pairs; `{id}` ends at
    # 254 again -- dropped, like g.
    routes = routes_with('"/' + "a" * 236 + '${base}/${ver}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 236 + "<base>/<ver>/{id<…>", (),
    )

    # j. end 256: the state keeps it (end <= 256) but the cut display
    # (end <= 253) drops it.
    routes = routes_with('"/' + "a" * 238 + '${base}/${ver}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 238 + "<base>/<ver>/{<…>", (),
    )

    # k. after one marker, `{id}` ends at exactly 253 (`/` + 241 + `<base>`(6)
    # + `/{id}`(5)): kept -- and its closing brace is character 253, the last
    # one shown, exactly like row d's `{split}`.
    routes = routes_with('"/' + "a" * 241 + '${base}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 241 + "<base>/{id}<…>", ("{id}",),
    )

    # l. after two markers: `/` + 235 + 6 + `/`(1) + `<ver>`(5) + `/{id}`(5)
    # = 253: kept, brace shown.
    routes = routes_with('"/' + "a" * 235 + '${base}/${ver}/{id}/zzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 235 + "<base>/<ver>/{id}<…>", ("{id}",),
    )

    # m. the two leading spaces are stripped and NOT counted: `/` + `{k}/`(4)
    # + 244 + `{ab}`(4) = 253: both kept.
    routes = routes_with('"  {k}/' + "a" * 244 + '{ab}/yyy"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{k}/" + "a" * 244 + "{ab}<…>", ("{k}", "{ab}"),
    )

    # n. same shape one character longer: `{ab}` ends at 254: dropped.
    routes = routes_with('"  {k}/' + "a" * 245 + '{ab}/yyy"')
    assert (routes[0].path, routes[0].path_names) == (
        "/{k}/" + "a" * 245 + "{ab<…>", ("{k}",),
    )

    # o. no leading slash at all (pins the `len(lead)` term): the exact path
    # is `/` + 248 a's + `/{id}/zzzzzz` (261 characters), `{id}` ends at 254
    # -- past the shown 253 -- so the display ends `…/{id<…>` and `{id}` is
    # dropped. Before rows o and p, `start = length` would pass every row.
    routes = routes_with('"' + "a" * 248 + '/{id}/zzzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 248 + "/{id<…>", (),
    )

    # p. same shape one character shorter: `/` + 247 + `/{id}` = 253, so
    # `{id}`'s closing brace is the last shown character: kept.
    routes = routes_with('"' + "a" * 247 + '/{id}/zzzzzzz"')
    assert (routes[0].path, routes[0].path_names) == (
        "/" + "a" * 247 + "/{id}<…>", ("{id}",),
    )

    # Row a through `analyze`: the visible token is the route's path parameter.
    body = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/{keep}/' + "a" * 243 + '{split}/{hidden}") {\n'
        "            call.parameters[\"keep\"]\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Names.kt", body)
    assert [
        (p.name, p.location) for p in result.entry_points[0].params
    ] == [("keep", "path")]


def test_ktor_routing_join_keeps_inner_whitespace():
    # Pre-existing behavior, pinned: the single-pass composition strips a
    # segment's ends only, so the inner space of `/a /` survives (`/a /b`);
    # the `join_route` fold would trim it, but Ktor does not trim segments.
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/a /") {
                    route("") {
                        get("/b") {
                        }
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/a /b")]


def test_ktor_routing_many_escapes_stay_linear():
    # Fix C3: `_ktor_append_literal` used to concatenate every
    # `escape_sequence`'s decoded text onto the growing previous piece, so a
    # literal of adjacent escapes was quadratic -- 50,000 escapes 0.06 s,
    # 100,000 0.41 s, 200,000 0.92 s, seconds at the 1 MB path cap. The
    # decoded escape text now joins the pending run (one join per run), and
    # the simple-template `$` detection stays node-based.
    assert kotlin.available()

    def run(n: int):
        body = (
            "fun Application.module() {\n"
            "    routing {\n"
            '        get("' + "\\$" * n + '") {\n'
            "        }\n"
            "    }\n"
            "}\n"
        )
        start = time.perf_counter()
        tree = kotlin._PARSER.parse(body.encode("utf-8"))
        result = kotlin._ktor_routes(tree.root_node, body)
        return time.perf_counter() - start, result

    # Compare scaling, not wall-clock: 4x the input must cost well under the
    # 16x a quadratic implementation would (linear is ~4x). Absolute limits
    # flake on slow CI runners.
    small = min(run(75_000)[0] for _ in range(3))
    elapsed, discovery = run(300_000)
    assert elapsed < small * 10, f"adjacent escapes not linear: {small:.2f}s -> {elapsed:.2f}s"
    assert [(r.method, r.path) for r in discovery.routes] == [
        ("GET", "/" + "$" * 252 + "<…>"),
    ]
    assert discovery.path_cap_line is not None


def test_ktor_routing_long_literal_prefix_stays_bounded():
    # Fix Q4: one composed state per builder body; each of the 5,000 verbs
    # extends it in O(1) and finalizes a 256-character cut copy, so time and
    # retained path text stay linear in the number of routes.
    import time

    body = (
        "fun Application.module() {\n"                            # 1
        "    routing {\n"                                          # 2
        '    route("' + "a" * 100_000 + '") {\n'                   # 3
        + '        get("/x") {\n        }\n' * 5_000               # 4-10003
        + "    }\n"                                                 # 10004
        + "    }\n"                                                 # 10005
        + "}\n"                                                     # 10006
    )
    start = time.monotonic()
    assert kotlin.available()
    tree = kotlin._PARSER.parse(body.encode("utf-8"))
    discovery = kotlin._ktor_routes(tree.root_node, body)
    elapsed = time.monotonic() - start
    assert elapsed < 6.0, f"long literal prefix too slow: {elapsed:.2f}s"
    routes = discovery.routes
    assert len(routes) == 5_000
    assert routes[0].line == 4
    assert routes[-1].line == 10_002
    assert {len(r.path) for r in routes} == {256}
    assert sum(len(r.path) for r in routes) == 1_280_000
    cut = "/" + "a" * 252 + "<…>"
    assert all(r.path == cut and r.path_names == () for r in routes)
    assert discovery.nesting_cap_line is None
    assert discovery.path_cap_line == 4


def test_ktor_routing_unbraced_control_bodies():
    # Fix F2: an unbraced control body is a direct child of the control node;
    # these routes were all lost before.
    routes = _routes('''
        fun Application.module() {
            routing {
                if (flag) get("/a") { } else get("/b") { }
                if (flag) { } else if (other) get("/z") { }
                for (x in xs) get(x) { }
                while (flag) get("/w") { }
                do get("/d") { } while (flag)
                if (flag) route("/p") { get("/q") { } }
                for (m in ms) method(m) { handle { } }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/a"), ("GET", "/b"), ("GET", "/z"), ("GET", "/<x>"),
        ("GET", "/w"), ("GET", "/d"), ("GET", "/p/q"), ("ANY", "/"),
    ]


def test_ktor_routing_conditions_are_not_statements():
    # Fix F2: conditions, iterables and `when_entry` conditions are never
    # statements; a call inside them yields no route.
    routes = _routes('''
        fun Application.module() {
            routing {
                when (x) { get("/y") -> 1 else -> 2 }
                if (get("/c") == null) { }
                for (x in get("/d")) { }
                while (get("/e") != null) { }
            }
        }
    ''')
    assert routes == []


def test_ktor_routing_chain_head_is_unwrapped():
    # Fix F3: a navigation chain is left-nested one link per node, so the
    # chain head is unwrapped repeatedly, not once.
    for links in (1, 2, 3):
        code = (
            "fun Application.module() {\n    routing {\n"
            + '        get("/x") { }' + ".a" * links + "\n"
            + "    }\n}\n"
        )
        routes = _routes(code)
        assert [(r.method, r.path) for r in routes] == [("GET", "/x")]
    routes = _routes('''
        fun Application.module() {
            routing {
                get("/x") { }.describe { parameters { query("q") { } } }.tag("t").also { get("/nope") { } }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/x")]
    routes = _routes('''
        fun Application.module() {
            routing {
                a.b.c.get("/q") { }
            }
        }
    ''')
    assert routes == []


def test_ktor_routing_join_matches_join_route():
    # Fix F5: the single-pass composition must equal folding the imported
    # `join_route` over every combination of segment texts (lengths 0-4).
    alphabet = ("", "/", "//", "a", "/a", "a/")
    combos = [
        combo
        for length in range(5)
        for combo in itertools.product(alphabet, repeat=length)
    ]
    assert len(combos) == sum(6**n for n in range(5)) == 1_555
    for combo in combos:
        segments = tuple(((text, False),) for text in combo)  # one segment per text
        expected = functools.reduce(join_route, combo, "") if combo else join_route("", "")
        assert kotlin._ktor_join_segments(segments) == expected, combo


def test_ktor_routing_join_drops_one_slash_per_segment():
    # The Q4 state's `trailing_slashes` must track the composed path's REAL
    # trailing run: a segment text that is nothing but slashes carries the
    # count the removal step left, or the next segment's drop-one is skipped
    # and a slash doubles. Measured: this shape composed `/a//x` before the
    # carry and `/a/x` by the `join_route` fold.
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/a//") {
                    route("/") {
                        route("") {
                            get("/x") {
                            }
                        }
                    }
                }
            }
        }
    ''')
    assert [(r.line, r.method, r.path) for r in routes] == [(6, "GET", "/a/x")]


def test_ktor_routing_deep_class_nesting_is_bounded():
    # Fix F6: each nesting level's owner prefix is bounded (PR 1's
    # `_member_qualname` cap), so 32,000 nested classes stay linear.
    import time

    depth = 32_000
    body = (
        "".join(f"class A{i} {{\n" for i in range(depth))
        + '    fun start() {\n        routing {\n            get("/x") {\n            }\n        }\n    }\n'
        + "}\n" * depth
    )
    start = time.monotonic()
    assert kotlin.available()
    tree = kotlin._PARSER.parse(body.encode("utf-8"))
    discovery = kotlin._ktor_routes(tree.root_node, body)
    elapsed = time.monotonic() - start
    assert elapsed < 8.0, f"deep class nesting too slow: {elapsed:.2f}s"
    assert len(discovery.routes) == 1
    owner = discovery.routes[0].owner
    assert owner.endswith(".start")
    assert len(owner) < 1200

    # Deterministic count pin (fix round 1c, T1): the root search calls
    # `_member_qualname` once per nested type level for the bounded prefix,
    # plus once for the function -- at least `depth` calls. The pre-fix code
    # built the prefix with `+` and called it once in total.
    counts = {"n": 0}
    original = kotlin._member_qualname

    def counting(prefix: str, name: str) -> str:
        counts["n"] += 1
        return original(prefix, name)

    kotlin._member_qualname = counting
    try:
        kotlin._ktor_routes(tree.root_node, body)
    finally:
        kotlin._member_qualname = original
    assert counts["n"] >= 32_000, counts["n"]


def test_ktor_routing_template_name_is_capped():
    # Fix S1: a simple `$name` template's name is capped like every marker.
    routes = _routes(f'''
        fun Application.module() {{
            routing {{
                get({'"$' + "a" * 500 + '"'}) {{
                }}
            }}
        }}
    ''')
    assert routes[0].path == "/<" + "a" * 120 + "…>"


def test_ktor_routing_selector_is_restored_at_the_sibling_boundary():
    # Fix round 1c, T2: the selector a builder opened must not leak into its
    # siblings -- the leave sentinel restores it when the body ends.
    routes = _routes('''
        fun Application.module() {
            routing {
                route("/a", HttpMethod.Get) {
                    handle {
                    }
                }
                method(HttpMethod.Post) {
                    handle {
                    }
                }
                handle {
                }
                route("/b") {
                    method(HttpMethod.Put) {
                        handle {
                        }
                    }
                    handle {
                    }
                }
                route("/c", CUSTOM) {
                    handle {
                    }
                }
                handle {
                }
                route("/d", HttpMethod.Get) {
                    method(HttpMethod.Post) {
                        handle {
                        }
                    }
                    handle {
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/a"), ("POST", "/"), ("ANY", "/"), ("PUT", "/b"),
        ("ANY", "/b"), ("ANY", "/c"), ("ANY", "/"),
        # Fix round 1d, D1, reworded 1e E1: the `handle` after
        # `method(Post)` takes the enclosing `route` selector again (GET),
        # not a reset to ANY -- the mutant `selector = frame[2]` ->
        # `selector = None` would give ("ANY", "/d").
        ("POST", "/d"), ("GET", "/d"),
    ]


def test_ktor_routing_owner_prefers_the_function():
    # Fix S3 (ruling J): an enclosing function wins over a property.
    routes = _routes('''
        fun main() {
            val s = embeddedServer(Netty) {
                routing {
                    get("/x") { }
                }
            }
        }
    ''')
    assert [r.owner for r in routes] == ["main"]


def test_ktor_routing_builders_selectors_and_named_argument():
    # Fix S5: untested behaviors pinned -- `authenticate` bodies, named
    # arguments, try/catch/finally bodies, a verb's own method inside a
    # selected `route`, and selector inheritance through a selector-less
    # `route`.
    routes = _routes('''
        fun Application.module() {
            routing {
                authenticate {
                    get("/auth") { }
                }
                get(path = "/named") { }
                get(path = /* c */ "/x") { }
                get(path /* c */ = "/x") { }
                try {
                    get("/t") { }
                } catch (e: Exception) {
                    get("/c") { }
                } finally {
                    get("/f") { }
                }
                route("/x", HttpMethod.Post) {
                    get { }
                }
                route("/a", HttpMethod.Get) {
                    route("/b") {
                        handle { }
                    }
                }
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [
        ("GET", "/auth"), ("GET", "/named"), ("GET", "/x"), ("GET", "/x"),
        ("GET", "/t"), ("GET", "/c"), ("GET", "/f"), ("GET", "/x"),
        ("GET", "/a/b"),
    ]


def test_ktor_auth_markers_follow_the_builder_subtree():
    # Task 3 (ruling R): `authenticate` adds `ktor.authenticate` unless one
    # of its labeled arguments says "optional", which adds
    # `ktor.authenticate_optional`; the markers follow the builder subtree in
    # first-seen order and end with the builder body (a sibling after the
    # block is unauthenticated again). A handler-local `call.authenticate`
    # is never a builder and changes nothing.
    REQ = ("ktor.authenticate",)
    OPT = ("ktor.authenticate_optional",)
    cases = [
        ('authenticate { get("/a") { } }', [("GET", "/a", REQ)]),
        ('authenticate("auth-basic") { get("/a") { } }', [("GET", "/a", REQ)]),
        ('authenticate("a", "b") { get("/ab") { } }', [("GET", "/ab", REQ)]),
        ('authenticate(optional = true) { get("/o") { } }', [("GET", "/o", OPT)]),
        ('authenticate("x", optional = true) { get("/o") { } }', [("GET", "/o", OPT)]),
        (
            'authenticate(strategy = AuthenticationStrategy.Optional) { get("/o") { } }',
            [("GET", "/o", OPT)],
        ),
        (
            'authenticate("x", strategy = AuthenticationStrategy.Optional) { get("/o") { } }',
            [("GET", "/o", OPT)],
        ),
        (
            'authenticate(strategy = AuthenticationStrategy.Required) { get("/rq") { } }',
            [("GET", "/rq", REQ)],
        ),
        (
            'authenticate { authenticate(optional = true) { get("/io") { } } }',
            [("GET", "/io", REQ + OPT)],
        ),
        (
            'authenticate(optional = true) { authenticate { get("/oi") { } } }',
            [("GET", "/oi", OPT + REQ)],
        ),
        (
            'authenticate { get("/in") { } }\nget("/out") { }',
            [("GET", "/in", REQ), ("GET", "/out", ())],
        ),
        (
            'authenticate { get("/in") { } }\nroute("/r") { get("/r2") { } }',
            [("GET", "/in", REQ), ("GET", "/r/r2", ())],
        ),
        ('authenticate { route("/p") { handle { } } }', [("ANY", "/p", REQ)]),
        (
            'authenticate { route("/p", HttpMethod.Post) { handle { } } }',
            [("POST", "/p", REQ)],
        ),
        ('get("/x") { call.authenticate { } }', [("GET", "/x", ())]),
        ('authenticate("x", build = { get("/n") { } })', [("GET", "/n", REQ)]),
        ('authenticate(optional = false) { get("/f") { } }', [("GET", "/f", REQ)]),
        (
            'authenticate(strategy = AuthenticationStrategy.FirstSuccessful) { get("/fs") { } }',
            [("GET", "/fs", REQ)],
        ),
        (
            'authenticate { authenticate { get("/nested") { } } }',
            [("GET", "/nested", REQ)],
        ),
        ('authenticate { get { } }', [("GET", "/", REQ)]),
        ('authenticate { get("/r", ::handler) }', [("GET", "/r", REQ)]),
        (
            'authenticate { get("/a") { } }\nget("/b") { }\n'
            'authenticate(optional = true) { get("/c") { } }',
            [("GET", "/a", REQ), ("GET", "/b", ()), ("GET", "/c", OPT)],
        ),
        (
            'if (flag) { authenticate { get("/a") { } } }\nget("/b") { }',
            [("GET", "/a", REQ), ("GET", "/b", ())],
        ),
        (
            'for (x in list) { authenticate(optional = true) { get("/a") { } } }\nget("/b") { }',
            [("GET", "/a", OPT), ("GET", "/b", ())],
        ),
        ('authenticate("x", build = ({ get("/w") { } }))', [("GET", "/w", REQ)]),
        (
            'authenticate { get("/g") { }\n'
            'route("/h", HttpMethod.Put) { handle(handler = { a.one() }) } }',
            [("GET", "/g", REQ), ("PUT", "/h", REQ)],
        ),
        ('authenticate { }', []),
    ]
    for body, expected in cases:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {body}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == expected, body


def test_ktor_auth_unread_values_are_optional():
    # Ruling R: a value the analyzer cannot read means optional -- a route
    # must never be reported as authenticated on an unread value. Comments
    # in the argument read clean (`_receiver_text`, ruling M); a provider
    # string keeps its quotes, so a name that merely looks like the enum
    # stays required.
    optional = [
        'authenticate(optional = flag) { get("/u") { } }',
        'authenticate(optional = !flag) { get("/u") { } }',
        'authenticate(strategy = strategy) { get("/u") { } }',
        'authenticate(strategy = AuthenticationStrategy.Unknown) { get("/u") { } }',
        'authenticate(optional /* c */ = true) { get("/u") { } }',
        'authenticate(strategy = AuthenticationStrategy./* c */Optional) { get("/u") { } }',
    ]
    for shape in optional:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {shape}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == [
            ("GET", "/u", ("ktor.authenticate_optional",))
        ], shape
    required = [
        'authenticate("AuthenticationStrategy.Optional") { get("/u") { } }',
        'authenticate(strategy = AuthenticationStrategy.Required) { get("/u") { } }',
        # Pins: only the `/* c */FirstSuccessful` row separates a
        # comment-stripped read (`_receiver_text`) from a raw one -- reading
        # it raw would turn it optional; the two `false` rows pin that the
        # text comes from the argument's expression, not from the whole
        # argument.
        'authenticate(strategy = AuthenticationStrategy./* c */FirstSuccessful) { get("/u") { } }',
        'authenticate(optional /* c */ = false) { get("/u") { } }',
        'authenticate(optional = /* c */ false) { get("/u") { } }',
    ]
    for shape in required:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {shape}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == [
            ("GET", "/u", ("ktor.authenticate",))
        ], shape


def test_ktor_auth_damaged_label_is_optional():
    # Ruling R′: damaged source can drop a label -- the argument then reads
    # unlabeled with the label as its whole text (`optional =` with the
    # expression lost, also behind a comment). A label whose expression the
    # parser lost means optional; a provider string merely named `optional`
    # keeps its quotes and stays required.
    cases = [
        ('authenticate(optional =) { get("/u") { } }', ("ktor.authenticate_optional",)),
        (
            'authenticate(optional =, "x") { get("/u") { } }',
            ("ktor.authenticate_optional",),
        ),
        (
            'authenticate(optional /* c */ =) { get("/u") { } }',
            ("ktor.authenticate_optional",),
        ),
        ('authenticate(strategy =) { get("/u") { } }', ("ktor.authenticate_optional",)),
        ('authenticate("optional") { get("/u") { } }', ("ktor.authenticate",)),
    ]
    for shape, expected in cases:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {shape}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == [
            ("GET", "/u", expected)
        ], shape


def test_ktor_auth_lost_equals_sign_is_optional():
    # Ruling R″: a labeled `optional` or `strategy` argument is optional
    # unless its value's text is one of the exact literals; ruling R′ reads
    # a lost-`=` argument the same way when it is exactly the bare
    # `optional` or `strategy` identifier (backticks stripped, ruling M
    # extended), and a lambda value is included (the source cannot compile;
    # the marker is still the safe one). Unreadable-but-required spellings
    # stay required.
    optional = [
        'authenticate(strategy AuthenticationStrategy.Optional) { get("/u") { } }',
        'authenticate(strategy AuthenticationStrategy.FirstSuccessful) { get("/u") { } }',
        'authenticate(optional false) { get("/u") { } }',
        'authenticate(optional = { true }) { get("/u") { } }',
        'authenticate(strategy = { AuthenticationStrategy.Optional }) { get("/u") { } }',
        'authenticate(optional /* c */) { get("/u") { } }',
        'authenticate(strategy/* c */ AuthenticationStrategy.Optional) { get("/u") { } }',
        'authenticate(strategy/* c */ AuthenticationStrategy.FirstSuccessful) { get("/u") { } }',
        # Ruling S: a damaged argument list is optional outright, fail-safe.
        # `has_error` covers the whole `value_arguments` subtree, so a parse
        # error anywhere inside it -- including inside a named `build`
        # lambda body -- also makes the marker optional (conservative side
        # effect, parse-error files only).
        'authenticate("a",, optional = false) { get("/u") { } }',
        # Ruling M extended: a backtick never decides a shape -- the label is
        # read with its backticks stripped, so a backticked bare `optional`
        # provider reads optional too.
        'authenticate(`optional` = true) { get("/u") { } }',
        'authenticate(`strategy` = AuthenticationStrategy.Optional) { get("/u") { } }',
        'authenticate(`optional`) { get("/u") { } }',
    ]
    for shape in optional:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {shape}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == [
            ("GET", "/u", ("ktor.authenticate_optional",))
        ], shape
    required = [
        'authenticate("optional") { get("/u") { } }',
        'authenticate("strategy x") { get("/u") { } }',
        'authenticate(build = { get("/u") { } })',
        'authenticate("a", "b", build = { get("/u") { } })',
        'authenticate(configurations = arrayOf("a"), optional = false) { get("/u") { } }',
        # Ruling R′: a valid compound provider expression is unlabeled and
        # its whole text is not exactly the bare `optional` identifier
        # (comment inside or not, backticked head or not, ruling M
        # extended), so it reads required (accurate).
        'authenticate(optional/* c */ + "-v2") { get("/u") { } }',
        'authenticate(optional + "-v2") { get("/u") { } }',
        'authenticate(optional /* c */ + "-v2") { get("/u") { } }',
        'authenticate(`optional` + "-v2") { get("/u") { } }',
        # Ruling M extended control: `optional = false` in backticks still
        # reads by the exact literal, required.
        'authenticate(`optional` = false) { get("/u") { } }',
    ]
    for shape in required:
        routes = _routes(
            f"fun Application.module() {{\n    routing {{\n        {shape}\n    }}\n}}\n"
        )
        assert [(r.method, r.path, r.middleware) for r in routes] == [
            ("GET", "/u", ("ktor.authenticate",))
        ], shape


# ---------------------------------------------------------------------------
# PR 2 Task 2: Ktor handler isolation (entries + synthetic functions). Every
# test drives the whole pipeline on files written to tmp_path, so the resolver,
# the call graph and the flows are exercised, not only the analyzer.
# ---------------------------------------------------------------------------


def test_ktor_handler_entries_and_isolated_effects(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.response.respondText
        import io.ktor.server.routing.get
        import io.ktor.server.routing.post

        fun Application.module() {
            val http = HttpClient(CIO)
            counter.increment()
            routing {
                get("/a") {
                    http.get("https://api.example.com/a")
                }
                post("/b") {
                    http.post("https://api.example.com/b")
                }
                get("/c") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [
        (e.kind, e.framework, e.name, e.method, e.path, e.handler, e.file, e.line, e.middleware)
        for e in analysis.entry_points
    ] == [
        ("http_route", "ktor", "GET /a", "GET", "/a", "Application.kt::<GET /a>", "Application.kt", 16, []),
        ("http_route", "ktor", "POST /b", "POST", "/b", "Application.kt::<POST /b>", "Application.kt", 19, []),
        ("http_route", "ktor", "GET /c", "GET", "/c", "Application.kt::<GET /c>", "Application.kt", 22, []),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    a = fns["<GET /a>"]
    assert (a.line, a.end_line, a.is_async, a.docstring, a.params) == (16, 18, True, "", [])
    assert a.calls == ["io.ktor.client.HttpClient.HttpClient.get"]
    assert a.call_sites == {"io.ktor.client.HttpClient.HttpClient.get": 17}
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in a.side_effects] == [
        ("http_out", "read", "http.get", 17, "https://api.example.com/a", "GET"),
    ]
    b = fns["<POST /b>"]
    assert (b.line, b.end_line, b.is_async) == (19, 21, True)
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in b.side_effects] == [
        ("http_out", "write", "http.post", 20, "https://api.example.com/b", "POST"),
    ]
    c = fns["<GET /c>"]
    assert (c.line, c.end_line, c.is_async, c.calls, c.side_effects) == (
        22, 24, True, ["call.respondText"], []
    )
    m = fns["module"]
    assert (m.is_async, m.side_effects) == (False, [])
    assert m.calls == [
        "counter.increment", "io.ktor.server.application.routing",
        "io.ktor.server.routing.get", "io.ktor.server.routing.post",
    ]
    assert {f.id: f.risk for f in analysis.flows} == {
        "get-a": "read_only", "post-b": "high_risk", "get-c": "read_only",
    }


def test_ktor_handler_capture_shadowing_and_handler_locals(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            val http = HttpClient(CIO)
            routing {
                get("/a") { http: String ->
                    http.get("nowhere")
                }
                get("/b") { c: ApplicationCall ->
                    http.get("https://api.example.com/b")
                }
                get("/c") {
                    val client = HttpClient(CIO)
                    client.get("https://api.example.com/c")
                }
                get("/d") {
                    client.get("https://api.example.com/d")
                }
            }
        }

        fun Application.other() {
            routing {
                get("/late") {
                    late.get("https://api.example.com/late")
                }
            }
            val late = HttpClient(CIO)
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 12),
        ("GET /b", "Application.kt::<GET /b>", 15),
        ("GET /c", "Application.kt::<GET /c>", 18),
        ("GET /d", "Application.kt::<GET /d>", 22),
        ("GET /late", "Application.kt::<GET /late>", 30),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /a>"].calls == ["app.String.String.get"]
    assert fns["<GET /a>"].side_effects == []
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /b>"].side_effects] == [
        ("http_out", "read", "http.get", 16, "https://api.example.com/b", "GET"),
    ]
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /c>"].side_effects] == [
        ("http_out", "read", "client.get", 20, "https://api.example.com/c", "GET"),
    ]
    assert fns["<GET /d>"].calls == ["client.get"]
    assert fns["<GET /d>"].side_effects == []
    assert fns["<GET /late>"].calls == ["late.get"]
    assert fns["<GET /late>"].side_effects == []
    assert fns["module"].side_effects == []
    assert fns["other"].side_effects == []


def test_ktor_handler_named_reference_delegates_to_the_exact_local_function(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import org.jetbrains.exposed.sql.Table
        import org.jetbrains.exposed.sql.selectAll

        object Orders : Table() {
        }

        class OrderService {
            fun cancel() {
                notifier.send("cancelled")
            }
        }

        fun Application.module() {
            routing {
                get("/a", ::listOrders)
                get("/b", ::OrderService.cancel)
                get("/c", ::missing)
                get("/d", ::OrderService.
                    cancel)
            }
        }

        fun listOrders() {
            Orders.selectAll()
        }
        ''')
    _write(tmp_path, "Helper.kt", '''\
        package app

        fun missing() {
            notifier.send("from helper")
        }

        fun listOrders() {
            notifier.send("namesake")
        }
        ''')
    analysis = run_analysis(tmp_path)
    app = _mod(analysis, "Application.kt")
    fns = {f.qualname: f for f in app.functions}
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 20),
        ("GET /b", "Application.kt::<GET /b>", 21),
        ("GET /c", "Application.kt::<GET /c>", 22),
        ("GET /d", "Application.kt::<GET /d>", 23),
    ]
    a = fns["<GET /a>"]
    assert (a.line, a.end_line, a.is_async, a.side_effects) == (28, 30, True, [])
    assert a.calls == ["Application.kt::listOrders"]
    assert a.call_sites == {"Application.kt::listOrders": 20}
    b = fns["<GET /b>"]
    assert (b.line, b.end_line, b.is_async, b.side_effects) == (13, 15, True, [])
    assert b.calls == ["Application.kt::OrderService.cancel"]
    assert b.call_sites == {"Application.kt::OrderService.cancel": 21}
    # Ruling V′: an unresolvable `::reference` registers no synthetic
    # Function at all -- only the entry point above.
    assert "<GET /c>" not in fns
    d = fns["<GET /d>"]
    assert (d.line, d.end_line, d.is_async) == (13, 15, True)
    assert d.calls == ["Application.kt::OrderService.cancel"]
    assert d.call_sites == {"Application.kt::OrderService.cancel": 23}
    assert [(e.kind, e.op, e.call, e.detail) for e in fns["listOrders"].side_effects] == [
        ("db", "read", "Orders.selectAll", "Orders"),
    ]
    assert [f.qualname for f in app.functions] == [
        "<GET /b>", "<GET /d>", "OrderService.cancel", "module", "<GET /a>", "listOrders",
    ]
    assert [(e.source, e.target) for e in analysis.graph.call_edges] == [
        ("Application.kt::<GET /a>", "Application.kt::listOrders"),
        ("Application.kt::<GET /b>", "Application.kt::OrderService.cancel"),
        ("Application.kt::<GET /d>", "Application.kt::OrderService.cancel"),
    ]
    flows = {f.id: f for f in analysis.flows}
    # Ruling V′: the unresolved handler takes the flow tracer's explicit
    # path -- no steps, no functions.
    assert flows["get-c"].steps == []
    assert flows["get-c"].functions == []
    assert flows["get-a"].functions == ["Application.kt::<GET /a>", "Application.kt::listOrders"]
    assert flows["get-b"].functions == ["Application.kt::<GET /b>", "Application.kt::OrderService.cancel"]
    assert flows["get-d"].functions == ["Application.kt::<GET /d>", "Application.kt::OrderService.cancel"]
    assert not any("Helper.kt" in fn for f in analysis.flows for fn in f.functions)


def test_ktor_handler_same_path_registrations_have_stable_suffixes(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.http.HttpMethod
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import io.ktor.server.routing.route

        fun Application.module() {
            routing {
                get("/x") {
                    a.one()
                }
                get("/x") {
                    a.two()
                }
                get("/x") {
                    a.three()
                }
                route("/y", HttpMethod.Get) {
                    handle {
                        a.four()
                    }
                }
                get("/y") {
                    a.five()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /x", "Application.kt::<GET /x>", 11),
        ("GET /x", "Application.kt::<GET /x> #2", 14),
        ("GET /x", "Application.kt::<GET /x> #3", 17),
        ("GET /y", "Application.kt::<GET /y>", 21),
        ("GET /y", "Application.kt::<GET /y> #2", 25),
    ]
    mod = _mod(analysis, "Application.kt")
    fns = {f.qualname: f for f in mod.functions}
    assert [
        fns[q].calls for q in ("<GET /x>", "<GET /x> #2", "<GET /x> #3", "<GET /y>", "<GET /y> #2")
    ] == [["a.one"], ["a.two"], ["a.three"], ["a.four"], ["a.five"]]
    assert [(f.id, f.handler) for f in analysis.flows] == [
        ("get-x", "Application.kt::<GET /x>"),
        ("get-x-2", "Application.kt::<GET /x> #2"),
        ("get-x-3", "Application.kt::<GET /x> #3"),
        ("get-y", "Application.kt::<GET /y>"),
        ("get-y-2", "Application.kt::<GET /y> #2"),
    ]
    assert [f.line for f in mod.functions] == [9, 11, 14, 17, 21, 25]
    assert [f.end_line for f in mod.functions] == [29, 13, 16, 19, 23, 27]


def test_ktor_handler_nested_builders_and_a_separate_file_root(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                route("/api") {
                    route("v1") {
                        get("/users") {
                            a.list()
                        }
                    }
                }
            }
            configureRouting()
        }
        ''')
    _write(tmp_path, "Routing.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.configureRouting() {
            routing {
                get("/health") {
                    b.check()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.file, e.line) for e in analysis.entry_points] == [
        ("GET /api/v1/users", "Application.kt::<GET /api/v1/users>", "Application.kt", 11),
        ("GET /health", "Routing.kt::<GET /health>", "Routing.kt", 9),
    ]
    assert [f.qualname for f in _mod(analysis, "Application.kt").functions] == [
        "module", "<GET /api/v1/users>",
    ]
    routing = _mod(analysis, "Routing.kt")
    configure = next(f for f in routing.functions if f.qualname == "configureRouting")
    assert configure.calls == ["io.ktor.server.application.routing", "io.ktor.server.routing.get"]
    assert configure.side_effects == []
    health = next(f for f in routing.functions if f.qualname == "<GET /health>")
    assert health.calls == ["b.check"]
    assert (health.line, health.end_line, health.is_async) == (9, 11, True)


def test_ktor_handler_any_query_and_dynamic_path_handlers_resolve(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.http.HttpMethod
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import io.ktor.server.routing.method
        import io.ktor.server.routing.query
        import io.ktor.server.routing.route

        fun Application.module() {
            val m = HttpMethod.Post
            routing {
                route("/status/{code}") {
                    method(m) {
                        handle {
                            a.status()
                        }
                    }
                }
                query("/search") {
                    a.search()
                }
                get(makePath()) {
                    a.dynamic()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.method, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /<makePath()>", "GET", "Application.kt::<GET /<makePath()>>", 24),
        ("QUERY /search", "QUERY", "Application.kt::<QUERY /search>", 21),
        ("ANY /status/{code}", "ANY", "Application.kt::<ANY /status/{code}>", 16),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [
        fns[q].calls for q in ("<ANY /status/{code}>", "<QUERY /search>", "<GET /<makePath()>>")
    ] == [["a.status"], ["a.search"], ["a.dynamic"]]
    assert all(
        fns[q].is_async for q in ("<ANY /status/{code}>", "<QUERY /search>", "<GET /<makePath()>>")
    )
    assert [(f.id, f.steps[0].function) for f in analysis.flows] == [
        ("get-makepath", "Application.kt::<GET /<makePath()>>"),
        ("query-search", "Application.kt::<QUERY /search>"),
        ("any-status-code", "Application.kt::<ANY /status/{code}>"),
    ]
    assert all(f.reasons == [] for f in analysis.flows)


def test_ktor_handler_outside_a_function_body_and_without_a_callback(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.http.HttpMethod
        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.engine.embeddedServer
        import io.ktor.server.netty.Netty
        import io.ktor.server.response.respondText
        import io.ktor.server.routing.get
        import io.ktor.server.routing.route

        val server = embeddedServer(Netty, port = 8080) {
            routing {
                get("/health") {
                    call.respondText("ok")
                }
            }
        }

        class Boot {
            private val routes = routing {
                get("/boot") {
                    helper()
                }
            }

            fun helper() {
            }
        }

        fun Application.module() {
            routing {
                route("/h", HttpMethod.Get) {
                    handle(handlerRef)
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /boot", "Application.kt::<GET /boot>", 23),
        ("GET /h", "Application.kt::<GET /h>", 35),
        ("GET /health", "Application.kt::<GET /health>", 15),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    health = fns["<GET /health>"]
    assert (health.line, health.end_line, health.calls) == (15, 17, ["call.respondText"])
    assert fns["<GET /boot>"].calls == ["app.Boot.Boot.helper"]
    # Ruling V″: `handle(handlerRef)` is a function-typed variable -- no
    # callback the analyzer could read -- so no synthetic Function; the flow
    # takes the tracer's explicit unresolved path (no steps) instead.
    assert "<GET /h>" not in fns
    assert all(f.is_async for q, f in fns.items() if q.startswith("<"))
    assert ("Application.kt::<GET /boot>", "Application.kt::Boot.helper") in {
        (e.source, e.target) for e in analysis.graph.call_edges
    }
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [
        ("get-boot", 2), ("get-h", 0), ("get-health", 1),
    ]


def test_ktor_handler_name_is_capped(tmp_path):
    # Ruling U: the entry name is not subject to the 120-character qualname
    # cap (200 > 119), while paths past `_KTOR_DISPLAY_PATH_CAP` are cut --
    # pinned by the next test.
    long = "p" * 200
    code = (
        "fun Application.module() {\n    routing {\n"
        f'        get("/{long}") {{\n            a.one()\n        }}\n'
        f'        get("/{long}x") {{\n            a.two()\n        }}\n'
        "    }\n}\n"
    )
    (tmp_path / "Application.kt").write_text(code, encoding="utf-8")
    analysis = run_analysis(tmp_path)
    assert [e.name for e in analysis.entry_points] == [f"GET /{long}", f"GET /{long}x"]
    q1 = "<" + ("GET /" + long)[:119] + "…>"
    assert len(q1) == 122
    mod = _mod(analysis, "Application.kt")
    assert [f.qualname for f in mod.functions if f.qualname.startswith("<")] == [q1, q1 + " #2"]
    assert [e.handler for e in analysis.entry_points] == [
        "Application.kt::" + q1, "Application.kt::" + q1 + " #2",
    ]
    fns = {f.qualname: f for f in mod.functions}
    assert [fns[q].calls for q in (q1, q1 + " #2")] == [["a.one"], ["a.two"]]


def test_ktor_handler_cut_paths_keep_distinct_handlers(tmp_path):
    # Ruling U: paths past `_KTOR_DISPLAY_PATH_CAP` are cut, so two routes
    # differing only beyond the cap share one display name -- but identity
    # (the capped qualname's ` #2`) and effects stay per route.
    long = "p" * 500
    code = (
        "fun Application.module() {\n    routing {\n"
        f'        get("/{long}") {{\n            a.one()\n        }}\n'
        f'        get("/{long}x") {{\n            a.two()\n        }}\n'
        "    }\n}\n"
    )
    (tmp_path / "Application.kt").write_text(code, encoding="utf-8")
    analysis = run_analysis(tmp_path)
    assert [e.name for e in analysis.entry_points] == [
        "GET /" + "p" * 252 + "<…>", "GET /" + "p" * 252 + "<…>",
    ]
    mod = _mod(analysis, "Application.kt")
    assert mod.parse_error == (
        "Ktor route path truncated to 256 characters (line 3)"
    )
    q1 = "<" + ("GET /" + long)[:119] + "…>"
    assert [f.qualname for f in mod.functions if f.qualname.startswith("<")] == [
        q1, q1 + " #2",
    ]
    assert [e.handler for e in analysis.entry_points] == [
        "Application.kt::" + q1, "Application.kt::" + q1 + " #2",
    ]
    fns = {f.qualname: f for f in mod.functions}
    assert [fns[q].calls for q in (q1, q1 + " #2")] == [["a.one"], ["a.two"]]


def test_ktor_handler_many_locals_and_handlers_stay_bounded(tmp_path):
    n = 2_000
    code = (
        "package app\n\nimport io.ktor.server.application.routing\nimport io.ktor.server.routing.get\n\n"
        "fun start() {\n"
        + "".join(f"    val v{i} = f{i}()\n" for i in range(n))
        + "    routing {\n"
        + "".join(f'        get("/h{i}") {{\n            g{i}()\n        }}\n' for i in range(n))
        + "    }\n}\n"
    )
    (tmp_path / "Application.kt").write_text(code, encoding="utf-8")
    started = time.perf_counter()
    analysis = run_analysis(tmp_path)
    elapsed = time.perf_counter() - started
    assert elapsed < 10.0, f"run_analysis took {elapsed:.2f}s for {n} locals and {n} handlers"
    mod = _mod(analysis, "Application.kt")
    fns = {f.qualname: f for f in mod.functions}
    assert len(analysis.entry_points) == n
    assert [f.qualname for f in mod.functions] == ["start", *(f"<GET /h{i}>" for i in range(n))]
    assert fns["start"].calls == sorted(
        {*(f"f{i}" for i in range(n)), "io.ktor.server.application.routing", "io.ktor.server.routing.get"}
    )
    assert fns["start"].side_effects == []
    assert all(fns[f"<GET /h{i}>"].calls == [f"g{i}"] for i in range(n))


def test_ktor_auth_pipeline_reports_authenticated(tmp_path):
    # Task 3 end to end: `_emit_ktor` copies the occurrence's middleware onto
    # the entry and the pipeline derives `authenticated` from it -- optional
    # only stays unauthenticated, required around optional is authenticated.
    _write(tmp_path, "Application.kt", '''
        package app

        import io.ktor.server.auth.AuthenticationStrategy
        import io.ktor.server.auth.authenticate
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                authenticate {
                    get("/in") { }
                    authenticate(optional = true) {
                        get("/io") { }
                    }
                }
                get("/out") { }
                authenticate(strategy = AuthenticationStrategy.Optional) {
                    get("/opt") { }
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.middleware) for e in analysis.entry_points] == [
        ("GET /in", ["ktor.authenticate"]),
        ("GET /io", ["ktor.authenticate", "ktor.authenticate_optional"]),
        ("GET /opt", ["ktor.authenticate_optional"]),
        ("GET /out", []),
    ]
    assert [(f.id, f.authenticated) for f in analysis.flows] == [
        ("get-in", True),
        ("get-io", True),
        ("get-opt", False),
        ("get-out", False),
    ]


def test_ktor_auth_optional_around_required_is_authenticated(tmp_path):
    # E-4 pin: an outer optional marker followed by an inner required one
    # leaves the entry authenticated -- the middleware list carries both, and
    # the flow's `authenticated` is True (only an optional-only route stays
    # unauthenticated).
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.auth.authenticate
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                authenticate(optional = true) {
                    authenticate {
                        get("/oi") { }
                    }
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.middleware) for e in analysis.entry_points] == [
        ("GET /oi", ["ktor.authenticate_optional", "ktor.authenticate"]),
    ]
    assert [(f.id, f.authenticated) for f in analysis.flows] == [("get-oi", True)]


# ---------------------------------------------------------------------------
# Fix round: Task 2 round 1 nits + Task 1 round 1g.
# ---------------------------------------------------------------------------


def test_ktor_routing_named_lambda_arguments():
    # Ruling N (G1): a lambda passed as a *named* argument is the call's
    # lambda when there is no trailing one -- for a routing root, a builder,
    # a verb and `handle` alike. Two or more lambda arguments give nothing
    # (ambiguous: do not guess).
    routes = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = { a.one() })
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/a")]
    assert routes[0].handler is not None
    assert routes[0].handler.type == "lambda_literal"
    assert routes[0].reference is None

    routes = _routes('''
        fun Application.module() {
            routing {
                route("/p", build = { get("/q") { } })
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/p/q")]

    routes = _routes('''
        fun Application.module() {
            routing {
                method(HttpMethod.Get, body = { handle { } })
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/")]

    routes = _routes('''
        fun Application.module() {
            routing {
                authenticate("x", build = { get("/s") { } })
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/s")]

    routes = _routes('''
        fun Application.module() {
            routing(build = { get("/r") { } })
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/r")]

    routes = _routes('''
        fun Application.module() {
            routing {
                get("/a", handler = { a.one() }, other = { b.two() })
            }
        }
    ''')
    assert [(r.method, r.path) for r in routes] == [("GET", "/a")]
    assert routes[0].handler is None and routes[0].reference is None


def test_ktor_handler_named_argument_callback(tmp_path):
    # G2: the skip-and-collect hooks match a registered span on a
    # `lambda_literal` too -- a named-argument handler has no
    # `annotated_lambda` node, so the effect must move out of `module` all
    # the same.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            val http = HttpClient(CIO)
            routing(build = {
                get("/a", handler = { http.post("https://api.example.com/a") })
            })
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 12),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    a = fns["<GET /a>"]
    assert (a.line, a.end_line, a.is_async) == (12, 12, True)
    assert a.calls == ["io.ktor.client.HttpClient.HttpClient.post"]
    assert a.call_sites == {"io.ktor.client.HttpClient.HttpClient.post": 12}
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in a.side_effects] == [
        ("http_out", "write", "http.post", 12, "https://api.example.com/a", "POST"),
    ]
    assert fns["module"].side_effects == []
    assert not any("HttpClient" in c for c in fns["module"].calls)


def test_ktor_handler_below_the_declaration_cap_is_still_collected(tmp_path):
    # X1: the N8 safety net -- a handler under the declaration nesting cap is
    # met by no walk and must still be collected (mutant coverage: removing
    # `_collect_unmet_ktor_handlers` leaves the synthetic empty).
    n = 65
    code = (
        "package app\n\nimport io.ktor.server.application.routing\nimport io.ktor.server.routing.get\n\n"
        + "".join(f"class C{i} {{\n" for i in range(n))
        + "    fun start() {\n        routing {\n            get(\"/deep\") {\n                deep.call()\n            }\n        }\n    }\n"
        + "}\n" * n
    )
    (tmp_path / "Deep.kt").write_text(code, encoding="utf-8")
    analysis = run_analysis(tmp_path)
    mod = _mod(analysis, "Deep.kt")
    assert mod.parse_error == "declarations nested deeper than 64 levels were not read (line 70)"
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /deep", "Deep.kt::<GET /deep>", 73),
    ]
    assert [f.qualname for f in mod.functions] == ["<GET /deep>"]
    deep = mod.functions[0]
    assert (deep.calls, deep.is_async) == (["deep.call"], True)
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [("get-deep", 1)]


def test_ktor_handler_neighbouring_lambda_stays_on_the_enclosing_function(tmp_path):
    # X2 (N10): a non-handler lambda chained next to a handler keeps its
    # content on the enclosing function.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/y") {
                    a.two()
                }.describe {
                    b.three()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /y>"].calls == ["a.two"]
    assert "b.three" in fns["module"].calls
    assert not any(c == "a.two" for c in fns["module"].calls)
    assert [(e.name, e.handler) for e in analysis.entry_points] == [
        ("GET /y", "Application.kt::<GET /y>"),
    ]


def test_ktor_handler_reference_to_an_overloaded_function_uses_the_merged_span(tmp_path):
    # X3: a reference target's span is the merged record's (first overload's
    # line, last overload's end line) -- what the resolver and the flow
    # tracer hold.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/a", ::handle)
            }
        }

        fun handle() {
            a.one()
        }

        fun handle(id: Int) {
            a.two()
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    a = fns["<GET /a>"]
    assert (a.line, a.end_line, a.is_async, a.side_effects) == (13, 19, True, [])
    assert a.calls == ["Application.kt::handle"]
    assert a.call_sites == {"Application.kt::handle": 9}
    assert fns["handle"].calls == ["a.one", "a.two"]
    assert [(e.source, e.target) for e in analysis.graph.call_edges] == [
        ("Application.kt::<GET /a>", "Application.kt::handle"),
    ]


def test_ktor_handler_wrapped_callback_is_isolated(tmp_path):
    # Ruling Q: a parenthesized named lambda argument is a lambda argument --
    # its body is collected as the handler, never on the enclosing function.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/a", handler = ({
                    a.one()
                }))
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 9),
    ]
    handler = fns["<GET /a>"]
    assert (handler.line, handler.end_line, handler.is_async) == (9, 11, True)
    assert handler.calls == ["a.one"]
    assert handler.call_sites == {"a.one": 10}
    assert not any(c == "a.one" for c in fns["module"].calls)
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [("get-a", 1)]


def test_ktor_handler_annotated_verb_callback_is_isolated(tmp_path):
    # Walk rule T (pipeline): a verb whose annotation stands on the same line
    # registers the route, the handler lambda is collected in isolation, and
    # the entry point's line is the verb's line.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                @OptIn(ExperimentalKtorApi::class) get("/a") {
                    a.one()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 9),
    ]
    handler = fns["<GET /a>"]
    assert (handler.line, handler.end_line, handler.is_async) == (9, 11, True)
    assert handler.calls == ["a.one"]
    assert handler.call_sites == {"a.one": 10}
    assert not any(c == "a.one" for c in fns["module"].calls)
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [("get-a", 1)]


def test_ktor_handler_labeled_callback_is_isolated(tmp_path):
    # Ruling Q′ (pipeline): a labeled named lambda argument is a lambda
    # argument -- its body is collected as the handler, never on the
    # enclosing function.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/a", handler = loop@{
                    a.one()
                })
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /a", "Application.kt::<GET /a>", 9),
    ]
    handler = fns["<GET /a>"]
    assert (handler.line, handler.end_line, handler.is_async) == (9, 11, True)
    assert handler.calls == ["a.one"]
    assert handler.call_sites == {"a.one": 10}
    assert not any(c == "a.one" for c in fns["module"].calls)
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [("get-a", 1)]


def test_ktor_handler_named_argument_callback_in_a_property_initializer_keeps_the_class_context(tmp_path):
    # Pin: a named-argument handler lambda inside a property initializer is
    # collected with the class context (`_walk_declarations`'s hook matches
    # `lambda_literal` too, not only `annotated_lambda`), so its calls keep
    # the class-qualified name and the flow tracer links them.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        class Boot {
            private val routes = routing(build = {
                get("/boot", handler = {
                    helper()
                })
            })

            fun helper() {
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /boot", "Application.kt::<GET /boot>", 8),
    ]
    handler = fns["<GET /boot>"]
    assert (handler.line, handler.end_line, handler.is_async) == (8, 10, True)
    assert (handler.calls, handler.call_sites) == (
        ["app.Boot.Boot.helper"],
        {"app.Boot.Boot.helper": 9},
    )
    assert [(f.id, len(f.steps)) for f in analysis.flows] == [("get-boot", 2)]


# ---------------------------------------------------------------------------
# PR 2 Task 4: extracted inputs and pinned downstream consistency.


def _params(analysis, name):
    """(name, location, required, type) of one entry point's params."""
    ep = next(e for e in analysis.entry_points if e.name == name)
    return [(p.name, p.location, p.required, p.type) for p in ep.params]


def _tool(analysis, path):
    return next(t for t in analysis.tools if t.path == path)


def test_ktor_inputs_path_parameters(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/orders/{id}") {
                    call.parameters["id"]
                }
                get("/opt/{id?}") {
                    call.respondText("ok")
                }
                get("/tail/{rest...}") {
                    call.respondText("ok")
                }
                get("/dup/{id}/x/{id}") {
                    call.respondText("ok")
                }
                get("/anon/{...}") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /orders/{id}") == [("id", "path", True, "String")]
    assert _params(analysis, "GET /opt/{id?}") == [("id", "path", False, "String")]
    assert _params(analysis, "GET /tail/{rest...}") == [("rest", "path", False, "List<String>")]
    assert _params(analysis, "GET /dup/{id}/x/{id}") == [("id", "path", True, "String")]
    assert _params(analysis, "GET /anon/{...}") == []
    # The synthetic Function carries the same list (pipeline
    # `_resolve_handlers` copies it onto the entry point).
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [(p.name, p.location, p.required, p.type) for p in fns["<GET /opt/{id?}>"].params] == [
        ("id", "path", False, "String"),
    ]


def test_ktor_inputs_query_header_cookie(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/p/{id}") {
                    call.parameters["id"]
                }
                get("/q") {
                    call.parameters["other"]
                }
                get("/g/{tags}") {
                    call.parameters.getAll("tags")
                }
                get("/g2") {
                    call.parameters.getAll("tags")
                }
                get("/g3") {
                    call.parameters.getAll(name = "tags")
                }
                get("/qq") {
                    call.request.queryParameters["q"]
                    call.request.queryParameters.getAll("tags")
                }
                get("/hh") {
                    call.request.headers["X-Id"]
                    this.call.request.headers.getAll("X-List")
                }
                get("/cc") {
                    call.request.cookies["session"]
                }
                get("/cc2") {
                    call.request.cookies["flavor", CookieEncoding.RAW]
                }
                get("/cm") {
                    call.parameters[/* c */ "cm"]
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    # The route's own `{id}` wins the `(name, location)` dedupe: the read is
    # classified as path (key in the route's path names) but first-wins keeps
    # the required route parameter.
    assert _params(analysis, "GET /p/{id}") == [("id", "path", True, "String")]
    assert _params(analysis, "GET /q") == [("other", "query", False, "String?")]
    assert _params(analysis, "GET /g/{tags}") == [("tags", "path", True, "String")]
    assert _params(analysis, "GET /g2") == [("tags", "query", False, "List<String>")]
    assert _params(analysis, "GET /g3") == [("tags", "query", False, "List<String>")]
    assert _params(analysis, "GET /qq") == [
        ("q", "query", False, "String?"), ("tags", "query", False, "List<String>"),
    ]
    assert _params(analysis, "GET /hh") == [
        ("X-Id", "header", False, "String?"), ("X-List", "header", False, "List<String>"),
    ]
    assert _params(analysis, "GET /cc") == [("session", "cookie", False, "String?")]
    # Only the first index argument is the key; a comment never decides it.
    assert _params(analysis, "GET /cc2") == [("flavor", "cookie", False, "String?")]
    assert _params(analysis, "GET /cm") == [("cm", "query", False, "String?")]


def test_ktor_inputs_receive_and_form_reads(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import io.ktor.server.routing.post

        fun Application.module() {
            routing {
                post("/order") {
                    call.receive<Order>()
                }
                post("/order2") {
                    call.receive<Order?>()
                }
                post("/orders") {
                    call.receive<List<Order?>>()
                }
                post("/maybe") {
                    call.receiveOrNull<Order>()
                }
                post("/out") {
                    call.receive<out Order?>()
                }
                post("/outc") {
                    call.receive<out /* c */ Order?>()
                }
                post("/arg") {
                    call.receive<Order>(typeInfo)
                }
                post("/argnull") {
                    call.receiveOrNull<Foo>(arg)
                }
                post("/form") {
                    call.receiveParameters()
                }
                post("/upload") {
                    call.receiveMultipart()
                }
                post("/upload2") {
                    call.receiveMultipart(formFieldLimit = 1024)
                }
                get("/recv") {
                    call.receive<Payload>()
                }
                post("/untyped") {
                    call.receive()
                }
                post("/untyped2") {
                    call.receiveOrNull()
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "POST /order") == [("body", "body", True, "Order")]
    assert _params(analysis, "POST /order2") == [("body", "body", False, "Order?")]
    # Only the top-level `?` makes it optional: `List<Order?>` stays required.
    assert _params(analysis, "POST /orders") == [("body", "body", True, "List<Order?>")]
    assert _params(analysis, "POST /maybe") == [("body", "body", False, "Order")]
    # A variance modifier (and any comment inside it) is skipped: the top
    # level type child is still the `nullable_type`.
    assert _params(analysis, "POST /out") == [("body", "body", False, "Order?")]
    assert _params(analysis, "POST /outc") == [("body", "body", False, "Order?")]
    # A non-nullable type argument with a value argument mis-parses as a
    # comparison; the callee recovery reads `Order` off the binary's right.
    assert _params(analysis, "POST /arg") == [("body", "body", True, "Order")]
    assert _params(analysis, "POST /argnull") == [("body", "body", False, "Foo")]
    assert _params(analysis, "POST /form") == [("form", "form", True, "Parameters")]
    assert _params(analysis, "POST /upload") == [("multipart", "form", True, "MultiPartData")]
    assert _params(analysis, "POST /upload2") == [("multipart", "form", True, "MultiPartData")]
    # `_locate_params` must not prune a Ktor GET body read.
    assert _params(analysis, "GET /recv") == [("body", "body", True, "Payload")]
    assert _params(analysis, "POST /untyped") == [("body", "body", True, None)]
    assert _params(analysis, "POST /untyped2") == [("body", "body", False, None)]


def test_ktor_inputs_ignore_dynamic_keys_and_unrelated_receivers(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/dyn") {
                    call.parameters[key]
                    call.parameters[key, "fallback"]
                    call.parameters["$x"]
                    call.parameters["a" + "b"]
                    call.parameters[""]
                    other.parameters["x"]
                    foo.call.parameters["x"]
                    call.request.headers[name]
                    call.parameters.getAll(key)
                    call.parameters.getAll("$t")
                    call.parameters.getAll("a" + "b")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /dyn") == []


def test_ktor_inputs_dedupe_repeated_reads(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/d") {
                    call.request.headers["X-Id"]
                    call.request.headers["X-Id"]
                    call.parameters["q"]
                    call.parameters["q"]
                    call.request.queryParameters["q"]
                    run { call.parameters["q"] }
                    forEach { call.request.headers["X-Id"] }
                    fun local() {
                        call.parameters["shadow"]
                    }
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    # Helper lambdas (`run { ... }`, `forEach { ... }`) stay in scope and
    # every `(name, location)` is emitted once (first wins); a nested local
    # function's reads are not the handler's and are not scanned.
    assert _params(analysis, "GET /d") == [
        ("X-Id", "header", False, "String?"), ("q", "query", False, "String?"),
    ]


def test_ktor_inputs_path_param_wins_name_collision(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/same/{id}") {
                    call.request.queryParameters["id"]
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /same/{id}") == [("id", "path", True, "String")]
    # The flat tool schema keeps the real path parameter cleanly: its
    # description and required flag survive, no query shadow.
    tool = _tool(analysis, "/same/{id}")
    assert tool.input_schema == {
        "type": "object",
        "properties": {"id": {"type": "string", "description": "URL path parameter"}},
        "additionalProperties": False,
        "required": ["id"],
    }


def test_ktor_inputs_reference_classified_per_route(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/ref/{id}", ::handler)
                get("/other", ::handler)
            }
        }

        fun handler() {
            call.parameters["id"]
            call.request.queryParameters["page"]
        }
        ''')
    analysis = run_analysis(tmp_path)
    # One shared `fun handler()`, classified by each route's own path names.
    assert _params(analysis, "GET /ref/{id}") == [
        ("id", "path", True, "String"), ("page", "query", False, "String?"),
    ]
    assert _params(analysis, "GET /other") == [
        ("id", "query", False, "String?"), ("page", "query", False, "String?"),
    ]
    # The named function keeps its own params untouched.
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["handler"].params == []


def test_ktor_placeholder_paths_dynamic_markers(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get(ORDERS) {
                    call.respondText("b")
                }
                get("/$base/orders/{id}/$version") {
                    call.parameters["id"]
                }
                get("/$base/opt/{id?}") {
                    call.respondText("m")
                }
                get("/ok/{id}") {
                    call.parameters["id"]
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /<ORDERS>") == []
    # The mixed template keeps its real `{id}` param.
    assert _params(analysis, "GET /<base>/orders/{id}/<version>") == [("id", "path", True, "String")]
    blocked = _tool(analysis, "/<ORDERS>")
    mixed = _tool(analysis, "/<base>/orders/{id}/<version>")
    for t in (blocked, mixed):
        assert t.include is False and t.exposable is False
        assert "route path could not be resolved; set the real path before exposing" in t.notes
    # A marker AND an optional parameter: both notes, marker stripped first.
    mixed_var = _tool(analysis, "/<base>/opt/{id?}")
    assert mixed_var.include is False and mixed_var.exposable is False
    assert "route path could not be resolved; set the real path before exposing" in mixed_var.notes
    assert "path contains optional or tailcard parameter; set a concrete path before exposing" in mixed_var.notes
    concrete = _tool(analysis, "/ok/{id}")
    assert concrete.include is True and concrete.exposable is True


def test_ktor_placeholder_paths_phantom_braces(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/" + m["{x}"]) {
                    call.respondText("p")
                }
                get("/" + m2["{x?}"]) {
                    call.respondText("q")
                }
                get("/ok") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    # Braces inside the dynamic marker invent no path parameter -- neither in
    # the analyzer nor in pipeline `_locate_params`'s `{x}` regex. The
    # concatenation renders as one marker covering the whole expression.
    ep = next(e for e in analysis.entry_points if 'm["{x}"]' in e.path)
    assert ep.path == '/<"/" + m["{x}"]>'
    assert ep.params == []
    tool = next(t for t in analysis.tools if 'm["{x}"]' in t.path)
    assert tool.include is False and tool.exposable is False
    assert "route path could not be resolved; set the real path before exposing" in tool.notes
    assert _tool(analysis, "/ok").exposable is True
    # A marker holding optional-looking braces is a placeholder problem, not
    # a path parameter: no param, and ONLY the placeholder note.
    ep2 = next(e for e in analysis.entry_points if 'm2["{x?}"]' in e.path)
    assert ep2.params == []
    tool2 = next(t for t in analysis.tools if 'm2["{x?}"]' in t.path)
    assert tool2.include is False and tool2.exposable is False
    assert "route path could not be resolved; set the real path before exposing" in tool2.notes
    assert not any("optional or tailcard" in note for note in tool2.notes)


def test_ktor_placeholder_paths_generate_refuses_non_concrete(tmp_path):
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/blocked/$ORDERS") {
                    call.respondText("b")
                }
                get("/opt/{id?}") {
                    call.parameters["id"]
                }
                get("/tail/{rest...}") {
                    call.respondText("t")
                }
                get("/conc/{id}") {
                    call.parameters["id"]
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /opt/{id?}") == [("id", "path", False, "String")]
    assert _params(analysis, "GET /tail/{rest...}") == [("rest", "path", False, "List<String>")]
    # [D Q2]: propose_tools drives the notes itself, matching analysis.tools.
    tools = {t.path: t for t in propose_tools(analysis)}
    opt, tail = tools["/opt/{id?}"], tools["/tail/{rest...}"]
    conc, blocked = tools["/conc/{id}"], tools["/blocked/<ORDERS>"]
    for t in (opt, tail, blocked):
        assert t.include is False and t.exposable is False
    assert "path contains optional or tailcard parameter; set a concrete path before exposing" in opt.notes
    assert "path contains optional or tailcard parameter; set a concrete path before exposing" in tail.notes
    assert all(
        "method GET isn't concrete" not in note
        for note in opt.notes + tail.notes
    )
    assert conc.exposable is True

    # Even explicit selection can't wire a non-concrete path.
    result = build_config(
        analysis,
        selections={blocked.name: True, opt.name: True, tail.name: True, conc.name: True},
        base_url="https://staging.example.com",
    )
    assert [t.name for t in result.selected] == [conc.name]
    skipped = "\n".join(result.skipped)
    for name in (blocked.name, opt.name, tail.name):
        assert name in skipped
    assert "path contains optional or tailcard parameter" in skipped
    endpoint = result.config["adapters"][0]["config"]["endpoints"][0]
    assert endpoint["path"] == "/conc/{id}"
    assert endpoint["params"] == [{"name": "id", "location": "path", "type": "string", "required": True}]


def test_ktor_placeholder_paths_cut_path_is_not_exposable(tmp_path):
    # Fix Q4: the `<…>` tail of a cut display path contains `<`, so the
    # existing placeholder rule makes it non-includable and non-exposable --
    # exactly like a dynamic marker -- while a whole concrete route next to
    # it is unaffected.
    body = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("' + "a" * 256 + '") { call.respondText("b") }\n'
        '        get("/whole/{id}") { call.parameters["id"] }\n'
        "    }\n"
        "}\n"
    )
    _write(tmp_path, "Application.kt", body)
    analysis = run_analysis(tmp_path)
    cut = _tool(analysis, "/" + "a" * 252 + "<…>")
    assert cut.include is False and cut.exposable is False
    assert "route path could not be resolved; set the real path before exposing" in cut.notes
    assert _params(analysis, "GET /whole/{id}") == [("id", "path", True, "String")]
    whole = _tool(analysis, "/whole/{id}")
    assert whole.include is True and whole.exposable is True

    result = build_config(
        analysis,
        selections={cut.name: True, whole.name: True},
        base_url="https://staging.example.com",
    )
    assert [t.name for t in result.selected] == [whole.name]
    assert cut.name in "\n".join(result.skipped)
    assert result.config["adapters"][0]["config"]["endpoints"][0]["path"] == "/whole/{id}"


def test_ktor_placeholder_paths_spring_regex_constraint_stays_exposable(tmp_path):
    # Non-Ktor control: a Spring regex constraint (`{id:\d+?}`) is a concrete
    # path -- the `:` keeps the optional/tailcard check away, and the
    # pipeline's `{x}` regex invents no phantom param from it either.
    _write(tmp_path, "ItemsController.kt", '''\
        package app

        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class ItemsController {
            @GetMapping("/items/{id:\\d+?}")
            fun item() {
            }
        }
    ''')
    analysis = run_analysis(tmp_path)
    entry = next(e for e in analysis.entry_points if e.kind == "http_route")
    assert entry.path == "/items/{id:\\d+?}"
    assert entry.params == []
    tool = analysis.tools[0]
    assert tool.path == "/items/{id:\\d+?}"
    assert tool.include is True and tool.exposable is True
    assert not any("optional or tailcard" in note for note in tool.notes)
    assert not any("isn't concrete" in note for note in tool.notes)
    assert not any("route path could not be resolved" in note for note in tool.notes)


_ODD_KTOR_ROUTES = '''\
    package app

    import io.ktor.server.application.Application
    import io.ktor.server.application.call
    import io.ktor.server.application.routing
    import io.ktor.server.routing.get

    fun Application.module() {
        routing {
            get("/items/{a}b?}") {
                call.respondText("a")
            }
            get("/files/{a}b...}") {
                call.respondText("b")
            }
            get("/items/{id:?}") {
                call.parameters["id"]
            }
            get("/items/{rest:...}") {
                call.parameters["rest"]
            }
            get("/items/{id:\\d+?}") {
                call.parameters["id"]
            }
        }
    }
    '''

_ODD_KTOR_PATHS = (
    "/items/{a}b?}",
    "/files/{a}b...}",
    "/items/{id:?}",
    "/items/{rest:...}",
    "/items/{id:\\d+?}",
)


def test_ktor_placeholder_paths_odd_shapes_are_not_exposable(tmp_path):
    # Fix round 1: a signature holding `}` or `:` (`{a}b?}`, `{id:?}`,
    # `{rest:...}`, `{id:\d+?}`) is still optional or tailcard in Ktor --
    # PathSegmentSelectorBuilder.parseParameter takes the signature from the
    # FIRST `{` to the LAST `}` -- but `_NON_CONCRETE_PARAM_RE` cannot see
    # it, so these slipped out exposable.
    _write(tmp_path, "Application.kt", _ODD_KTOR_ROUTES)
    analysis = run_analysis(tmp_path)
    for path in _ODD_KTOR_PATHS:
        tool = _tool(analysis, path)
        assert tool.exposable is False, (path, tool.notes)
        assert tool.include is False
        assert "path contains optional or tailcard parameter; set a concrete path before exposing" in tool.notes


def test_ktor_placeholder_paths_generate_refuses_odd_shapes(tmp_path):
    # Fix round 1: even explicit selection can't wire an odd-signature
    # optional/tailcard path; `generate` refuses through the same
    # exposable=False the odd-shape test pins.
    _write(tmp_path, "Application.kt", _ODD_KTOR_ROUTES)
    analysis = run_analysis(tmp_path)
    tools = {t.path: t for t in analysis.tools}
    assert set(tools) == set(_ODD_KTOR_PATHS)
    # Nothing selectable, so `generate` refuses outright, naming every tool
    # with the same reason `_select` records in `skipped`.
    with pytest.raises(GenerateError) as err:
        build_config(
            analysis,
            selections={t.name: True for t in tools.values()},
            base_url="https://staging.example.com",
        )
    for path in _ODD_KTOR_PATHS:
        assert f"{tools[path].name}: path contains optional or tailcard parameter; set a concrete path before exposing" in str(err.value)


# ---------------------------------------------------------------------------
# Checkpoint A gate fix round (findings F1-F8, rulings V-V′, W, X, Y, Z).
# ---------------------------------------------------------------------------


def test_ktor_routing_comment_before_if_condition_is_not_a_statement():
    # Fix F1: comment nodes are dropped from a control node's children before
    # any indexing -- a comment ahead of an `if` condition is never a body
    # child, so the condition itself must not be read as a route statement.
    text = textwrap.dedent('''\
        fun Application.module() {
            routing {
            if (/* c */ get("/condition")) {
                get("/body") {
                }
            }
            }
        }
        ''')
    assert kotlin.available()
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(text.encode("utf-8")).root_node, text)
    assert [(r.line, r.method, r.path) for r in discovery.routes] == [(4, "GET", "/body")]
    assert discovery.path_cap_line is None
    assert discovery.nesting_cap_line is None

    # Two shapes that were already right, pinned: a trailing comment after a
    # `while` body, and a comment inside the `if (` before the condition.
    text = textwrap.dedent('''\
        fun Application.module() {
            routing {
                while (c) {
                    get("/body") {
                    }
                } // t
            }
        }
        ''')
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(text.encode("utf-8")).root_node, text)
    assert [(r.line, r.method, r.path) for r in discovery.routes] == [(4, "GET", "/body")]

    text = textwrap.dedent('''\
        fun Application.module() {
            routing {
                if ( // c
                    c) {
                    get("/body") {
                    }
                }
            }
        }
        ''')
    discovery = kotlin._ktor_routes(kotlin._PARSER.parse(text.encode("utf-8")).root_node, text)
    assert [(r.line, r.method, r.path) for r in discovery.routes] == [(5, "GET", "/body")]


def test_ktor_handler_reference_to_a_local_function_is_unresolved(tmp_path):
    # Ruling V: a `::reference` whose simple name is declared as a local
    # function anywhere in the same file is unresolved -- PR 1 does not index
    # local functions, so it must not silently resolve to the top-level
    # namesake. Ruling V′: an unresolvable reference registers no synthetic
    # Function at all, so the flow has no steps and carries the tracer's
    # explicit reason, and the proposal carries the unresolved-handler note.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            fun h() {
                b.two()
                call.request.queryParameters["local"]
            }
            routing {
                get("/x", ::h)
            }
        }

        fun h() {
            a.one()
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    # Ruling V′: no synthetic Function for the shadowed reference -- its
    # query read leaks nowhere.
    assert "<GET /x>" not in fns
    # The top-level `h` keeps its own effects.
    assert fns["h"].calls == ["a.one"]
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )
    tool = next(t for t in propose_tools(analysis) if t.path == "/x")
    assert "handler not resolved; inputs may be incomplete" in tool.notes

    # Control: only a top-level `h` exists -- the reference resolves as
    # before (the existing handler tests pin the exact key).
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/x", ::h)
            }
        }

        fun h() {
            a.one()
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    calls = fns["<GET /x>"].calls
    assert len(calls) == 1 and calls[0].endswith("::h")

    # Ruling V, one scope more: a function declared inside a class `init { }`
    # block (`anonymous_initializer`) is a local name too -- `::h` must not
    # resolve to the top-level namesake ("anywhere in the file"). The
    # control row above (only a top-level `h`) must still resolve.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun h() {
            a.one()
        }

        class C {
            init {
                fun h() {
                    b.two()
                }
            }
        }

        fun Application.module() {
            routing {
                get("/y", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert "<GET /y>" not in fns
    assert fns["h"].calls == ["a.one"]

    # Fix C5, ruling V's scope rule: EVERYTHING below the file root that is
    # not a class body is a local scope -- including a lambda or control
    # body that is not inside a function. Ktor's route scripting
    # (`Routes.kts`) holds `run { fun h() { … }; routing { … } }` at the
    # file root, and `::h` inside that lambda names the lambda-local `h`,
    # not a top-level namesake.
    script = (
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n"
        "\n"
        "fun h() {\n"
        "    a.one()\n"
        "}\n"
        "\n"
        "run {\n"
        "    fun h() {\n"
        "        b.two()\n"
        "    }\n"
        "    routing {\n"
        '        get("/x", ::h)\n'
        "    }\n"
        "}\n"
    )
    for rel in ("Routes.kts", "Routes.kt"):  # tree-sitter reads `.kts` and `.kt` alike
        scripted = _analyze(rel, script)
        fns = {f.qualname: f for f in scripted.module.functions}
        assert "<GET /x>" not in fns, rel
        assert any(e.name == "GET /x" for e in scripted.entry_points), rel

    # Fix C8, ruling V extended (a): a member function of a class ENCLOSING
    # the routing root shadows the top-level namesake -- an unqualified
    # `::h` inside a member of `App` binds to `App.h` (the implicit
    # receiver's members outrank top-level functions).
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        class App {
            fun h() {
                b.two()
            }

            fun Application.module() {
                routing {
                    get("/x", ::h)
                }
            }
        }

        fun h() {
            a.one()
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    assert "<GET /x>" not in fns
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )

    # Fix C8, ruling V extended (b): an explicitly imported name outranks a
    # same-file declaration -- `import other.pkg.h` shadows the file's `h`.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import other.pkg.h

        fun h() {
            a.one()
        }

        fun Application.module() {
            routing {
                get("/x", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    assert "<GET /x>" not in fns
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )

    # ...but only an EXPLICIT import shadows: a star import (`import
    # other.pkg.*`) carries no simple name, so `::h` still resolves to the
    # file's `h`.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get
        import other.pkg.*

        fun h() {
            a.one()
        }

        fun Application.module() {
            routing {
                get("/x", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /x>"].calls == ["Application.kt::h"]

    # Precision control: a member namesake in a class that does NOT enclose
    # the routing root does not shadow -- `Other.h` is invisible to a
    # top-level module, and `::h` resolves to the top-level `h`.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        class Other {
            fun h() {
                b.two()
            }
        }

        fun h() {
            a.one()
        }

        fun Application.module() {
            routing {
                get("/x", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    calls = fns["<GET /x>"].calls
    assert len(calls) == 1 and calls[0].endswith("::h")

    # Fix C7, ruling V's nested-class reset, control direction: a class
    # declared INSIDE the module function does not make its members local
    # names -- `::h` still names the top-level `h` (the member is `Local.h`;
    # PR 1 does not collect classes declared inside function bodies, so the
    # delegation alone is pinned).
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun h() {
            a.one()
        }

        fun Application.module() {
            class Local {
                fun h() {
                    b.two()
                }
            }
            routing {
                get("/x", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /x>"].calls == ["Application.kt::h"]

    # Fix C10: the enclosing-class shadow is keyed by the class-like
    # declarations' BYTE SPANS, never by names (round 2's name key invented a
    # shadow from a same-named class elsewhere and missed one past
    # `_member_qualname`'s cut). Measured shape (a): `A.Inner` declares `h`,
    # the routing root sits in `B.Inner` -- a different class with the same
    # simple name -- so the top-level `h` is NOT shadowed.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun h() {
            a.one()
        }

        class A {
            class Inner {
                fun h() {
                    b.two()
                }
            }
        }

        class B {
            class Inner {
                fun Application.module() {
                    routing {
                        get("/x", ::h)
                    }
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /x>"].calls == ["Application.kt::h"]

    # Measured shape (b): the enclosing class's name is longer than
    # `_member_qualname`'s 1,024-character cap, so a name key no longer
    # matches -- the span key does, and `::h` in the `inner class B` names
    # the OUTER class's member (the implicit receiver), not the top-level
    # namesake.
    lines = [
        "package app",
        "",
        "import io.ktor.server.application.Application",
        "import io.ktor.server.application.call",
        "import io.ktor.server.application.routing",
        "import io.ktor.server.routing.get",
        "",
        "fun h() {",
        "    a.one()",
        "}",
        "",
        f"class {'L' * 1100} {{",
        "    fun h() {",
        "        b.two()",
        "    }",
        "",
        "    inner class B {",
        "        fun Application.module() {",
        "            routing {",
        '                get("/x", ::h)',
        "            }",
        "        }",
        "    }",
        "}",
    ]
    _write(tmp_path, "Application.kt", "\n".join(lines) + "\n")
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    assert "<GET /x>" not in fns
    assert fns["h"].calls == ["a.one"]
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )

    # Companion (the security review's shape): an unqualified `::h` inside
    # `App` names `App.Companion.h` -- the companion's members are in the
    # enclosing class's scope, so the route is shadowed even though only the
    # companion declares `h`.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun h() {
            a.one()
        }

        class App {
            companion object {
                fun h() {
                    b.two()
                }
            }

            fun Application.module() {
                routing {
                    get("/x", ::h)
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    assert "<GET /x>" not in fns
    assert fns["h"].calls == ["a.one"]
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )

    # A root INSIDE the companion sees the companion's own members too: the
    # companion's span is one of the enclosing spans, its bucket carries `h`.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun h() {
            a.one()
        }

        class C {
            companion object {
                fun h() {
                    b.two()
                }

                fun Application.module() {
                    routing {
                        get("/x", ::h)
                    }
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert _params(analysis, "GET /x") == []
    assert "<GET /x>" not in fns
    assert fns["h"].calls == ["a.one"]
    flows = {f.id: f for f in analysis.flows}
    assert flows["get-x"].steps == []
    assert any(
        r.text == "handler could not be resolved to a function in this repo"
        for r in flows["get-x"].reasons
    )

    # Control: only an UNRELATED class's companion declares `h` -- its span
    # encloses no route, so `::h` resolves to the top-level namesake.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        class Unrelated {
            companion object {
                fun h() {
                    b.two()
                }
            }
        }

        fun h() {
            a.one()
        }

        fun Application.module() {
            routing {
                get("/x", ::h)
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert fns["<GET /x>"].calls == ["Application.kt::h"]

    # Ruling V, the truncated chain: the root search records at most
    # `_MAX_NESTING_DEPTH` enclosing spans and marks a deeper nest with the
    # `_KTOR_CHAIN_TRUNCATED` sentinel -- such a chain leaves every
    # unqualified reference unresolved (PR 1 does not read declarations that
    # deep either, so the member can never be resolved to the right record;
    # the fail-closed answer is "unresolved", not the file-level namesake).
    def nested_chain(depth: int, with_member: bool) -> None:
        lines = [
            "package app",
            "",
            "import io.ktor.server.application.Application",
            "import io.ktor.server.application.routing",
            "import io.ktor.server.routing.get",
            "",
            "fun h() {",
            "    a.one()",
            "}",
        ]
        lines.extend(f"class C{i} {{" for i in range(depth))
        if with_member:
            lines.append("    fun h() {")
            lines.append("        b.two()")
            lines.append("    }")
            lines.append("")
        lines.append("    fun Application.module() {")
        lines.append("        routing {")
        lines.append('            get("/x", ::h)')
        lines.append("        }")
        lines.append("    }")
        lines.extend(["}"] * depth)
        # The rows above leave a resolving `Application.kt` in the directory;
        # only this row's file may hold `GET /x`.
        (tmp_path / "Application.kt").unlink(missing_ok=True)
        _write(tmp_path, "S.kt", "\n".join(lines) + "\n")

    def assert_unresolved(analysis) -> None:
        fns = {f.qualname: f for f in _mod(analysis, "S.kt").functions}
        assert _params(analysis, "GET /x") == []
        assert "<GET /x>" not in fns
        assert fns["h"].calls == ["a.one"]
        flows = {f.id: f for f in analysis.flows}
        assert flows["get-x"].steps == []
        assert any(
            r.text == "handler could not be resolved to a function in this repo"
            for r in flows["get-x"].reasons
        )

    # 65 nested classes, the member `h` in the innermost, the root there:
    # before the sentinel this resolved to the FILE-LEVEL `h` -- the
    # innermost class's span was dropped at the cap.
    nested_chain(65, True)
    assert_unresolved(run_analysis(tmp_path))

    # 65 nested classes, no member `h`: the sentinel is fail-closed even
    # though nothing in the recorded buckets shadows.
    nested_chain(65, False)
    assert_unresolved(run_analysis(tmp_path))

    # 64 nested classes, no member `h`: the whole chain still fits under the
    # cap, so `::h` resolves to the top-level `h` (control).
    nested_chain(64, False)
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "S.kt").functions}
    assert fns["<GET /x>"].calls == ["S.kt::h"]

    # 64 nested classes with the member `h` in the innermost: all spans fit,
    # so the member shadow fires -- the cap itself is not the reason here.
    nested_chain(64, True)
    assert_unresolved(run_analysis(tmp_path))


def test_ktor_handler_member_shadow_scales(tmp_path):
    # Fix C10's size product: under the name-keyed design every distinct
    # enclosing chain kept its own union of the outer class's whole member
    # set (members x nested routing classes). Span-keyed buckets make the
    # shadow check O(chain length) per reference: `Outer` with 200 members
    # and 200 nested routing classes stays fast, and every route still
    # resolves to the top-level `h` (none of the members is named `h`).
    lines = [
        "package app",
        "",
        "import io.ktor.server.application.Application",
        "import io.ktor.server.application.routing",
        "import io.ktor.server.routing.get",
        "",
        "fun h() {",
        "    a.one()",
        "}",
        "",
        "class Outer {",
    ]
    for i in range(200):
        lines.append("    fun m%d() {" % i)
        lines.append("        b.two()")
        lines.append("    }")
    for i in range(200):
        lines.append("")
        lines.append("    class C%d {" % i)
        lines.append("        fun Application.module%d() {" % i)
        lines.append("            routing {")
        lines.append('                get("/r%d", ::h)' % i)
        lines.append("            }")
        lines.append("        }")
        lines.append("    }")
    lines.append("}")
    (tmp_path / "Application.kt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    start = time.perf_counter()
    analysis = run_analysis(tmp_path)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert len(analysis.entry_points) == 200
    for i in range(200):
        assert fns[f"<GET /r{i}>"].calls == ["Application.kt::h"]


def test_ktor_handler_unread_handler_registers_no_function(tmp_path):
    # Ruling V″: the N4 stub follows V′ -- a verb with neither a callback nor
    # a resolvable reference (a function-typed variable, or no handler at
    # all) registers no Function, so the flow takes the tracer's explicit
    # unresolved path instead of silently reporting an unread handler.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.ApplicationCall
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        val handler: ApplicationCall.() -> Unit = {
            a.one()
        }

        fun Application.module() {
            routing {
                get("/v", handler)
                get("/nobody")
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert "<GET /v>" not in fns
    assert "<GET /nobody>" not in fns
    entries = {e.name: e for e in analysis.entry_points}
    assert set(entries) == {"GET /v", "GET /nobody"}
    assert entries["GET /v"].params == []
    assert entries["GET /nobody"].params == []
    flows = {f.id: f for f in analysis.flows}
    for fid in ("get-v", "get-nobody"):
        assert flows[fid].steps == []
        assert any(
            r.level == "info"
            and r.text == "handler could not be resolved to a function in this repo"
            for r in flows[fid].reasons
        )
    tools = {t.path: t for t in propose_tools(analysis)}
    assert "handler not resolved; inputs may be incomplete" in tools["/v"].notes
    assert "handler not resolved; inputs may be incomplete" in tools["/nobody"].notes


def test_ktor_inputs_overlong_receiver_chain_is_no_read():
    # Ruling X: a receiver chain whose span is longer than the 400 bytes
    # `_ktor_receiver_text` reads is never a tabled read -- the visible
    # prefix of a truncated chain must not read as its first link.
    gap = " " * 400
    body = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/gap") {\n'
        f'            call.parameters{gap}.other["q"]\n'
        "        }\n"
        '        get("/prefix") {\n'
        f'            call.request.queryParameters{gap}.other["late"]\n'
        "        }\n"
        '        get("/late") {\n'
        f'            call.parameters{gap}["late"]\n'
        "        }\n"
        '        get("/{id}") {\n'
        '            call.parameters ["id"]\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Application.kt", body)
    assert _params(result, "GET /gap") == []
    # The visible prefix `call.request.queryParameters` is a tabled receiver,
    # but the chain continues past the gap: never a read.
    assert _params(result, "GET /prefix") == []
    # Measured (differs from the task's expected `[]`): the whitespace here
    # sits *between* the navigation node and the index suffix -- tree-sitter
    # excludes it from the receiver node's span (measured span 15 bytes), so
    # the chain genuinely is `call.parameters` and this stays a real read.
    assert _params(result, "GET /late") == [("late", "query", False, "String?")]
    # Control: a normal spaced index on a concrete path parameter.
    assert _params(result, "GET /{id}") == [("id", "path", True, "String")]


def test_ktor_inputs_overlong_key_is_no_read():
    # Ruling X′: a literal input key longer than `_CALL_NAME_CAP` (120) is
    # not a read -- the same treatment as a dynamic key (no input listed, no
    # note). Nothing else bounds a key against the route count: 64 routes
    # sharing one 4,096-character key reached 262,528 bytes of param JSON.
    k120 = "k" * 120
    k121 = "k" * 121
    body = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        f'        get("/p120") {{ call.parameters["{k120}"] }}\n'
        f'        get("/p121") {{ call.parameters["{k121}"] }}\n'
        f'        get("/g120") {{ call.request.queryParameters.getAll("{k120}") }}\n'
        f'        get("/g121") {{ call.request.queryParameters.getAll("{k121}") }}\n'
        f'        get("/q120") {{ call.request.queryParameters["{k120}"] }}\n'
        f'        get("/q121") {{ call.request.queryParameters["{k121}"] }}\n'
        f'        get("/h120") {{ call.request.headers["{k120}"] }}\n'
        f'        get("/h121") {{ call.request.headers["{k121}"] }}\n'
        f'        get("/c120") {{ call.request.cookies["{k120}"] }}\n'
        f'        get("/c121") {{ call.request.cookies["{k121}"] }}\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Application.kt", body)
    entries = {e.name: e for e in result.entry_points}
    for tag, location, type_ in (
        ("p", "query", "String?"),  # `call.parameters`: no path name -> query
        ("g", "query", "List<String>"),
        ("q", "query", "String?"),
        ("h", "header", "String?"),
        ("c", "cookie", "String?"),
    ):
        got = entries[f"GET /{tag}120"].params
        assert [(p.name, p.location, p.required, p.type) for p in got] == [
            (k120, location, False, type_)
        ]
        assert entries[f"GET /{tag}121"].params == []

    # Amplification control at the analyzer seam: 64 routes sharing `::h`
    # with one 4,096-character key list no input at all.
    key = "k" * 4096
    shared = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun h() {\n"
        f'    call.parameters["{key}"]\n'
        "}\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        + "".join(f'    get("/r{i}", ::h)\n' for i in range(64))
        + "    }\n"
        "}\n"
    )
    shared_result = _analyze("Application.kt", shared)
    assert sum(len(p.name) for e in shared_result.entry_points for p in e.params) == 0


def test_ktor_inputs_receive_type_is_capped(tmp_path):
    # Ruling Z: a `receive<T>` type is capped like every retained per-call
    # string (`_CALL_NAME_CAP`) -- a huge type reached quadratic regexes
    # downstream.
    spaces = " " * 20_000
    body = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/big") {\n'
        f"            call.receive<List<{spaces}String>>()\n"
        "        }\n"
        '        get("/order") {\n'
        "            call.receive<Order?>()\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    _write(tmp_path, "Application.kt", body)
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /big") == [("body", "body", True, "List<" + " " * 115 + "…")]
    assert _params(analysis, "GET /order") == [("body", "body", False, "Order?")]
    start = time.perf_counter()
    propose_tools(analysis)
    assert time.perf_counter() - start < 0.5

    # Fix C4: the comparison-recovery branch (`_generic_call_callee`'s shape)
    # caps like the ordinary call -- it used to report the full 20,000 chars.
    long_type = "L" * 20_000
    recovered = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/rec") {\n'
        f"            call.receive<{long_type}>(typeInfo)\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    _write(tmp_path, "Recovered.kt", recovered)
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /rec") == [("body", "body", True, "L" * 120 + "…")]


def test_ktor_placeholder_paths_unicode_escapes_are_resolved(tmp_path):
    # Ruling Y: Kotlin resolves `\uXXXX` at compile time (escaped strings
    # only -- a raw string has no escape_sequence nodes and stays literal),
    # so an escape spelling of a placeholder or tailcard is that text to
    # Ktor, not source text. Ruling Y′ (fix C1): a valid surrogate PAIR is
    # its one character; an UNPAIRED surrogate escape stays six source
    # characters -- the report's UTF-8 write cannot encode a lone surrogate,
    # and a path spelled with one is a literal nobody can call.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/orders/\\u007Bid\\u007D") {
                    call.parameters["id"]
                }
                get("/files/\\u007Bpath...\\u007D") {
                    call.respondText("f")
                }
                get("/lt/\\u003Cx") {
                    call.respondText("l")
                }
                get("""/raw/\\u007Bid\\u007D""") {
                    call.respondText("r")
                }
                get("/\\uD83D\\uDE00") {
                    call.parameters["\\uD83D\\uDE00"]
                }
                get("/x\\uD800y") {
                    call.respondText("a")
                }
                get("/lo\\uD83Dx") {
                    call.respondText("b")
                }
                get("/\\uDC00x") {
                    call.respondText("c")
                }
                get("/plain") {
                    call.parameters["\\uD800"]
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert _params(analysis, "GET /orders/{id}") == [("id", "path", True, "String")]
    orders = _tool(analysis, "/orders/{id}")
    assert orders.exposable is True and orders.include is True
    tail = _tool(analysis, "/files/{path...}")
    assert tail.include is False and tail.exposable is False
    assert "path contains optional or tailcard parameter; set a concrete path before exposing" in tail.notes
    lt = _tool(analysis, "/lt/<x")
    assert lt.exposable is False
    assert "route path could not be resolved; set the real path before exposing" in lt.notes
    assert _params(analysis, "GET /raw/\\u007Bid\\u007D") == []

    # Y′ pair: the two escapes are the one character they denote, on the path
    # and as a literal input key's name.
    assert _params(analysis, "GET /\U0001f600") == [("\U0001f600", "query", False, "String?")]
    # Y′ unpaired: the six source characters stay, on every side.
    paths = {e.name: e.path for e in analysis.entry_points}
    assert paths["GET /x\\uD800y"] == "/x\\uD800y"
    assert paths["GET /lo\\uD83Dx"] == "/lo\\uD83Dx"
    assert paths["GET /\\uDC00x"] == "/\\uDC00x"
    # A key that still holds an unpaired surrogate after resolution is not a
    # key: no input listed.
    assert _params(analysis, "GET /plain") == []
    # The report stays encodable: no lone surrogate code point ever reaches
    # `render.py`'s UTF-8 write.
    json.dumps(
        {"p": [e.path for e in analysis.entry_points]}, ensure_ascii=False
    ).encode("utf-8")

    # Ruling Y, pinned with Ktor's own rule (scratch/ktor-probes/ktor-3.6.2):
    # `RoutingPath.parse` makes every segment holding both `{` and `}` a
    # parameter segment and `parseParameter` takes everything between the
    # first `{` and the last `}` as the name -- no identifier rule. A lone
    # `$` is a literal dollar; a token assembled across an escape node is a
    # real parameter; a real interpolation is no token.
    token_body = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/price/{amount$}") {\n'
        "        }\n"
        '        get("/{a\\$b}/x") {\n'
        "        }\n"
        '        get("/{a$b}/x") {\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    assert kotlin.available()
    token_routes = kotlin._ktor_routes(
        kotlin._PARSER.parse(token_body.encode("utf-8")).root_node, token_body
    ).routes
    assert [(r.path, r.path_names) for r in token_routes] == [
        ("/price/{amount$}", ("{amount$}",)),
        ("/{a$b}/x", ("{a$b}",)),
        ("/{a<b>}/x", ()),
    ]


def _reads_body(reads: int, routes: int, prefix: str = "q") -> str:
    """A Ktor file whose top-level `h` performs `reads` distinct query reads
    and whose module registers `routes` routes on `::h`."""
    return (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun h() {\n"
        + "".join(f'    call.request.queryParameters["{prefix}{i}"]\n' for i in range(reads))
        + "}\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        + "".join(f'    get("/r{i}", ::h)\n' for i in range(routes))
        + "    }\n"
        "}\n"
    )


def test_ktor_inputs_shared_handler_reads_are_capped(tmp_path):
    # Ruling W: a handler yields at most `_KTOR_MAX_INPUTS` (64) distinct
    # input reads; routes that share a handler and the same path names share
    # one list of input Param objects (own lists, own entry copies); and one
    # note per file tells the cut with the first route's line.
    body = _reads_body(100, 200)
    _write(tmp_path, "Application.kt", body)
    analysis = run_analysis(tmp_path)
    expected = [(f"q{i}", "query", False, "String?") for i in range(64)]
    assert len(analysis.entry_points) == 200
    for entry in analysis.entry_points:
        assert [(p.name, p.location, p.required, p.type) for p in entry.params] == expected
    first_route_line = body.count("\n", 0, body.index('get("/r0"')) + 1
    assert _mod(analysis, "Application.kt").parse_error == (
        f"Ktor handler inputs cut at 64 reads (line {first_route_line})"
    )

    # Analyzer seam: the shared handler's Param objects are shared between
    # routes, while every route keeps its own params list.
    result = _analyze("Application.kt", body)
    assert result.entry_points[0].params[0] is result.entry_points[1].params[0]
    assert result.entry_points[0].params is not result.entry_points[1].params

    # Boundary: exactly 64 distinct reads is not a cut; 65 is.
    exact = _analyze("Application.kt", _reads_body(64, 1))
    assert len(exact.entry_points[0].params) == 64
    assert exact.module.parse_error is None
    over = _analyze("Application.kt", _reads_body(65, 1))
    assert len(over.entry_points[0].params) == 64
    assert "Ktor handler inputs cut at 64 reads (line " in over.module.parse_error

    # Inline handlers obey the same cap.
    lam = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/lam") {\n'
        + "".join(f'    call.request.queryParameters["l{i}"]\n' for i in range(70))
        + "        }\n"
        "    }\n"
        "}\n"
    )
    lam_result = _analyze("Application.kt", lam)
    assert len(lam_result.entry_points[0].params) == 64

    # Fix C7, ruling W composes after an earlier parse error: a file that
    # both fails to parse (one extra closing brace after the routing block,
    # the T4 shape) and holds a handler with 65 distinct reads carries BOTH
    # notes, the inputs note after the error.
    broken = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun h() {\n"
        + "".join(f'    call.request.queryParameters["b{i}"]\n' for i in range(65))
        + "}\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/x", ::h)\n'
        "    }\n"
        "}\n"
        "}\n"
    )
    broken_result = _analyze("Application.kt", broken)
    assert len(broken_result.entry_points[0].params) == 64
    broken_route_line = broken.count("\n", 0, broken.index('get("/x", ::h)')) + 1
    assert broken_result.module.parse_error == (
        "tree-sitter reported syntax errors; parsed partially; "
        f"Ktor handler inputs cut at 64 reads (line {broken_route_line})"
        "; Ktor routes without a path literal in this file were not checked"
    )

    # Bounded cost at the seam: 1,000 routes sharing a 1,000-read handler
    # stay linear and yield 64 params per route.
    big = _reads_body(1_000, 1_000)
    start = time.perf_counter()
    big_result = _analyze("Application.kt", big)
    elapsed = time.perf_counter() - start
    assert sum(len(e.params) for e in big_result.entry_points) == 64_000
    assert elapsed < 3.0


def test_ktor_inputs_overload_bodies_share_one_budget():
    # Fix C6: a resolved `::handler`'s overload bodies share ONE ordered
    # deduplication and ONE budget -- each body used to deduplicate and stop
    # on its own, so a repeated read crowded a new key out of the 64 and
    # fired a false cut note.
    overloads = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n\n"
        "fun h() {\n"
        + "".join(f'    call.request.queryParameters["q{i}"]\n' for i in range(63))
        + "}\n\n"
        "fun h(a: Int) {\n"
        '    call.request.queryParameters["q0"]\n'
        '    call.request.queryParameters["new"]\n'
        "}\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/x", ::h)\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Application.kt", overloads)
    assert [p.name for p in result.entry_points[0].params] == [
        *(f"q{i}" for i in range(63)), "new",
    ]
    assert result.module.parse_error is None

    # One read more across the bodies together: the 65th distinct read is
    # collected and cut -- 64 params and the note with the route's line.
    over_body = overloads.replace(
        '    call.request.queryParameters["new"]\n',
        '    call.request.queryParameters["new"]\n'
        '    call.request.queryParameters["extra"]\n',
    )
    over_result = _analyze("Application.kt", over_body)
    assert [p.name for p in over_result.entry_points[0].params] == [
        *(f"q{i}" for i in range(63)), "new",
    ]
    route_line = over_body.count("\n", 0, over_body.index('get("/x", ::h)')) + 1
    assert over_result.module.parse_error == (
        f"Ktor handler inputs cut at 64 reads (line {route_line})"
    )


# ---------------------------------------------------------------------------
# PR 2 Task 5: same-file `fun Route.x()` route groups. A bare group call in
# a builder body mounts the declaration under the caller's path/auth/selector;
# unreached declarations are walked from an empty prefix after the routing
# roots; expansion is bounded per file with notes on `parse_error`.
# ---------------------------------------------------------------------------

# The S-shape prelude (11 lines, the last one blank), so body line 1 is file
# line 12 -- the probe's measured line oracles all sit on this offset.
_KTOR_GROUP_IMPORTS = (
    "package app\n"
    "\n"
    "import io.ktor.server.application.Application\n"
    "import io.ktor.server.application.call\n"
    "import io.ktor.server.application.routing\n"
    "import io.ktor.server.request.receive\n"
    "import io.ktor.server.routing.get\n"
    "import io.ktor.server.routing.post\n"
    "import io.ktor.server.routing.route\n"
    "import io.ktor.server.routing.authenticate\n"
    "\n"
)

_KTOR_GROUP_P = ("id", "path", True)
_KTOR_GROUP_Q = ("id", "query", False)
_KTOR_GROUP_A = "ktor.authenticate"
_KTOR_GROUP_O = "ktor.authenticate_optional"


def _group_analyze(body: str, rel: str = "Application.kt"):
    """One S-shape file: prelude + dedented body, analyzed directly."""
    analyzer = kotlin.KotlinAnalyzer()
    text = _KTOR_GROUP_IMPORTS + textwrap.dedent(body).lstrip("\n")
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language="kotlin"), text)


def _ktor_rows(analysis):
    """(name, line, params, middleware) of the Ktor entries, public order."""
    return [
        (
            e.name,
            e.line,
            [(p.name, p.location, p.required) for p in e.params],
            list(e.middleware),
        )
        for e in analysis.entry_points
        if e.framework == "ktor"
    ]


def _group_discovery(text: str):
    """Group-task discovery seam: parse the text, run `_ktor_routes` with an
    empty import table."""
    assert kotlin.available()
    tree = kotlin._PARSER.parse(text.encode("utf-8"))
    return kotlin._ktor_routes(tree.root_node, text, {})


def test_ktor_groups_basic_source_line():
    # S1: the group's verb keeps its DEFINITION line (19), not the call line.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                orderRoutes()
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { svc.list() }
        }
    ''')
    assert _ktor_rows(result) == [("GET /orders", 19, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_nested():
    # S2: a group calling a group inside a literal prefix.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                api()
            }
        }

        fun Route.api() {
            route("/v1") {
                orderRoutes()
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { svc.list() }
        }
    ''')
    assert _ktor_rows(result) == [("GET /v1/orders", 25, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_repeated_prefixes():
    # S3: the same group under two prefixes gives two occurrences, each with
    # its own synthetic function.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/a") { orderRoutes() }
                route("/b") { orderRoutes() }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { svc.list() }
        }
    ''')
    assert _ktor_rows(result) == [
        ("GET /a/orders", 20, [], []),
        ("GET /b/orders", 20, [], []),
    ]
    fns = {f.qualname for f in result.module.functions}
    assert {"<GET /a/orders>", "<GET /b/orders>"} <= fns
    assert result.module.parse_error is None


def test_ktor_groups_uncalled():
    # S6: an uncalled group is a fallback root with an empty prefix.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                get("/own") { }
            }
        }

        fun Route.uncalled() {
            get("/u") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /own", 14, [], []), ("GET /u", 19, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_only_definitions():
    # S7: a file with groups but no routing block is still read (the old
    # text gate skipped it whole).
    result = _group_analyze('''\
        fun Route.a() {
            get("/from-a") { }
        }

        fun Route.b() {
            route("/pre") {
                get("/from-b") { }
            }
        }
    ''')
    assert _ktor_rows(result) == [
        ("GET /from-a", 13, [], []),
        ("GET /pre/from-b", 18, [], []),
    ]
    assert result.module.parse_error is None


def test_ktor_groups_called_no_fallback():
    # S8: a called group is mounted, never also emitted unprefixed; the
    # call-site verb keeps its own entry.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/mount") { orderRoutes() }
                get("/own") { }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /own", 15, [], []), ("GET /mount/orders", 20, [], [])]
    fns = {f.qualname for f in result.module.functions}
    assert {"<GET /mount/orders>", "<GET /own>"} <= fns
    assert "<GET /orders>" not in fns
    assert result.module.parse_error is None


def test_ktor_groups_cross_file(tmp_path):
    # S12: the callee lives in another file -- no guessed prefix, no entry
    # from it; its own file still reports it as a fallback root.
    (tmp_path / "Application.kt").write_text(
        _KTOR_GROUP_IMPORTS
        + textwrap.dedent('''\
            fun Application.module() {
                routing {
                    route("/mount") { other() }
                }
            }
        '''),
        encoding="utf-8",
    )
    (tmp_path / "Other.kt").write_text(
        _KTOR_GROUP_IMPORTS
        + textwrap.dedent('''\
            fun Route.other() {
                get("/o") { }
            }
        '''),
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    app = _mod(analysis, "Application.kt")
    other = _mod(analysis, "Other.kt")
    assert _ktor_rows(analysis) == [("GET /o", 13, [], [])]
    # No Ktor entry and no synthetic function in the CALLING file; the
    # declaration's own file keeps its fallback entry (its `{ }` handler
    # yields the ordinary synthetic function).
    assert [e for e in analysis.entry_points if e.file == "Application.kt"] == []
    assert not any(f.qualname.startswith("<") for f in app.functions)
    assert app.parse_error is None
    assert other.parse_error is None


def test_ktor_groups_ambiguous():
    # S13: two same-file Route-receiver declarations with one name are
    # ambiguous -- both calls skip, both definitions emit as fallbacks, and
    # the note names the call line exactly once.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/mount") { dup(); dup() }
            }
        }

        class C {
            fun Route.dup() {
                get("/d2") { }
            }
        }

        fun Route.dup() {
            get("/d1") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /d2", 20, [], []), ("GET /d1", 25, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'dup' is ambiguous (line 14)"
    )


def test_ktor_groups_other_receiver():
    # S14: the name exists only on another receiver -- no expansion, no
    # entry, no note.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                helpers()
            }
        }

        fun Application.helpers() {
            get("/h") { }
        }
    ''')
    assert _ktor_rows(result) == []
    assert not any(f.qualname.startswith("<") for f in result.module.functions)
    assert result.module.parse_error is None


def test_ktor_groups_qualified():
    # S15: `this.x()` is never a group call; the definition emits unprefixed
    # as a fallback.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/mount") { this.orderRoutes() }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /orders", 19, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_arguments():
    # S16: arguments neither pick nor block a declaration.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/mount") { orderRoutes(true) }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /mount/orders", 19, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_inherited_auth():
    # S4: the group call rides inside authenticate { } -- the marker
    # inherits into the group body and restores at the boundary.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                authenticate("jwt") {
                    orderRoutes()
                }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { svc.list() }
        }
    ''')
    assert _ktor_rows(result) == [("GET /orders", 21, [], ["ktor.authenticate"])]
    assert result.module.parse_error is None


def test_ktor_groups_inputs_per_prefix(tmp_path, monkeypatch):
    # S5: one source handler lambda under three prefixes -- one handler
    # record (T9, no second allocation), collected once by the Pass 2 walk
    # (N6; never by the N8 safety net), one raw-input scan, exactly two
    # classified-cache misses (the /b and /c routes share `path_names`),
    # and three distinct params lists.
    body = '''\
        fun Application.module() {
            routing {
                route("/a/{id}") { itemRoutes() }
                route("/b") { itemRoutes() }; route("/c") { itemRoutes() }
            }
        }

        fun Route.itemRoutes() {
            get { call.parameters["id"] }
        }
    '''
    (tmp_path / "Application.kt").write_text(
        _KTOR_GROUP_IMPORTS + textwrap.dedent(body), encoding="utf-8",
    )
    records = []
    real_record_init = kotlin._KtorHandler.__init__

    def spy_record_init(self, body_node):
        records.append(self)
        real_record_init(self, body_node)

    monkeypatch.setattr(kotlin._KtorHandler, "__init__", spy_record_init)
    scans = []
    real_scan = kotlin.KotlinAnalyzer._ktor_extract_raw_inputs

    def spy_scan(self, ctx, start, raws=None, seen_raw=None):
        scans.append(start)
        return real_scan(self, ctx, start, raws, seen_raw)

    monkeypatch.setattr(kotlin.KotlinAnalyzer, "_ktor_extract_raw_inputs", spy_scan)
    collect_bodies = []
    real_collect = kotlin.KotlinAnalyzer._collect_calls

    def spy_collect(self, node, *args, **kwargs):
        collect_bodies.append(node)
        return real_collect(self, node, *args, **kwargs)

    monkeypatch.setattr(kotlin.KotlinAnalyzer, "_collect_calls", spy_collect)
    classifications = []
    real_classify = kotlin._ktor_classify_raw

    def spy_classify(raw, route_names, seen):
        classifications.append(raw)
        return real_classify(raw, route_names, seen)

    monkeypatch.setattr(kotlin, "_ktor_classify_raw", spy_classify)
    analysis = run_analysis(tmp_path)
    assert _ktor_rows(analysis) == [
        ("GET /a/{id}", 20, [_KTOR_GROUP_P], []),
        ("GET /b", 20, [_KTOR_GROUP_Q], []),
        ("GET /c", 20, [_KTOR_GROUP_Q], []),
    ]
    # The assertions below pin the collection bound (one record, one scan, two cache misses), not a guarantee.
    assert len(records) == 1  # ONE _KtorHandler record (N5, T9)
    assert records[0].collected is True
    # Zero N8 collections: the record's body never reaches `_collect_calls`
    # (the Pass 2 walk swaps the outputs in place). Compared by byte span --
    # tree-sitter nodes are never compared by identity.
    body_span = (records[0].body.start_byte, records[0].body.end_byte)
    assert not any((node.start_byte, node.end_byte) == body_span for node in collect_bodies)
    assert len(scans) == 1  # ONE raw scan for the shared handler key
    # Two classified-cache misses (one read per miss).
    assert len(classifications) == 2
    # Analyzer seam: the three params lists are distinct objects, and the
    # /b and /c routes share the classified Param object.
    result = _group_analyze(body)
    entries = [e for e in result.entry_points if e.framework == "ktor"]
    assert entries[0].params is not entries[1].params
    assert entries[1].params is not entries[2].params
    assert entries[1].params[0] is entries[2].params[0]


def test_ktor_groups_unrooted_cycle():
    # S9: a -> b -> a with no routing root -- a's fallback walk enters b;
    # b's call back to a is the active-span cycle (silent). Exactly one
    # counted expansion, pinned by the rows: b emits only /from-b (its own
    # empty-prefix fallback never runs because a's walk entered it).
    result = _group_analyze('''\
        fun Route.a() {
            b()
            get("/from-a") { }
        }

        fun Route.b() {
            a()
            get("/from-b") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /from-a", 14, [], []), ("GET /from-b", 19, [], [])]
    fns = {f.qualname for f in result.module.functions}
    assert {"<GET /from-a>", "<GET /from-b>"} <= fns
    assert result.module.parse_error is None


def test_ktor_groups_rooted_cycle():
    # S10: routing { a() } with a -> b -> a -- both groups are entered by
    # calls (two counted expansions), the back edge is silent.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                a()
            }
        }

        fun Route.a() {
            b()
            get("/from-a") { }
        }

        fun Route.b() {
            a()
            get("/from-b") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /from-a", 20, [], []), ("GET /from-b", 25, [], [])]
    assert result.module.parse_error is None


def _fan_group_file(levels: int = 5, fan: int = 3) -> str:
    # The probe's fan_files(5, 3): 121 groups, each level-k group calling
    # the three level-(k+1) groups it fans out to.
    lines = ["fun Application.module() {", "    routing {", "        f0_0()", "    }", "}"]
    for depth in range(levels):
        width = fan ** depth
        for i in range(width):
            name = f"f{depth}_{i}"
            lines.append("")
            lines.append(f"fun Route.{name}() {{")
            lines.append(f'    get("/{name}") {{ }}')
            if depth + 1 < levels:
                for j in range(fan):
                    lines.append(f"    f{depth + 1}_{i * fan + j}()")
            lines.append("}")
    return "\n".join(lines)


def test_ktor_groups_fanout_budget():
    # S11: 121 groups; the first 64 nodes of the tree's preorder are entered
    # by calls, then the budget cuts in at f2_4's third call (line 78) and
    # the other 57 groups report themselves as fallback roots.
    result = _group_analyze(_fan_group_file())
    expected = []
    for depth in range(5):
        for i in range(3 ** depth):
            n = (3 ** depth - 1) // 2 + i
            line = 19 + 7 * n if n < 40 else 299 + 4 * (n - 40)
            expected.append((f"GET /f{depth}_{i}", line, [], []))
    assert _ktor_rows(result) == expected
    assert len(expected) == 121
    assert result.module.parse_error == (
        "Ktor route group expansion cut at 64 calls (line 78)"
    )


def _chain_group_file() -> str:
    # The probe's chain_files(): g0 calls g1 ... g69; each body has one verb
    # on its own line.
    lines = ["fun Application.module() {", "    routing {", "        g0()", "    }", "}"]
    for i in range(70):
        lines.append("")
        lines.append(f"fun Route.g{i}() {{")
        lines.append(f'    get("/g{i}") {{ }}')
        if i + 1 < 70:
            lines.append(f"    g{i + 1}()")
        lines.append("}")
    return "\n".join(lines)


def test_ktor_groups_chain_budget():
    # S11b: a 70-long call chain -- exactly 64 expansions by calls, then the
    # budget note at g63's call (line 335); g64..g69 report themselves from
    # fallback walks at the empty prefix.
    result = _group_analyze(_chain_group_file())
    assert _ktor_rows(result) == [
        (f"GET /g{i}", 19 + 5 * i, [], []) for i in range(70)
    ]
    assert result.module.parse_error == (
        "Ktor route group expansion cut at 64 calls (line 335)"
    )


def test_ktor_groups_reference():
    # S17: the group body's ::reference resolves in the DECLARATION's scope;
    # the synthetic function points at the target definition and the call
    # site stays the verb line.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/mount") { orderRoutes() }
            }
        }

        fun Route.orderRoutes() {
            get("/orders", ::handler)
        }

        fun handler() {
            call.parameters["id"]
        }
    ''')
    assert _ktor_rows(result) == [("GET /mount/orders", 19, [_KTOR_GROUP_Q], [])]
    fn = next(f for f in result.module.functions if f.qualname == "<GET /mount/orders>")
    assert fn.calls == ["Application.kt::handler"]
    assert fn.line == 22
    assert fn.call_sites == {"Application.kt::handler": 19}
    assert result.module.parse_error is None


def test_ktor_groups_local_shadow():
    # S18: a local function inside the routing lambda shadows the group name
    # at the call site -- both calls diagnose once, the definition reports
    # itself as a fallback root.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                fun orderRoutes() { }
                route("/mount") { orderRoutes(); orderRoutes() }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { }
        }
    ''')
    assert _ktor_rows(result) == [("GET /orders", 20, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'orderRoutes' could not be resolved (line 15)"
    )


def test_ktor_groups_member_dispatch():
    # S19: a member extension mounts only inside its declaring class's
    # chain. The call outside Plugins diagnoses once; the call inside
    # Plugins.inside mounts; the group body's ::target is shadowed by the
    # Plugins member of the same name (definition scope), so the /inside
    # route has no synthetic function. The top-level target would resolve
    # if the member guard failed, so an accidental resolution fails the
    # test.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                route("/outside") { orderRoutes() }
            }
        }

        class Plugins {
            fun Route.orderRoutes() {
                get("/orders", ::target)
            }
            fun target() { }
            fun inside() { routing { route("/inside") { orderRoutes() }; get("/sibling") { } } }
        }

        fun target() { }
    ''')
    assert _ktor_rows(result) == [
        ("GET /inside/orders", 20, [], []),
        ("GET /sibling", 23, [], []),
    ]
    assert result.module.parse_error == (
        "Ktor route group 'orderRoutes' could not be resolved (line 14)"
    )
    fns = {f.qualname for f in result.module.functions}
    assert "<GET /inside/orders>" not in fns  # shadowed reference: no fn
    # Discovery seam: the mounted occurrence carries the DECLARATION's
    # owner and exactly the Plugins byte span.
    text = _KTOR_GROUP_IMPORTS + textwrap.dedent('''\
        fun Application.module() {
            routing {
                route("/outside") { orderRoutes() }
            }
        }

        class Plugins {
            fun Route.orderRoutes() {
                get("/orders", ::target)
            }
            fun target() { }
            fun inside() { routing { route("/inside") { orderRoutes() }; get("/sibling") { } } }
        }

        fun target() { }
    ''')
    discovery = _group_discovery(text)
    tree = kotlin._PARSER.parse(text.encode("utf-8"))
    plugins = next(
        c for c in tree.root_node.named_children if c.type == "class_declaration"
    )
    inside = next(r for r in discovery.routes if r.path == "/inside/orders")
    assert inside.owner == "Plugins.orderRoutes"
    assert inside.enclosing_classes == ((plugins.start_byte, plugins.end_byte),)
    sibling = next(r for r in discovery.routes if r.path == "/sibling")
    assert sibling.owner == "Plugins.inside"


def test_ktor_groups_inherited_method():
    # S20: the group body inherits the caller's method selector -- `handle`
    # under method(HttpMethod.Post) proves it.
    result = _group_analyze('''\
        fun Application.module() {
            routing {
                method(HttpMethod.Post) {
                    orderRoutes()
                }
            }
        }

        fun Route.orderRoutes() {
            get("/orders") { }
            post("/orders", ::new)
            handle { }
        }

        fun new() { }
    ''')
    assert _ktor_rows(result) == [
        ("GET /orders", 21, [], []),
        ("POST /orders", 22, [], []),
        ("POST /", 23, [], []),
    ]
    fn = next(f for f in result.module.functions if f.qualname == "<POST /orders>")
    assert fn.calls == ["Application.kt::new"]
    assert fn.line == 26
    assert fn.call_sites == {"Application.kt::new": 22}
    assert result.module.parse_error is None


def test_ktor_groups_restore_state():
    # State across a group entry and its leave: the caller's path, selector
    # and markers restore exactly; the group's own nest resets and restores
    # the builder depth. L7's `POST /p` is the SECOND registration of that
    # base (the group's L20 `handle` emitted first), pinning the walk order.
    text = "\n".join([
        "fun app() {",
        "    routing {",
        "        method(HttpMethod.Post) {",
        '            authenticate("jwt") {',
        '                route("/p") {',
        "                    g()",
        "                    handle { }",
        "            }",
        "        }",
        "    }",
        "        handle { }",
        "    }",
        "}",
        "fun Route.g() {",
        '    authenticate("jwt", optional = true) {',
        '        route("/g", HttpMethod.Delete) {',
        "            handle { }",
        "        }",
        "    }",
        "    handle { }",
        "}",
    ])
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [
        ("POST /p", 7, [], ["ktor.authenticate"]),
        ("ANY /", 11, [], []),
        ("DELETE /p/g", 17, [], ["ktor.authenticate", "ktor.authenticate_optional"]),
        ("POST /p", 20, [], ["ktor.authenticate"]),
    ]
    handlers = {e.line: e.handler for e in result.entry_points}
    assert handlers[7].endswith("<POST /p> #2")
    assert handlers[17].endswith("<DELETE /p/g>")
    assert handlers[11].endswith("<ANY />")
    assert handlers[20].endswith("<POST /p>")
    assert result.module.parse_error is None


def test_ktor_groups_definition_locals_and_effects():
    # The group body's lambda is collected in the group's own Pass 2 body
    # walk: the request effect lands on each synthetic handler function and
    # on neither builder function (`app` nor `g`).
    text = "\n".join([
        'fun app(repo: CallerRepo) { routing { route("/a") { g() }; route("/b") { g() } } }',
        "fun Route.g(repo: OrderRepository = source()) {",
        '    get("/orders") { repo.saveAll() }',
        "}",
    ])
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /a/orders", 3, [], []), ("GET /b/orders", 3, [], [])]
    for qualname in ("<GET /a/orders>", "<GET /b/orders>"):
        fn = next(f for f in result.module.functions if f.qualname == qualname)
        assert fn.calls == ["OrderRepository.OrderRepository.saveAll"]
        assert fn.call_sites == {"OrderRepository.OrderRepository.saveAll": 3}
        assert [(e.kind, e.op, e.call, e.line, e.detail) for e in fn.side_effects] == [
            ("db", "write", "repo.saveAll", 3, "OrderRepository"),
        ]
    assert _func(result, "app").side_effects == []
    assert _func(result, "g").side_effects == []


def test_ktor_groups_boundary_slash_carry():
    # Q4 carry across a group entry: the incoming 255-character state with
    # two trailing slashes grows through the group's `route("///")` to 257
    # with four trailing slashes; the three empty builders and the empty
    # verb drop all four (each extend drops one), so the inner verb emits
    # exactly B; the sibling verb under the restored state is cut.
    b = "/" + "a" * 247 + "/{id}"
    text = "\n".join([
        "fun app() {",
        "    routing {",
        f'        route("{b}//") {{',
        "            edge()",
        "        }",
        "    }",
        "}",
        "fun Route.edge() {",
        '    route("///") {',
        '        route("") { route("") { route("") { get("") { call.parameters["id"] } } } }',
        '        get("/z") { call.parameters["id"] }',
        "    }",
        "}",
    ])
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [
        ("GET " + b, 10, [_KTOR_GROUP_P], []),
        ("GET " + b + "<…>", 11, [_KTOR_GROUP_P], []),
    ]
    qualnames = {f.qualname for f in result.module.functions}
    assert f"<GET /{'a' * 114}…>" in qualnames
    assert f"<GET /{'a' * 114}…> #2" in qualnames
    assert result.module.parse_error == (
        "Ktor route path truncated to 256 characters (line 11)"
    )


def test_ktor_groups_cut_prefix_recovers():
    # An incoming state already over 256 characters that drops back under
    # the cap is not an emitted cut: no note, the recovered path is exact.
    b = "/" + "a" * 247 + "/{id}"
    text = (
        f'fun app() {{ routing {{ route("{b}////") {{ g() }} }} }}\n'
        'fun Route.g() { route("") { get("") { } } }\n'
    )
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET " + b + "//", 2, [_KTOR_GROUP_P], [])]
    assert f"<GET /{'a' * 114}…>" in {f.qualname for f in result.module.functions}
    assert result.module.parse_error is None


def test_ktor_groups_builder_depth_reset_restore():
    # C8: the builder depth restarts inside a group and restores on leave.
    # Variant A's group holds a 65-deep nest of its own, so the group's own
    # cap fires at its line 201 before the caller's depth-64 sibling can
    # report line 68; variant B's group is flat, so the sibling reports.
    def fixture(variant_b: bool) -> str:
        lines = ["fun app() {", "    routing {", 'route("/p") {']
        lines += ['route("") {'] * 63  # L4-L66
        lines.append("g()")  # L67
        lines.append('route("/skip") { get("/bad") { } }')  # L68
        lines += ["}"] * 64  # L69-L132
        lines.append("}")  # L133 closes routing
        lines.append("}")  # L134 closes app
        lines.append("fun Route.g() {")  # L135
        lines.append('get("/keep") { }')  # L136
        if variant_b:
            lines.append("}")  # L137
        else:
            lines += ['route("") {'] * 65  # L137-L201
            lines.append('get("/bad2") { }')  # L202
            lines += ["}"] * 65  # L203-L267
            lines.append("}")  # L268
        return "\n".join(lines)

    result = _analyze("Application.kt", fixture(False))
    assert _ktor_rows(result) == [("GET /p/keep", 136, [], [])]
    assert result.module.parse_error == (
        "Ktor routing nested deeper than 64 levels was not read (line 201)"
    )

    flat = _analyze("Application.kt", fixture(True))
    assert _ktor_rows(flat) == [("GET /p/keep", 136, [], [])]
    assert flat.module.parse_error == (
        "Ktor routing nested deeper than 64 levels was not read (line 68)"
    )


def test_ktor_groups_expression_fqn_suspend():
    # A suspend extension on the fully qualified receiver with an
    # expression body is an indexed, walkable group.
    text = (
        'fun app() { routing { route("/p") { g(1) } } }\n'
        'suspend fun io.ktor.server.routing.Route.g(x: Int) = route("/e") { get("/r") { } }\n'
    )
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /p/e/r", 2, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_unrecognized_receivers_and_calls():
    # Aliased, nullable and generic receivers are not indexed; `with`/`run`
    # bodies are never group-call sites; a group named like a verb keeps its
    # DSL meaning and still reports itself as a fallback root. None of these
    # shapes may set a note.
    text = "\n".join([
        "import io.ktor.server.routing.Route as R",
        'fun R.a() { get("/alias") { } }',
        'fun Route?.b() { get("/nullable") { } }',
        'fun Route<String>.c() { get("/generic") { } }',
        'fun app() { routing { route("/p") { with(x) { g() }; run { g() }; get() } } }',
        'fun Route.g() { describe { get("/hidden") { } }; get("/fallback") { } }',
        'fun Route.get() { post("/reserved") { } }',
    ])
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [
        ("GET /p", 5, [], []),
        ("GET /fallback", 6, [], []),
        ("POST /reserved", 7, [], []),
    ]
    assert result.module.parse_error is None


def test_ktor_groups_nested_routing_not_new_root():
    # T2: a routing block inside a group body is that body's builder
    # statement, never an independent routing root.
    text = (
        'fun app() { routing { route("/p") { g() } } }\n'
        'fun Route.g() { routing { get("/one") { } }; describe { routing { get("/hidden") { } } } }\n'
    )
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /p/one", 2, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_local_definition_not_root():
    # Q11c: executable-scope declarations are never indexed -- neither the
    # verb lambda's local group nor the group body's local group is a
    # fallback root.
    text = (
        'fun app() { routing { get("/outer") { fun Route.hidden() { get("/bad") { } } } } }\n'
        'fun Route.g() { fun Route.inner() { get("/bad2") { } }; get("/ok") { } }\n'
    )
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /outer", 1, [], []), ("GET /ok", 2, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_scope_chain_truncation():
    # 65 enclosing classes: the occurrence carries 64 real spans plus the
    # sentinel, the reference fails closed, and PR 1's own declaration-cap
    # note is the only note.
    lines = ["fun target() { }"]
    lines += [f"class C{i} {{" for i in range(1, 66)]  # L2-L66
    lines.append('fun Route.deep() { get("/deep", ::target) }')  # L67
    lines += ["}"] * 65  # L68-L132
    text = "\n".join(lines)
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /deep", 67, [], [])]
    assert "<GET /deep>" not in {f.qualname for f in result.module.functions}
    assert result.module.parse_error == (
        "declarations nested deeper than 64 levels were not read (line 66)"
    )
    # Seam: the occurrence's class chain is capped at 64 real spans with the
    # sentinel last.
    discovery = _group_discovery(text)
    assert len(discovery.routes) == 1
    chain = discovery.routes[0].enclosing_classes
    assert len(chain) == 65
    assert chain[-1] == kotlin._KTOR_CHAIN_TRUNCATED
    assert kotlin._KTOR_CHAIN_TRUNCATED not in chain[:-1]


def test_ktor_groups_three_cycle_and_self():
    # A three-group cycle and a self-call: the active-span guard keeps the
    # back edge silent (no note, no budget), every literal verb still read.
    cyc = "\n".join([
        'fun Route.a() { b(); get("/a") { } }',
        'fun Route.b() { c(); get("/b") { } }',
        'fun Route.c() { a(); get("/c") { } }',
    ])
    result = _analyze("Application.kt", cyc)
    assert _ktor_rows(result) == [
        ("GET /a", 1, [], []),
        ("GET /b", 2, [], []),
        ("GET /c", 3, [], []),
    ]
    assert result.module.parse_error is None

    solo = _analyze("Application.kt", 'fun Route.a() { a(); get("/self") { } }\n')
    assert _ktor_rows(solo) == [("GET /self", 1, [], [])]
    assert solo.module.parse_error is None


def test_ktor_groups_repeated_fallback_mount():
    # A fallback root entered earlier can still be mounted by a later
    # fallback with a legitimate prefix: `a` is walked first (unprefixed),
    # then b's walk mounts it under /b.
    text = (
        'fun Route.a() { get("/a") { } }\n'
        'fun Route.b() { route("/b") { a() } }\n'
    )
    result = _analyze("Application.kt", text)
    assert _ktor_rows(result) == [("GET /a", 1, [], []), ("GET /b/a", 1, [], [])]
    assert result.module.parse_error is None


def test_ktor_groups_non_ktor_route_text():
    # The text gate accepts a file mentioning `Route` only in a string --
    # and discovers nothing in it.
    result = _analyze("Application.kt", 'val label = "Route"\n')
    assert _ktor_rows(result) == []
    assert not any(f.qualname.startswith("<") for f in result.module.functions)
    assert result.module.parse_error is None


def test_ktor_groups_local_class_not_indexed():
    # Fix round 1 (Q11c): a `fun Route.x()` declared inside a class that
    # itself sits in executable scope is NOT indexed as a group -- only the
    # literal routes remain, no note. Ruling V's `member` classification of
    # the class body is untouched; only group indexing needs the executable
    # ancestry.
    text_a = (
        "fun Application.module() {\n"
        "    class Local {\n"
        '        fun Route.x() { get("/bad") { } }\n'
        "    }\n"
        "    routing {\n"
        '        get("/ok") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Application.kt", text_a)
    assert _ktor_rows(result) == [("GET /ok", 6, [], [])]
    assert result.module.parse_error is None
    discovery = _group_discovery(text_a)
    assert all(r.owner not in ("Local.x", "Local.y") for r in discovery.routes)

    # The same shape with the local class declared inside the routing lambda.
    text_b = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        class Local {\n"
        '            fun Route.y() { get("/bad") { } }\n'
        "        }\n"
        '        get("/ok") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Application.kt", text_b)
    assert _ktor_rows(result) == [("GET /ok", 6, [], [])]
    assert result.module.parse_error is None
    discovery = _group_discovery(text_b)
    assert all(r.owner not in ("Local.x", "Local.y") for r in discovery.routes)


def _statement_budget_lines(with_small_mount: bool) -> list[str]:
    # Fix round 1 (T11) fixtures: 64 one-line mounts of `big()` (100 verbs),
    # optionally followed by one `route("/pre") { small() }` mount.
    lines = ["fun app() {", "    routing {"]
    lines.extend(f'    route("/m{n}") {{ big() }}' for n in range(64))
    if with_small_mount:
        lines.append('    route("/pre") { small() }')
    lines.extend(["    }", "}", "fun Route.big() {"])
    lines.extend(f'    get("/v{i}") {{ }}' for i in range(100))
    lines.append("}")
    return lines


def test_ktor_groups_statement_budget():
    # Fix round 1 (T11): mounts m0..m39 read all 100 statements (4,000);
    # m40 reads 96 verbs (lines 70-165) and the verb on line 166 is the
    # first denied. Fix round 2: m0..m39 read `big` WHOLE, so its span is
    # entered at their leaves -- the fallback never re-reads it (no
    # unprefixed copy of a called group): exactly 4,096 entries, one note.
    text = "\n".join(_statement_budget_lines(False))
    result = _analyze("Application.kt", text)
    expected = []
    for line in range(70, 170):
        i = line - 70
        for n in range(41 if line <= 165 else 40):
            expected.append((f"GET /m{n}/v{i}", line, [], []))
    assert _ktor_rows(result) == expected
    assert result.module.parse_error == (
        "Ktor route groups cut at 4096 statements (line 166)"
    )


def test_ktor_groups_statement_budget_denies_a_later_mount():
    # Fix round 1 (T11): after the cut (line 167, big's 97th verb) a LATER
    # mount is denied too -- `route("/pre") { small() }` on line 67 never
    # expands small, so only the fallback row `GET /b` (line 174) exists
    # and there is NO `GET /pre/b`. Fix round 2: big's rows are the 4,096
    # mounted rows only (read whole by mounts 1-40, no fallback copy).
    text = "\n".join(_statement_budget_lines(True) + ["", "fun Route.small() {", '    get("/b") { }', "}"])
    result = _analyze("Application.kt", text)
    expected = []
    for line in range(71, 171):
        i = line - 71
        for n in range(41 if line <= 166 else 40):
            expected.append((f"GET /m{n}/v{i}", line, [], []))
    expected.append(("GET /b", 174, [], []))
    assert _ktor_rows(result) == expected
    assert result.module.parse_error == (
        "Ktor route groups cut at 4096 statements (line 167)"
    )


def test_ktor_groups_statement_budget_first_mount_cut_falls_back():
    # Fix round 2 pin: the FIRST (and only) mount is cut at line 4099, so
    # big is never read whole -- its span is not entered and the fallback
    # re-reads all 5,000 verbs from the empty state. 4,096 mounted + 5,000
    # fallback rows = 9,096 entries: paths /v0../v4095 exist twice (the
    # mount unsuffixed, discovered first; the fallback ` #2`), the paths
    # /v4096../v4999 only once (the fallback, unsuffixed).
    lines = ["fun app() { routing { big() } }", "fun Route.big() {"]
    lines.extend(f'    get("/v{i}") {{ }}' for i in range(5000))
    lines.append("}")
    result = _analyze("A.kt", "\n".join(lines))
    rows = [
        (e.name, e.line, e.handler)
        for e in result.entry_points
        if e.framework == "ktor"
    ]
    expected = []
    for i in range(5000):
        line = 3 + i
        expected.append((f"GET /v{i}", line, f"A.kt::<GET /v{i}>"))
        if i <= 4095:
            expected.append((f"GET /v{i}", line, f"A.kt::<GET /v{i}> #2"))
    assert rows == expected
    assert result.module.parse_error == (
        "Ktor route groups cut at 4096 statements (line 4099)"
    )


def test_ktor_groups_statement_budget_spares_fallbacks():
    # Fix round 1 (T11): 1,500 uncalled groups x 3 verbs = 4,500 statements
    # read by FALLBACK walks -- never charged (mount_depth == 0), so the
    # budget is never reached and every literal route reports itself.
    lines = ["fun app() { routing { } }", ""]
    for k in range(1500):
        lines.extend(
            [
                f"fun Route.g{k}() {{",
                f'    get("/g{k}/a") {{ }}',
                f'    get("/g{k}/b") {{ }}',
                f'    get("/g{k}/c") {{ }}',
                "}",
                "",
            ]
        )
    text = "\n".join(lines)
    result = _analyze("Application.kt", text)
    expected = []
    for k in range(1500):
        base = 4 + 6 * k
        expected.append((f"GET /g{k}/a", base, [], []))
        expected.append((f"GET /g{k}/b", base + 1, [], []))
        expected.append((f"GET /g{k}/c", base + 2, [], []))
    assert _ktor_rows(result) == expected
    assert result.module.parse_error is None


def test_ktor_groups_expansion_budget_denial_adds_no_statement_note():
    # Fix round 1 (T11): the two budgets are independent and only one
    # fires. 64 `g{N}()` expansions charge 64 statements (64 bodies x 1
    # verb each -- never 4,096); the 65th call `h()` hits the EXPANSION
    # budget, so the expansion note is the only note and h reports itself
    # unprefixed.
    lines = ["fun app() {", "    routing {"]
    lines.extend(f"        g{n}()" for n in range(64))
    lines.extend(["        h()", "    }", "}"])
    for n in range(64):
        lines.extend(["", f"fun Route.g{n}() {{", f'    get("/g{n}") {{ }}', "}"])
    lines.extend(["", "fun Route.h() {", '    get("/h") { }', "}"])
    text = "\n".join(lines)
    result = _analyze("Application.kt", text)
    expected = [(f"GET /g{n}", 72 + 4 * n, [], []) for n in range(64)]
    expected.append(("GET /h", 328, [], []))
    assert _ktor_rows(result) == expected
    assert result.module.parse_error == (
        "Ktor route group expansion cut at 64 calls (line 67)"
    )


def test_ktor_groups_unresolved_imported_namesake():
    # T3(c) disjunct, measured pin: a name that is an explicit import
    # blocks resolution even though a same-file group declaration exists.
    result = _analyze(
        "A.kt",
        "import com.example.helpers.install\n"
        "fun Application.module() { routing { install() } }\n"
        'fun Route.install() { get("/i") { } }\n',
    )
    assert _ktor_rows(result) == [("GET /i", 3, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'install' could not be resolved (line 2)"
    )


def test_ktor_groups_unresolved_top_level_namesake():
    # T3(c) disjunct, measured pin: a known non-group top-level namesake
    # blocks resolution -- the call under /m is never expanded (no /m/x),
    # and Application.x's body is no routing root (no /app); only the
    # fallback reports the group itself.
    result = _analyze(
        "A.kt",
        'fun Application.x() { get("/app") { } }\n'
        'fun Route.x() { get("/x") { } }\n'
        'fun Application.module() { routing { route("/m") { x() } } }\n',
    )
    assert _ktor_rows(result) == [("GET /x", 2, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'x' could not be resolved (line 3)"
    )


def test_ktor_groups_unresolved_member_namesake():
    # T3(c) disjunct, measured pin: a non-group member namesake in the
    # calling scope's class chain blocks resolution (C.helpers wins over
    # the top-level group; no /r/h, only the fallback row).
    result = _analyze(
        "A.kt",
        "class C {\n"
        "    fun helpers() { }\n"
        '    fun m() { routing { route("/r") { helpers() } } }\n'
        "}\n"
        'fun Route.helpers() { get("/h") { } }\n',
    )
    assert _ktor_rows(result) == [("GET /h", 5, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'helpers' could not be resolved (line 3)"
    )


def test_ktor_groups_unresolved_bodyless():
    # T3(c) disjunct, measured pin: a bodyless declaration stays in the
    # index (ambiguity, blocks resolution) but is never a fallback root --
    # interface members and abstract members alike deny the call.
    first = _analyze(
        "A.kt",
        "interface P {\n"
        "    fun Route.x()\n"
        "}\n"
        'fun Application.module() { routing { route("/m") { x() } } }\n',
    )
    assert _ktor_rows(first) == []
    assert first.module.parse_error == (
        "Ktor route group 'x' could not be resolved (line 4)"
    )

    second = _analyze(
        "A.kt",
        "abstract class Q {\n"
        "    abstract fun Route.y()\n"
        "}\n"
        'fun Application.module() { routing { route("/m") { y() } } }\n',
    )
    assert _ktor_rows(second) == []
    assert second.module.parse_error == (
        "Ktor route group 'y' could not be resolved (line 4)"
    )


def test_ktor_groups_unresolved_bodyless_inside_class():
    # T3(c) bodyless disjunct, measured pin, called from INSIDE the
    # declaring class's own chain: there the declaring-class disjunct holds
    # too, so only the bodyless disjunct (`entry.stmts is None`) can deny
    # the call. A bodyless member is never walked: it stays in the index,
    # counts for ambiguity, and blocks resolution with the note.
    first = _analyze(
        "A.kt",
        "interface P {\n"
        "    fun Route.x()\n"
        '    fun m() { routing { route("/m") { x() } } }\n'
        "}\n",
    )
    assert _ktor_rows(first) == []
    assert first.module.parse_error == (
        "Ktor route group 'x' could not be resolved (line 3)"
    )

    second = _analyze(
        "A.kt",
        "abstract class Q {\n"
        "    abstract fun Route.y()\n"
        '    fun m() { routing { route("/m") { y() } } }\n'
        "}\n",
    )
    assert _ktor_rows(second) == []
    assert second.module.parse_error == (
        "Ktor route group 'y' could not be resolved (line 3)"
    )


def test_ktor_groups_complete_mount_has_no_fallback_copy():
    # Fix round 3 (R1): `entered` means READ WHOLE UNDER A MOUNT. The cut
    # can be recorded at a call denial (file 1, `(e2)`) or inside a NESTED
    # expansion (file 2) while the enclosing body itself was read whole --
    # such a body must NOT get an unprefixed fallback copy.

    # File 1: fill reads whole (4,094 verbs); x's second statement `y()`
    # is denied at the call site, but x's body was read whole -> NO /x row.
    lines = ["fun app() { routing { fill(); route(\"/m\") { x() } } }", "fun Route.fill() {"]
    lines.extend(f'    get("/f{i}") {{ }}' for i in range(4094))
    lines.extend(
        [
            "}",
            "fun Route.x() {",
            '    get("/x") { }',
            "    y()",
            "}",
            "fun Route.y() {",
            '    get("/y") { }',
            "}",
        ]
    )
    result = _analyze("A.kt", "\n".join(lines))
    rows = _ktor_rows(result)
    assert len(rows) == 4096
    assert [r for r in rows if not r[0].startswith("GET /f")] == [
        ("GET /m/x", 4099, [], []),
        ("GET /y", 4103, [], []),
    ]
    assert result.module.parse_error == (
        "Ktor route groups cut at 4096 statements (line 4100)"
    )

    # File 2: the cut lands INSIDE y's nested expansion (line 4103), so y
    # is cut (fallback copy: right) while x and fill were read whole (no
    # copies).
    lines = ["fun app() { routing { fill(); route(\"/m\") { x() } } }", "fun Route.fill() {"]
    lines.extend(f'    get("/f{i}") {{ }}' for i in range(4093))
    lines.extend(
        [
            "}",
            "fun Route.x() {",
            '    get("/x") { }',
            "    y()",
            "}",
            "fun Route.y() {",
            '    get("/y") { }',
            '    get("/y2") { }',
            "}",
        ]
    )
    result = _analyze("A.kt", "\n".join(lines))
    rows = _ktor_rows(result)
    assert len(rows) == 4097
    assert [r for r in rows if not r[0].startswith("GET /f")] == [
        ("GET /m/x", 4098, [], []),
        ("GET /m/y", 4102, [], []),
        ("GET /y", 4102, [], []),
        ("GET /y2", 4103, [], []),
    ]
    assert result.module.parse_error == (
        "Ktor route groups cut at 4096 statements (line 4103)"
    )


def test_ktor_groups_unresolved_truncated_declaration():
    # Fix round 3 (R2): a group declared 65 classes deep carries the
    # truncation sentinel in its OWN chain (`declaring_class` is None
    # there), so the member-dispatch check is skipped -- the call must
    # fail closed (C2): unresolved, fallback only, NO /m/d.
    lines = ['fun app() { routing { route("/m") { deep() } } }']
    lines.extend(f"class C{n} {{" for n in range(1, 66))
    lines.append('    fun Route.deep() { get("/d") { } }')
    lines.extend("}" for _ in range(65))
    result = _analyze("A.kt", "\n".join(lines))
    assert _ktor_rows(result) == [("GET /d", 67, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'deep' could not be resolved (line 1);"
        " declarations nested deeper than 64 levels were not read (line 66)"
    )


def test_ktor_groups_notes_after_the_budgets():
    # Verifier T-a pin: after the expansion budget denies the repeated
    # g0() call, the diagnosis branches still fire -- ambiguous and
    # unresolved notes follow in first-occurrence order.
    lines = ["fun app() {", "    routing {"]
    lines.extend(f"        g{n}()" for n in range(64))
    lines.extend(["        g0()", "        dup()", "        loc()", "    }", "}"])
    for n in range(64):
        lines.extend(["", f"fun Route.g{n}() {{", f'    get("/g{n}") {{ }}', "}"])
    lines.extend(
        [
            "",
            "class C {",
            "    fun Route.dup() {",
            '        get("/d2") { }',
            "    }",
            "}",
            "",
            "fun Route.dup() {",
            '    get("/d1") { }',
            "}",
            "",
            "fun loc() { }",
            "",
            "fun Route.loc() {",
            '    get("/l") { }',
            "}",
        ]
    )
    result = _analyze("A.kt", "\n".join(lines))
    expected = [(f"GET /g{n}", 74 + 4 * n, [], []) for n in range(64)]
    expected.extend(
        [("GET /d2", 331, [], []), ("GET /d1", 336, [], []), ("GET /l", 342, [], [])]
    )
    assert _ktor_rows(result) == expected
    assert result.module.parse_error == (
        "Ktor route group expansion cut at 64 calls (line 67);"
        " Ktor route group 'dup' is ambiguous (line 68);"
        " Ktor route group 'loc' could not be resolved (line 69)"
    )


def test_ktor_groups_unresolved_truncated_chain():
    # T3(c) disjunct, measured pin: any group call under a truncated
    # caller chain is unresolved (fail-closed, C2) even for a top-level
    # group -- only the fallback reports /x. The group note is recorded at
    # discovery time, BEFORE PR 1's declaration-cap note, so parse_error
    # holds both in that order.
    lines = ['fun Route.x() { get("/x") { } }']
    lines.extend(f"class C{n} {{" for n in range(1, 66))
    lines.append('    fun m() { routing { route("/m") { x() } } }')
    lines.extend("}" for _ in range(65))
    result = _analyze("A.kt", "\n".join(lines))
    assert _ktor_rows(result) == [("GET /x", 1, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'x' could not be resolved (line 67);"
        " declarations nested deeper than 64 levels were not read (line 66)"
    )


# ---------------------------------------------------------------------------
# PR 2, Task 6: the four Ktor `HttpClient` client calls the shared JVM
# tables do not know (patch / submitForm / webSocket / webSocketSession)
# and a constructor call with a trailing config block (Q12). Every fixture
# and expected value below was measured on tree-sitter-kotlin 1.1.0.
# ---------------------------------------------------------------------------


def test_ktor_client_additions_and_pr1_baseline():
    # T1: PR 1's get/post/put/delete baseline stays byte-identical and the
    # four additions land beside it; a repeated call name keeps its first
    # call_sites line, and the no-paren webSocketSession form still records.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.client.plugins.websocket.*
        import io.ktor.client.request.*
        import io.ktor.websocket.*

        suspend fun everything(id: Long) {
            val http = HttpClient(CIO)
            http.get("https://api.example.com/a")
            http.post("https://api.example.com/b")
            http.put("https://api.example.com/c")
            http.delete("https://api.example.com/d")
            http.patch("https://api.example.com/e")
            http.patch("https://api.example.com/users/$id")
            http.submitForm("https://api.example.com/f", formParameters = parameters { append("a", "b") })
            http.submitForm("https://api.example.com/q", formParameters = parameters { append("a", "b") }, encodeInQuery = true)
            http.webSocket("wss://echo.example.com/ws") {
                send("hi")
            }
            http.webSocketSession("wss://echo.example.com/session") {
                send("ho")
            }
            http.webSocketSession {
            }
        }
        ''')
    f = _func(result, "everything")
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "read", "http.get", 11, "https://api.example.com/a", "GET"),
        ("http_out", "write", "http.post", 12, "https://api.example.com/b", "POST"),
        ("http_out", "write", "http.put", 13, "https://api.example.com/c", "PUT"),
        ("http_out", "write", "http.delete", 14, "https://api.example.com/d", "DELETE"),
        ("http_out", "write", "http.patch", 15, "https://api.example.com/e", "PATCH"),
        ("http_out", "write", "http.patch", 16, "https://api.example.com/users/$id", "PATCH"),
        ("http_out", "write", "http.submitForm", 17, "https://api.example.com/f", "submitForm"),
        ("http_out", "write", "http.submitForm", 18, "https://api.example.com/q", "submitForm"),
        ("http_out", "unknown", "http.webSocket", 19, "wss://echo.example.com/ws", "webSocket"),
        ("http_out", "unknown", "http.webSocketSession", 22, "wss://echo.example.com/session", "webSocketSession"),
        ("http_out", "unknown", "http.webSocketSession", 25, "", "webSocketSession"),
    ]
    assert {k: v for k, v in f.call_sites.items() if "HttpClient." in k} == {
        "io.ktor.client.HttpClient.HttpClient.get": 11,
        "io.ktor.client.HttpClient.HttpClient.post": 12,
        "io.ktor.client.HttpClient.HttpClient.put": 13,
        "io.ktor.client.HttpClient.HttpClient.delete": 14,
        "io.ktor.client.HttpClient.HttpClient.patch": 15,
        "io.ktor.client.HttpClient.HttpClient.submitForm": 17,
        "io.ktor.client.HttpClient.HttpClient.webSocket": 19,
        "io.ktor.client.HttpClient.HttpClient.webSocketSession": 22,
    }


_KTOR_CLIENT_RECEIVER_CASES = [
    (
        "declared_parameter", "a", 6, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        suspend fun a(http: HttpClient) {
            http.patch("https://api.example.com/a")
        }
        ''',
    ),
    (
        "constructor_property", "Service.a", 7, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        class Service(private val http: HttpClient) {
            suspend fun a() {
                http.patch("https://api.example.com/a")
            }
        }
        ''',
    ),
    (
        "lateinit_property", "S.a", 8, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        class S {
            lateinit var http: HttpClient
            suspend fun a() {
                http.patch("https://api.example.com/a")
            }
        }
        ''',
    ),
    (
        "nullable_receiver", "c", 6, "https://api.example.com/c",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        suspend fun c(http: HttpClient?) {
            http?.patch("https://api.example.com/c")
        }
        ''',
    ),
    (
        "top_level_declared", "d", 8, "https://api.example.com/d",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        val http: HttpClient = HttpClient()

        suspend fun d() {
            http.patch("https://api.example.com/d")
        }
        ''',
    ),
    (
        "class_property_inferred", "S.a", 8, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        class S {
            private val http = HttpClient()
            suspend fun a() {
                http.patch("https://api.example.com/a")
            }
        }
        ''',
    ),
    (
        "top_level_inferred", "b", 8, "https://api.example.com/b",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient

        val http = HttpClient()

        suspend fun b() {
            http.patch("https://api.example.com/b")
        }
        ''',
    ),
    (
        "alias_import", "a", 7, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.HttpClient as KtorClient

        suspend fun a() {
            val http = KtorClient()
            http.patch("https://api.example.com/a")
        }
        ''',
    ),
    (
        "wildcard_import", "a", 7, "https://api.example.com/a",
        ["HttpClient", "app.HttpClient.HttpClient.patch"],
        '''\
        package app

        import io.ktor.client.*

        suspend fun a() {
            val http = HttpClient()
            http.patch("https://api.example.com/a")
        }
        ''',
    ),
    (
        "fully_qualified", "a", 6, "https://api.example.com/a",
        ["io.ktor.client.HttpClient.patch"],
        '''\
        package app

        val http: io.ktor.client.HttpClient = io.ktor.client.HttpClient()

        suspend fun a() {
            http.patch("https://api.example.com/a")
        }
        ''',
    ),
    (
        "no_import", "a", 5, "https://api.example.com/a",
        ["HttpClient", "app.HttpClient.HttpClient.patch"],
        '''\
        package app

        suspend fun a() {
            val http = HttpClient()
            http.patch("https://api.example.com/a")
        }
        ''',
    ),
]


@pytest.mark.parametrize(
    ("label", "qualname", "line", "detail", "calls", "code"),
    _KTOR_CLIENT_RECEIVER_CASES,
    ids=[case[0] for case in _KTOR_CLIENT_RECEIVER_CASES],
)
def test_ktor_client_receiver_evidence(label, qualname, line, detail, calls, code):
    # T2 ([AB]): the additions key on PR 1's receiver evidence alone -- every
    # typed path (declared parameter, constructor/lateinit property, nullable
    # receiver, inferred local/property, alias, wildcard, fully qualified, no
    # import) classifies `patch` as a write and records the same qualified
    # call name.
    result = _analyze("X.kt", code)
    f = _func(result, qualname)
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "write", "http.patch", line, detail, "PATCH")
    ]
    assert f.calls == calls


def test_ktor_client_constructor_config_block_is_inferred():
    # T3 (Q12): `_constructor_type` sees through a trailing config block --
    # a top-level property, a class property, a function local, a handler
    # local, the block-only form and a comment before the block are all
    # inferred; the `.apply { }` chain is not: `chained.put` has no effect.
    result = _analyze("Application.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.client.plugins.websocket.WebSockets
        import io.ktor.client.plugins.websocket.webSocket
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        val topLevel = HttpClient(CIO) {
            install(WebSockets)
        }

        class Service {
            private val client = HttpClient(CIO) { install(WebSockets) }
            suspend fun a() {
                client.get("https://api.example.com/a")
            }
        }

        fun Application.module() {
            val http = HttpClient(CIO) {
                install(WebSockets)
            }
            val bare = HttpClient { }
            val commented = HttpClient(CIO) /* engine */ { }
            val chained = HttpClient(CIO) { }.apply { }
            routing {
                get("/local") {
                    val inner = HttpClient(CIO) { }
                    inner.patch("https://api.example.com/inner")
                }
                get("/top") {
                    topLevel.webSocket("wss://echo.example.com/top") {
                    }
                }
                http.post("https://api.example.com/post")
                bare.submitForm("https://api.example.com/bare")
                commented.delete("https://api.example.com/commented")
                chained.put("https://api.example.com/chained")
            }
        }
        ''')
    assert [(e.name, e.handler, e.line) for e in result.entry_points] == [
        ("GET /local", "Application.kt::<GET /local>", 30),
        ("GET /top", "Application.kt::<GET /top>", 34),
    ]
    fns = {f.qualname: f for f in result.module.functions}
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["Service.a"].side_effects
    ] == [("http_out", "read", "client.get", 18, "https://api.example.com/a", "GET")]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["module"].side_effects
    ] == [
        ("http_out", "write", "http.post", 38, "https://api.example.com/post", "POST"),
        ("http_out", "write", "bare.submitForm", 39, "https://api.example.com/bare", "submitForm"),
        ("http_out", "write", "commented.delete", 40, "https://api.example.com/commented", "DELETE"),
    ]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /local>"].side_effects
    ] == [("http_out", "write", "inner.patch", 32, "https://api.example.com/inner", "PATCH")]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /top>"].side_effects
    ] == [("http_out", "unknown", "topLevel.webSocket", 35, "wss://echo.example.com/top", "webSocket")]
    assert fns["Service.a"].calls == ["io.ktor.client.HttpClient.HttpClient.get"]
    assert fns["<GET /local>"].calls == ["io.ktor.client.HttpClient.HttpClient.patch"]
    assert fns["<GET /top>"].calls == ["io.ktor.client.HttpClient.HttpClient.webSocket"]
    assert "chained.put" in fns["module"].calls
    sites = fns["module"].call_sites
    assert sites["io.ktor.client.HttpClient.HttpClient.post"] == 38
    assert sites["io.ktor.client.HttpClient.HttpClient.submitForm"] == 39
    assert sites["io.ktor.client.HttpClient.HttpClient.delete"] == 40
    assert sites["chained.put"] == 41


def test_ktor_client_constructor_unwrap_requires_a_trailing_lambda():
    # Mutation pin (t06_af_lambda_not_required): only a trailing lambda is
    # unwrapped -- a second call on a constructor result (`invoke`) is not a
    # constructor call, with or without a lambda of its own.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO

        class Router {
            operator fun invoke(path: String): Router = this
        }

        suspend fun a() {
            val client = HttpClient(CIO)
            val nested = Router()("/api")
            val blocked = Router()("/api") {
            }
            client.patch("https://api.example.com/one")
            nested.patch("https://api.example.com/two")
            blocked.patch("https://api.example.com/three")
        }
        ''')
    f = _func(result, "a")
    assert f.calls == [
        "blocked.patch", "io.ktor.client.HttpClient.HttpClient.patch", "nested.patch",
    ]
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "write", "client.patch", 15, "https://api.example.com/one", "PATCH")
    ]


def test_ktor_client_constructor_unwrap_ignores_a_line_comment():
    # Closure pin (Nit 2): a line comment between the constructor call and a
    # block that starts on the next line is what the grammar produces for
    # `[call_expression, line_comment, annotated_lambda]`; both comment node
    # types are skipped, so the client is still inferred.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO

        suspend fun a() {
            val client = HttpClient(CIO) // engine
            {
            }
            client.get("https://api.example.com/a")
        }
        ''')
    f = _func(result, "a")
    assert f.calls == ["io.ktor.client.HttpClient.HttpClient.get"]
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "read", "client.get", 10, "https://api.example.com/a", "GET")
    ]


def test_ktor_client_untyped_receiver_has_no_effect():
    # T4 (holds today; guards scope): a factory result, an `as` cast and
    # `createClient { }` give the analyzer no receiver type -- every call is
    # recorded, none classified.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.client.plugins.websocket.WebSockets

        fun make(): HttpClient = HttpClient(CIO)

        suspend fun untyped() {
            val made = make()
            made.post("https://api.example.com/made")
            made.patch("https://api.example.com/made")
            made.submitForm("https://api.example.com/made")
            made.webSocket("wss://echo.example.com/made") {
            }
            val cast = made as HttpClient
            cast.patch("https://api.example.com/cast")
            val client = createClient {
                install(WebSockets)
            }
            client.get("/test")
            client.webSocket("/echo") {
            }
        }
        ''')
    assert all(f.side_effects == [] for f in result.module.functions)
    assert sorted(_func(result, "untyped").calls) == [
        "cast.patch", "client.get", "client.webSocket", "createClient", "install",
        "made.patch", "made.post", "made.submitForm", "made.webSocket", "make",
    ]


def test_ktor_client_same_name_project_type_has_no_effect():
    # T5 (holds today; R5 guards scope): this file's own `HttpClient` class
    # shadows the framework type -- none of the five functions gets an effect.
    result = _analyze("X.kt", '''\
        package app

        class HttpClient {
            fun post(u: String) {
            }
            fun patch(u: String) {
            }
            fun webSocket(u: String) {
            }
            fun connect() {
                post("https://api.example.com/self")
                webSocket("wss://echo.example.com/self") {
                }
            }
        }

        fun a() {
            val http = HttpClient()
            http.post("https://api.example.com/post")
            http.patch("https://api.example.com/patch")
            http.webSocket("wss://echo.example.com/ws") {
            }
        }
        ''')
    assert all(f.side_effects == [] for f in result.module.functions)
    assert _func(result, "a").calls == [
        "app.HttpClient.HttpClient.patch", "app.HttpClient.HttpClient.post",
        "app.HttpClient.HttpClient.webSocket",
    ]


def test_ktor_client_server_websockets_have_no_effect():
    # T6 (holds today; guards scope): a server webSocket/webSocketRaw -- bare
    # in `routing { }` or in a `fun Route.x()` group -- is not a client call.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.Route
        import io.ktor.server.routing.get
        import io.ktor.server.websocket.webSocket
        import io.ktor.server.websocket.webSocketRaw

        fun Application.module() {
            routing {
                get("/a") {
                }
                webSocket("/ws") {
                    outgoing.send("x")
                }
                webSocketRaw("/raw") {
                }
                sockets()
            }
        }

        fun Route.sockets() {
            webSocket("/chat") {
            }
        }
        ''')
    assert [(e.name, e.handler, e.line) for e in result.entry_points] == [
        ("GET /a", "X.kt::<GET /a>", 12)
    ]
    assert all(f.side_effects == [] for f in result.module.functions)
    module = _func(result, "module")
    assert all(
        name in module.calls
        for name in (
            "io.ktor.server.websocket.webSocket", "io.ktor.server.websocket.webSocketRaw",
            "outgoing.send", "sockets",
        )
    )
    assert _func(result, "sockets").calls == ["io.ktor.server.websocket.webSocket"]


def test_ktor_client_unix_socket_has_no_effect():
    # T7 (holds today; guards scope): `unixSocket` configures an
    # `HttpRequestBuilder` -- it appears in no table and is never classified;
    # the surrounding `get`s keep their effects.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.client.request.*

        suspend fun a(builder: HttpRequestBuilder) {
            val http = HttpClient(CIO)
            http.get("https://api.example.com/unix") {
                unixSocket("/tmp/app.sock")
            }
            builder.unixSocket("/tmp/other.sock")
            http.unixSocket("/tmp/not-an-api.sock")
            http.get("https://api.example.com/plain")
        }
        ''')
    f = _func(result, "a")
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "read", "http.get", 9, "https://api.example.com/unix", "GET"),
        ("http_out", "read", "http.get", 14, "https://api.example.com/plain", "GET"),
    ]
    assert all(
        name in f.calls
        for name in (
            "unixSocket",
            "app.HttpRequestBuilder.HttpRequestBuilder.unixSocket",
            "io.ktor.client.HttpClient.HttpClient.unixSocket",
        )
    )


_KTOR_CLIENT_DETAIL_CASES = [
    ("plain_literal", '"https://api.example.com/plain"', "https://api.example.com/plain"),
    ("simple_interpolation", '"https://api.example.com/users/$id"', "https://api.example.com/users/$id"),
    ("brace_interpolation", '"https://api.example.com/users/${id + 1}"', "https://api.example.com/users/"),
    ("concatenation", '"https://api.example.com/" + path', ""),
    ("variable", "url", ""),
    ("no_arguments", "", ""),
    ("raw_string", '"""https://api.example.com/raw"""', ""),
    (
        "escape_sequences_as_written",
        '"https://api.example.com/esc\\"aped\\n"',
        'https://api.example.com/esc\\"aped\\n',
    ),
    ("sql_looking_literal", '"DELETE FROM orders"', ""),
    ("labeled_url", 'url = "https://api.example.com/labeled"', "https://api.example.com/labeled"),
    (
        "labeled_host_first_argument",
        'host = "127.0.0.1", port = 8080, path = "/ws"',
        "127.0.0.1",
    ),
    (
        "non_string_first_argument",
        'method = HttpMethod.Get, host = "127.0.0.1", port = 8080, path = "/ws"',
        "",
    ),
]


@pytest.mark.parametrize(
    ("label", "argument", "detail"),
    _KTOR_CLIENT_DETAIL_CASES,
    ids=[case[0] for case in _KTOR_CLIENT_DETAIL_CASES],
)
def test_ktor_client_detail_is_the_first_string_argument(label, argument, detail):
    # T8: the three additions get exactly the detail `post` gets -- PR 1's
    # first-string-argument rule, never evaluated (the R4 gate decides what
    # a SQL-looking first argument yields, and no argument is read for the op).
    code = f'''\
        package app

        import io.ktor.client.HttpClient

        suspend fun shape(http: HttpClient, url: String, path: String, id: Long) {{
            http.post({argument})
            http.patch({argument})
            http.submitForm({argument})
            http.webSocket({argument})
        }}
        '''
    result = _analyze("X.kt", code)
    f = _func(result, "shape")
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "write", "http.post", 6, detail, "POST"),
        ("http_out", "write", "http.patch", 7, detail, "PATCH"),
        ("http_out", "write", "http.submitForm", 8, detail, "submitForm"),
        ("http_out", "unknown", "http.webSocket", 9, detail, "webSocket"),
    ]


def test_ktor_client_detail_with_blocks_and_multiline_arguments():
    # T9: a request-builder block is never read for the op; a labeled first
    # argument on its own line is read like any other.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.request.*
        import io.ktor.http.HttpMethod

        suspend fun shape(http: HttpClient) {
            http.patch("https://api.example.com/x") {
                url("https://other.example.com/y")
                method = HttpMethod.Patch
            }
            http.webSocket("wss://echo.example.com/z") {
                url("wss://other.example.com/w")
            }
            http.submitForm(
                url = "https://oauth2.googleapis.com/token",
                formParameters = parameters { append("a", "b") }
            )
        }
        ''')
    f = _func(result, "shape")
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "write", "http.patch", 8, "https://api.example.com/x", "PATCH"),
        ("http_out", "unknown", "http.webSocket", 12, "wss://echo.example.com/z", "webSocket"),
        ("http_out", "write", "http.submitForm", 15, "https://oauth2.googleapis.com/token", "submitForm"),
    ]


def test_ktor_client_unevaluated_calls_and_shared_tables():
    # T10 (holds today; guards scope): head/options/query/request/prepareGet/
    # preparePost are recorded, never classified; a request-builder block is
    # not read (`get` stays a read of its first argument); other JVM clients
    # keep the shared tables -- RestClient.patch no effect, RestClient.post
    # a write.
    result = _analyze("X.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.request.*
        import org.springframework.web.client.RestClient

        class S(private val rest: RestClient) {
            suspend fun a(http: HttpClient) {
                http.head("https://api.example.com/h")
                http.options("https://api.example.com/o")
                http.query("https://api.example.com/q")
                http.request {
                    url("https://api.example.com/r")
                    method = HttpMethod.Patch
                }
                http.prepareGet("https://api.example.com/pg")
                http.preparePost("https://api.example.com/pp") {
                    method = HttpMethod.Put
                }
                http.get("https://api.example.com/g") {
                    method = HttpMethod.Patch
                    url("https://other.example.com/y")
                }
                rest.patch("https://api.example.com/rest")
                rest.post("https://api.example.com/rest")
            }
        }
        ''')
    f = _func(result, "S.a")
    assert [(e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in f.side_effects] == [
        ("http_out", "read", "http.get", 20, "https://api.example.com/g", "GET"),
        ("http_out", "write", "rest.post", 25, "https://api.example.com/rest", "POST"),
    ]
    assert all(
        name in f.calls
        for name in (
            "io.ktor.client.HttpClient.HttpClient.head",
            "io.ktor.client.HttpClient.HttpClient.options",
            "io.ktor.client.HttpClient.HttpClient.query",
            "io.ktor.client.HttpClient.HttpClient.request",
            "io.ktor.client.HttpClient.HttpClient.prepareGet",
            "io.ktor.client.HttpClient.HttpClient.preparePost",
            "org.springframework.web.client.RestClient.RestClient.patch",
        )
    )


def test_ktor_client_effects_reach_flows(tmp_path):
    # T11: the whole pipeline -- a config-block client (Q12) feeding Ktor
    # handlers; `run_analysis` returns entry points sorted by name, and each
    # write's flow risk, reasons and effect steps.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.client.HttpClient
        import io.ktor.client.engine.cio.CIO
        import io.ktor.client.plugins.websocket.WebSockets
        import io.ktor.client.plugins.websocket.webSocket
        import io.ktor.client.request.*
        import io.ktor.server.application.Application
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            val http = HttpClient(CIO) {
                install(WebSockets)
            }
            routing {
                get("/pay") {
                    http.post("https://payments.example.com/charge")
                }
                get("/patch") {
                    http.patch("https://payments.example.com/charge")
                }
                get("/form") {
                    http.submitForm("/internal/notify", formParameters = parameters { append("a", "b") })
                }
                get("/ws") {
                    http.webSocket("wss://echo.example.com/ws") {
                    }
                }
                get("/nothing") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    assert [(e.name, e.handler, e.line) for e in analysis.entry_points] == [
        ("GET /form", "Application.kt::<GET /form>", 23),
        ("GET /nothing", "Application.kt::<GET /nothing>", 30),
        ("GET /patch", "Application.kt::<GET /patch>", 20),
        ("GET /pay", "Application.kt::<GET /pay>", 17),
        ("GET /ws", "Application.kt::<GET /ws>", 26),
    ]
    fns = {f.qualname: f for f in _mod(analysis, "Application.kt").functions}
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /pay>"].side_effects
    ] == [("http_out", "write", "http.post", 18, "https://payments.example.com/charge", "POST")]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /patch>"].side_effects
    ] == [("http_out", "write", "http.patch", 21, "https://payments.example.com/charge", "PATCH")]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /form>"].side_effects
    ] == [("http_out", "write", "http.submitForm", 24, "/internal/notify", "submitForm")]
    assert [
        (e.kind, e.op, e.call, e.line, e.detail, e.verb) for e in fns["<GET /ws>"].side_effects
    ] == [("http_out", "unknown", "http.webSocket", 27, "wss://echo.example.com/ws", "webSocket")]
    assert fns["<GET /nothing>"].side_effects == []
    assert fns["module"].side_effects == []
    assert {f.id: f.risk for f in analysis.flows} == {
        "get-form": "low_risk_write",
        "get-nothing": "read_only",
        "get-patch": "high_risk",
        "get-pay": "high_risk",
        "get-ws": "low_risk_write",
    }
    flows = {f.id: f for f in analysis.flows}
    info = (
        "info",
        "writes data but no authentication middleware or check was detected -- verify access control",
    )
    assert [(r.level, r.text, r.where) for r in flows["get-pay"].reasons] == [
        ("high_risk", "sends data to an external service (payments.example.com)", "Application.kt:18"),
        ("info", info[1], "Application.kt:17"),
    ]
    assert [(r.level, r.text, r.where) for r in flows["get-patch"].reasons] == [
        ("high_risk", "sends data to an external service (payments.example.com)", "Application.kt:21"),
        ("info", info[1], "Application.kt:20"),
    ]
    assert [(r.level, r.text, r.where) for r in flows["get-form"].reasons] == [
        ("low_risk_write", "calls the app's own API", "Application.kt:24"),
        ("info", info[1], "Application.kt:23"),
    ]
    assert [(r.level, r.text, r.where) for r in flows["get-ws"].reasons] == [
        ("low_risk_write", "outbound HTTP call with an unknown method (http.webSocket)", "Application.kt:27"),
        ("info", info[1], "Application.kt:26"),
    ]
    assert [(r.level, r.text, r.where) for r in flows["get-nothing"].reasons] == []
    assert [(s.line, s.label, s.risk) for s in flows["get-pay"].steps if s.kind == "effect"] == [
        (18, "sends to payments.example.com", "high_risk")
    ]
    assert [(s.line, s.label, s.risk) for s in flows["get-patch"].steps if s.kind == "effect"] == [
        (21, "sends to payments.example.com", "high_risk")
    ]
    assert [(s.line, s.label, s.risk) for s in flows["get-form"].steps if s.kind == "effect"] == [
        (24, "sends to own API (relative URL)", "low_risk_write")
    ]
    assert [(s.line, s.label, s.risk) for s in flows["get-ws"].steps if s.kind == "effect"] == [
        (27, "calls echo.example.com", "low_risk_write")
    ]


# PR 2 Task 7: the `ktor` framework tag. A file is tagged when an import path
# starts `io.ktor.` (explicit or wildcard) or the discovery walked a routing
# root; the root-manifest scan (`fw_detect.from_manifests`) recognizes the
# `io.ktor` marker in pom.xml / build.gradle / build.gradle.kts at the project
# root. These are also `from_manifests`' first tests.


def test_ktor_framework_import_only_explicit():
    result = _analyze("import_explicit_client.kt", '''\
        package app.client

        import io.ktor.client.HttpClient
        import io.ktor.client.call.body
        import io.ktor.client.request.get

        suspend fun fetchName(http: HttpClient): String = http.get("https://example.com/name").body()
        ''')
    assert result.frameworks == {"ktor"}, "import_explicit_client"
    assert [(e.method, e.path) for e in result.entry_points] == [], "import_explicit_client"
    assert result.module.parse_error is None, "import_explicit_client"

    result = _analyze("import_alias.kt", '''\
        package app

        import io.ktor.client.request.get as httpGet
        import io.ktor.client.statement.HttpResponse

        suspend fun ping(client: HttpClient, url: String): HttpResponse = client.httpGet(url)
        ''')
    assert result.frameworks == {"ktor"}, "import_alias"
    assert [(e.method, e.path) for e in result.entry_points] == [], "import_alias"
    assert result.module.parse_error is None, "import_alias"

    result = _analyze("import_utility_only.kt", '''\
        package app.util

        import io.ktor.util.logging.Logger
        import io.ktor.utils.io.core.ByteReadPacket

        class WireLog(val log: Logger, val head: ByteReadPacket)
        ''')
    assert result.frameworks == {"ktor"}, "import_utility_only"
    assert [(e.method, e.path) for e in result.entry_points] == [], "import_utility_only"
    assert result.module.parse_error is None, "import_utility_only"


def test_ktor_framework_import_only_wildcard():
    result = _analyze("import_wildcard_server.kt", '''\
        package app

        import io.ktor.server.application.*
        import io.ktor.server.response.*

        fun Application.customerModule() {
            // This file installs plugins only; its routes live in Routes.kt.
        }
        ''')
    assert result.frameworks == {"ktor"}, "import_wildcard_server"
    assert [(e.method, e.path) for e in result.entry_points] == [], "import_wildcard_server"
    assert result.module.parse_error is None, "import_wildcard_server"


def test_ktor_framework_routing_root_only():
    result = _analyze("routing_only_no_import.kt", '''\
        package app

        fun Application.module() {
            routing {
                get("/health") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    assert result.frameworks == {"ktor"}, "routing_only_no_import"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/health")], "routing_only_no_import"
    assert result.module.parse_error is None, "routing_only_no_import"

    result = _analyze("routing_root_in_bootstrap.kt", '''\
        package app

        fun main() {
            embeddedServer(Netty, port = 8080) {
                routing {
                    get("/") {
                        call.respondText("hello")
                    }
                }
            }.start(wait = true)
        }
        ''')
    assert result.frameworks == {"ktor"}, "routing_root_in_bootstrap"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/")], "routing_root_in_bootstrap"
    assert result.module.parse_error is None, "routing_root_in_bootstrap"

    result = _analyze("routing_root_navigation.kt", '''\
        package app

        fun Application.setup() {
            application.routing {
                get("/nav") {
                    call.respondText("nav")
                }
            }
        }
        ''')
    assert result.frameworks == {"ktor"}, "routing_root_navigation"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/nav")], "routing_root_navigation"
    assert result.module.parse_error is None, "routing_root_navigation"

    result = _analyze("routing_root_named_lambda.kt", '''\
        package app

        fun Application.setup() {
            routing(build = {
                get("/named") {
                    call.respondText("named")
                }
            })
        }
        ''')
    assert result.frameworks == {"ktor"}, "routing_root_named_lambda"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/named")], "routing_root_named_lambda"
    assert result.module.parse_error is None, "routing_root_named_lambda"


def test_ktor_framework_routing_root_without_routes():
    result = _analyze("routing_root_empty.kt", '''\
        package app

        fun Application.module() {
            routing {
            }
        }
        ''')
    assert result.frameworks == {"ktor"}, "routing_root_empty"
    assert [(e.method, e.path) for e in result.entry_points] == [], "routing_root_empty"
    assert result.module.parse_error is None, "routing_root_empty"


def test_ktor_framework_group_roots():
    result = _analyze("group_only_uncalled.kt", '''\
        package app

        fun Route.apiRoutes() {
            get("/items") {
                call.respondText("[]")
            }
        }
        ''')
    assert result.frameworks == {"ktor"}, "group_only_uncalled"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/items")], "group_only_uncalled"
    assert result.module.parse_error is None, "group_only_uncalled"

    result = _analyze("group_called_from_root.kt", '''\
        package app

        fun Application.module() {
            routing {
                apiRoutes()
            }
        }

        fun Route.apiRoutes() {
            get("/items") {
                call.respondText("[]")
            }
        }
        ''')
    assert result.frameworks == {"ktor"}, "group_called_from_root"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/items")], "group_called_from_root"
    assert result.module.parse_error is None, "group_called_from_root"


def test_ktor_framework_near_misses_have_no_tag():
    result = _analyze("import_prefix_lookalikes.kt", '''\
        package app

        import com.example.io.ktorx.Thing
        import com.example.io.ktor.shim.Tool
        import io.ktorx.Other

        class Holder(val thing: Thing, val tool: Tool, val other: Other)
        ''')
    assert result.frameworks == set(), "import_prefix_lookalikes"
    assert [(e.method, e.path) for e in result.entry_points] == [], "import_prefix_lookalikes"
    assert result.module.parse_error is None, "import_prefix_lookalikes"

    result = _analyze("package_only.kt", '''\
        package io.ktor.demo

        class Greeter(val name: String)
        ''')
    assert result.frameworks == set(), "package_only"
    assert [(e.method, e.path) for e in result.entry_points] == [], "package_only"
    assert result.module.parse_error is None, "package_only"

    result = _analyze("comment_and_string_only.kt", '''\
        package app

        // import io.ktor.server.application.*
        /* import io.ktor.server.routing.* */

        /**
         * Seen with `import io.ktor.client.request.get` in older samples.
         */
        class Note(val text: String = "import io.ktor.server.application.Application")
        ''')
    assert result.frameworks == set(), "comment_and_string_only"
    assert [(e.method, e.path) for e in result.entry_points] == [], "comment_and_string_only"
    assert result.module.parse_error is None, "comment_and_string_only"

    result = _analyze("plain_kotlin.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert result.frameworks == set(), "plain_kotlin"
    assert [(e.method, e.path) for e in result.entry_points] == [], "plain_kotlin"
    assert result.module.parse_error is None, "plain_kotlin"

    result = _analyze("routing_word_without_root.kt", '''\
        package app

        class Router(val routing: Boolean) {
            fun route(path: String): String = path
        }

        fun describe(routing: Router): String = "${routing.route("/")}"
        ''')
    assert result.frameworks == set(), "routing_word_without_root"
    assert [(e.method, e.path) for e in result.entry_points] == [], "routing_word_without_root"
    assert result.module.parse_error is None, "routing_word_without_root"

    result = _analyze("group_bodyless_interface_member.kt", '''\
        package app

        interface Routing {
            fun Route.apiRoutes()
        }
        ''')
    assert result.frameworks == set(), "group_bodyless_interface_member"
    assert [(e.method, e.path) for e in result.entry_points] == [], "group_bodyless_interface_member"
    assert result.module.parse_error is None, "group_bodyless_interface_member"


def test_ktor_framework_gradle_script_as_source_has_no_file_tag():
    result = _analyze("build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "2.0.21"
            id("io.ktor") version "3.6.2"
        }

        group = "com.example"
        version = "1.0.0"

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("io.ktor:ktor-server-core:3.6.2")
            implementation("io.ktor:ktor-server-netty:3.6.2")
            testImplementation("io.ktor:ktor-server-test-host:3.6.2")
        }
        ''')
    assert result.frameworks == set(), "gradle_script_as_source"
    assert [(e.method, e.path) for e in result.entry_points] == [], "gradle_script_as_source"
    assert result.module.parse_error is None, "gradle_script_as_source"


def test_ktor_framework_spring_tag_is_unchanged():
    result = _analyze("spring_only.kt", '''\
        package app.api

        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class PingController {
            @GetMapping("/ping")
            fun ping(): String = "pong"
        }
        ''')
    assert result.frameworks == {"spring"}, "spring_only"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/ping")], "spring_only"
    assert result.module.parse_error is None, "spring_only"


def test_ktor_framework_spring_and_ktor_in_one_file():
    result = _analyze("spring_and_ktor_one_file.kt", '''\
        package app.api

        import io.ktor.client.HttpClient
        import io.ktor.client.request.get
        import io.ktor.client.request.post
        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class SyncController(val http: HttpClient) {
            @GetMapping("/sync")
            suspend fun sync(): String {
                http.post("https://example.com/sync")
                return "ok"
            }
        }
        ''')
    assert result.frameworks == {"ktor", "spring"}, "spring_and_ktor_one_file"
    assert [(e.method, e.path) for e in result.entry_points] == [("GET", "/sync")], "spring_and_ktor_one_file"
    assert result.module.parse_error is None, "spring_and_ktor_one_file"


def test_ktor_framework_manifest_build_gradle_kts(tmp_path):
    root = tmp_path / "manifest_only_gradle_kts"
    root.mkdir()
    _write(root, "build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "2.0.21"
            id("io.ktor") version "3.6.2"
        }

        group = "com.example"
        version = "1.0.0"

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("io.ktor:ktor-server-core:3.6.2")
            implementation("io.ktor:ktor-server-netty:3.6.2")
            testImplementation("io.ktor:ktor-server-test-host:3.6.2")
        }
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == {"ktor"}, "manifest_only_gradle_kts"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor"], "manifest_only_gradle_kts"
    assert sorted(m.path for m in analysis.modules) == ["App.kt", "build.gradle.kts"], "manifest_only_gradle_kts"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_only_gradle_kts"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "manifest_only_gradle_kts"


def test_ktor_framework_manifest_gradle_and_pom(tmp_path):
    root = tmp_path / "manifest_gradle_groovy"
    root.mkdir()
    _write(root, "build.gradle", '''\
        plugins {
            id 'org.jetbrains.kotlin.jvm' version '2.0.21'
        }

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation 'io.ktor:ktor-server-netty:3.6.2'
            implementation 'io.ktor:ktor-server-core:3.6.2'
        }
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == {"ktor"}, "manifest_gradle_groovy"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor"], "manifest_gradle_groovy"
    assert sorted(m.path for m in analysis.modules) == ["App.kt"], "manifest_gradle_groovy"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_gradle_groovy"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "manifest_gradle_groovy"

    root = tmp_path / "manifest_pom"
    root.mkdir()
    _write(root, "pom.xml", '''\
        <?xml version="1.0" encoding="UTF-8"?>
        <project xmlns="http://maven.apache.org/POM/4.0.0">
            <modelVersion>4.0.0</modelVersion>
            <groupId>com.example</groupId>
            <artifactId>app</artifactId>
            <version>1.0.0</version>
            <dependencies>
                <dependency>
                    <groupId>io.ktor</groupId>
                    <artifactId>ktor-server-netty</artifactId>
                    <version>3.6.2</version>
                </dependency>
            </dependencies>
        </project>
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == {"ktor"}, "manifest_pom"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor"], "manifest_pom"
    assert sorted(m.path for m in analysis.modules) == ["App.kt"], "manifest_pom"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_pom"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "manifest_pom"


def test_ktor_framework_manifest_client_dependency_only(tmp_path):
    root = tmp_path / "manifest_client_dependency_only"
    root.mkdir()
    _write(root, "build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "2.0.21"
        }

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("io.ktor:ktor-client-cio:3.6.2")
        }
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == {"ktor"}, "manifest_client_dependency_only"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor"], "manifest_client_dependency_only"
    assert sorted(m.path for m in analysis.modules) == ["App.kt", "build.gradle.kts"], "manifest_client_dependency_only"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_client_dependency_only"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "manifest_client_dependency_only"


def test_ktor_framework_subproject_manifest_is_not_read(tmp_path):
    root = tmp_path / "subproject_manifest_not_read"
    (root / "sub" / "app").mkdir(parents=True)
    _write(root / "sub" / "app", "build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "2.0.21"
            id("io.ktor") version "3.6.2"
        }

        group = "com.example"
        version = "1.0.0"

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("io.ktor:ktor-server-core:3.6.2")
            implementation("io.ktor:ktor-server-netty:3.6.2")
            testImplementation("io.ktor:ktor-server-test-host:3.6.2")
        }
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == set(), "subproject_manifest_not_read"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == [], "subproject_manifest_not_read"
    assert sorted(m.path for m in analysis.modules) == [
        "App.kt",
        "sub/app/build.gradle.kts",
    ], "subproject_manifest_not_read"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "subproject_manifest_not_read"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "subproject_manifest_not_read"


def test_ktor_framework_settings_file_is_not_a_manifest(tmp_path):
    root = tmp_path / "settings_file_is_not_a_manifest"
    root.mkdir()
    _write(root, "settings.gradle.kts", '''\
        rootProject.name = "app"

        // io.ktor versions come from gradle/libs.versions.toml
        ''')
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == set(), "settings_file_is_not_a_manifest"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == [], "settings_file_is_not_a_manifest"
    assert sorted(m.path for m in analysis.modules) == ["App.kt", "settings.gradle.kts"], "settings_file_is_not_a_manifest"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "settings_file_is_not_a_manifest"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "settings_file_is_not_a_manifest"


def test_ktor_framework_manifest_without_ktor(tmp_path):
    root = tmp_path / "manifest_spring_only"
    (root / "src").mkdir(parents=True)
    _write(root, "build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "1.9.25"
            id("org.springframework.boot") version "3.3.4"
        }

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("org.springframework.boot:spring-boot-starter-web")
        }
        ''')
    _write(root / "src", "PingController.kt", '''\
        package app.api

        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class PingController {
            @GetMapping("/ping")
            fun ping(): String = "pong"
        }
        ''')
    assert fw_detect.from_manifests(root) == {"spring"}, "manifest_spring_only"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["spring"], "manifest_spring_only"
    assert sorted(m.path for m in analysis.modules) == [
        "build.gradle.kts",
        "src/PingController.kt",
    ], "manifest_spring_only"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_spring_only"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [
        ("src/PingController.kt", "GET", "/ping"),
    ], "manifest_spring_only"

    root = tmp_path / "no_manifest_no_ktor"
    root.mkdir()
    _write(root, "App.kt", '''\
        package app.model

        data class Order(val id: Long, val total: Int)
        ''')
    assert fw_detect.from_manifests(root) == set(), "no_manifest_no_ktor"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == [], "no_manifest_no_ktor"
    assert sorted(m.path for m in analysis.modules) == ["App.kt"], "no_manifest_no_ktor"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "no_manifest_no_ktor"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [], "no_manifest_no_ktor"


def test_ktor_framework_summary_unions_files_and_manifests(tmp_path):
    root = tmp_path / "mixed_files_no_manifest"
    (root / "src").mkdir(parents=True)
    _write(root / "src", "PingController.kt", '''\
        package app.api

        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class PingController {
            @GetMapping("/ping")
            fun ping(): String = "pong"
        }
        ''')
    _write(root / "src", "Routes.kt", '''\
        package app

        fun Application.module() {
            routing {
                get("/health") {
                    call.respondText("ok")
                }
            }
        }
        ''')
    assert fw_detect.from_manifests(root) == set(), "mixed_files_no_manifest"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor", "spring"], "mixed_files_no_manifest"
    assert sorted(m.path for m in analysis.modules) == [
        "src/PingController.kt",
        "src/Routes.kt",
    ], "mixed_files_no_manifest"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "mixed_files_no_manifest"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [
        ("src/PingController.kt", "GET", "/ping"),
        ("src/Routes.kt", "GET", "/health"),
    ], "mixed_files_no_manifest"

    root = tmp_path / "manifest_plus_files_union"
    (root / "src").mkdir(parents=True)
    _write(root, "build.gradle.kts", '''\
        plugins {
            kotlin("jvm") version "2.0.21"
            id("io.ktor") version "3.6.2"
        }

        group = "com.example"
        version = "1.0.0"

        repositories {
            mavenCentral()
        }

        dependencies {
            implementation("io.ktor:ktor-server-core:3.6.2")
            implementation("io.ktor:ktor-server-netty:3.6.2")
            testImplementation("io.ktor:ktor-server-test-host:3.6.2")
        }
        ''')
    _write(root / "src", "PingController.kt", '''\
        package app.api

        import org.springframework.web.bind.annotation.GetMapping
        import org.springframework.web.bind.annotation.RestController

        @RestController
        class PingController {
            @GetMapping("/ping")
            fun ping(): String = "pong"
        }
        ''')
    _write(root / "src", "Client.kt", '''\
        package app.client

        import io.ktor.client.HttpClient
        import io.ktor.client.call.body
        import io.ktor.client.request.get

        suspend fun fetchName(http: HttpClient): String = http.get("https://example.com/name").body()
        ''')
    assert fw_detect.from_manifests(root) == {"ktor"}, "manifest_plus_files_union"
    analysis = run_analysis(root)
    assert analysis.summary.frameworks == ["ktor", "spring"], "manifest_plus_files_union"
    assert sorted(m.path for m in analysis.modules) == [
        "build.gradle.kts",
        "src/Client.kt",
        "src/PingController.kt",
    ], "manifest_plus_files_union"
    assert {m.path: m.parse_error for m in analysis.modules if m.parse_error} == {}, "manifest_plus_files_union"
    assert sorted((e.file, e.method, e.path) for e in analysis.entry_points) == [
        ("src/PingController.kt", "GET", "/ping"),
    ], "manifest_plus_files_union"


# ---------------------------------------------------------------------------
# PR 2 Task 8: the Ktor parser-coverage guard. On a file whose ORIGINAL parse
# has errors, a report-only lexical scan over quote-preserving text names the
# lost literal-path verb lines of visible `routing` / `fun Route.…` regions
# and appends the coarse path-less clause. Every test pins the entry inventory
# as well as the exact `parse_error` string: a suffix alone could pass if the
# guard changed what is emitted. P and C are exactly the design's strings.
# ---------------------------------------------------------------------------

_KTOR_GUARD_P = "tree-sitter reported syntax errors; parsed partially"
_KTOR_GUARD_C = "; Ktor routes without a path literal in this file were not checked"

# A lines 1-10: the surviving root (issue #25, measured S9) and the blank line.
_KTOR_GUARD_A_HEAD = (
    "package app\n"
    "\n"
    "fun Application.first() {\n"
    "    routing {\n"
    '        get("/kept") {\n'
    '            call.respondText("kept")\n'
    "        }\n"
    "    }\n"
    "}\n"
    "\n"
)
_KTOR_GUARD_A = _KTOR_GUARD_A_HEAD + (
    "fun Application.second() {\n"
    "    routing {\n"
    '        val name = "x"\n'
    '        get("/lost") {\n'
    '            call.respondText("lost")\n'
    "        }\n"
    "    }\n"
    "}\n"
)


def _ktorg_entries(result):
    return [(e.method, e.path, e.line) for e in result.entry_points]


def test_ktor_guard_issue25_lost_after_survivor():
    # Fixture A (measured S9): the first `routing` survives and emits /kept;
    # a `val` line before the verb in the second region swallows it. The
    # guard names the verb's line, not the region's.
    result = _analyze("Routes.kt", _KTOR_GUARD_A)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_context_lost_after_survivor():
    # Fixture B (measured S10): A with a `context(...)` line before the
    # second declaration. Same lines and exact string under LF and BOM+CRLF
    # (the analyzer drops the BOM; coordinates count LF, not CRLF pairs).
    body = _KTOR_GUARD_A_HEAD + (
        "context(_: KaSession)\n"
        "fun Application.second() {\n"
        "    routing {\n"
        '        get("/lost") {\n'
        '            call.respondText("lost")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    for text in (body, "\ufeff" + body.replace("\n", "\r\n")):
        result = _analyze("Routes.kt", text)
        assert result.module.parse_error == (
            _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
        )
        assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_openapi_nested_builder_val():
    # Fixture D1 (the official openapi shape, minimized): a `val` line inside
    # a NESTED `route` under `authenticate`, then the verb -- the measured
    # issue-#25 trigger. A KDoc alone does not reproduce the loss.
    body = _KTOR_GUARD_A_HEAD + (
        "fun Application.second() {\n"
        "    routing {\n"
        '        authenticate("auth-oauth-google") {\n'
        '            route("/users") {\n'
        "                val list = mutableListOf<User>()\n"
        '                get("/{id}") {\n'
        "                    call.respond(list)\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Routing.kt", body)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 16)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_filelisting_group():
    # Fixture E (the filelisting group shape): a `fun Route.x()` group whose
    # body is a parse-error region. The named line is the verb's line, not
    # the declaration's; both receiver spellings behave identically.
    for header in (
        "fun Route.listing(folder: File) {",
        "fun io.ktor.server.routing.Route.listing(folder: File) {",
    ):
        body = _KTOR_GUARD_A_HEAD + (
            header + "\n"
            '    val pathParameterName = "folder"\n'
            '    val dateFormat = "yyyy-MM-dd"\n'
            '    get("{$pathParameterName...}") {\n'
            '        call.respondText("lost")\n'
            "    }\n"
            "}\n"
        )
        result = _analyze("Listing.kt", body)
        assert result.module.parse_error == (
            _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
        )
        assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_unsupported_shapes():
    # Fixture F (measured S7): qualified, commented, string, typed, regex,
    # websocket and path-less calls are not literal-path markers, so no lost
    # line is named even though the region is visible; the path-less verb is
    # still emitted as `GET /`. The two substitutions are equally not markers.
    body = (
        "package app\n"
        "\n"
        "fun broken( {\n"
        "}\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        // get("/comment") { call.respondText("c") }\n'
        '        /* get("/block") { } */\n'
        '        val s = "get(\\"/string\\") { }"\n'
        '        client.get("/qualified")\n'
        '        get<String>("/typed") {\n'
        "        }\n"
        '        get(".*".toRegex()) {\n'
        "        }\n"
        '        webSocket("/ws") {\n'
        "        }\n"
        "        get {\n"
        '            call.respondText("pathless")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    concat = body.replace('get(".*".toRegex()) {', 'get("/a" + value) {')
    gap = body.replace(
        'client.get("/qualified")', 'client /* gap */ ?.get("/qualified")'
    )
    result = _analyze("Broken.kt", body)
    assert result.module.parse_error == _KTOR_GUARD_P + _KTOR_GUARD_C
    assert _ktorg_entries(result) == [("GET", "/", 18)]
    concat_result = _analyze("Broken.kt", concat)
    assert concat_result.module.parse_error == _KTOR_GUARD_P + _KTOR_GUARD_C
    assert _ktorg_entries(concat_result) == [
        ("GET", '/<"/a" + value>', 14),
        ("GET", "/", 18),
    ]
    gap_result = _analyze("Broken.kt", gap)
    assert gap_result.module.parse_error == _KTOR_GUARD_P + _KTOR_GUARD_C
    assert _ktorg_entries(gap_result) == [("GET", "/", 18)]


def test_ktor_guard_httpbin_survivor_request_frames():
    # Fixture G: a surviving region in an error file. A verb lambda is a
    # request frame, unknown braces are opaque, and a `routing` inside a
    # handler cannot re-enable root search -- so only /outer is emitted and
    # no lost line is named despite the visible literal verbs.
    body = (
        "package app\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/outer") {\n'
        "            respond {\n"
        '                get("/inner") { }\n'
        "                routing {\n"
        '                    get("/fake-root") { }\n'
        "                }\n"
        "            }\n"
        "        }\n"
        "        transform {\n"
        '            get("/unknown") { }\n'
        "        }\n"
        "    }\n"
        "}\n"
        "}\n"
    )
    result = _analyze("Httpbin.kt", body)
    assert result.module.parse_error == _KTOR_GUARD_P + _KTOR_GUARD_C
    assert _ktorg_entries(result) == [("GET", "/outer", 5)]


def test_ktor_guard_no_region():
    # Fixture H: an error file with no visible routing region -- another
    # framework's `get`, and `routing` only inside strings and a comment --
    # appends nothing beyond the parse-error prefix.
    body = (
        "package app\n"
        "\n"
        "fun clientCode() {\n"
        '    get("/other-framework")\n'
        '    val text = """routing { get("/not-code") {} }"""\n'
        '    val template = "${render("routing { get(\\"/also-not-code\\") {} }")}"\n'
        '    // routing { get("/comment") {} }\n'
        "}\n"
        "}\n"
    )
    result = _analyze("Client.kt", body)
    assert result.module.parse_error == _KTOR_GUARD_P
    assert _ktorg_entries(result) == []


def test_ktor_guard_clean_literal_pathless_and_template():
    # Fixtures I (measured S6) and J (measured S8): clean parses append
    # nothing -- the gate is the original parse flag, never the notes.
    clean_i = (
        "package app\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/x") {\n'
        '            call.respondText("x")\n'
        "        }\n"
        "        get {\n"
        '            call.respondText("y")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    i_result = _analyze("I.kt", clean_i)
    assert i_result.module.parse_error is None
    assert _ktorg_entries(i_result) == [("GET", "/x", 5), ("GET", "/", 8)]
    clean_j = (
        "package app\n"
        "\n"
        "fun Application.module() {\n"
        '    val base = "/api"\n'
        "    routing {\n"
        '        get(base + "/concat") {\n'
        "        }\n"
        '        get("/tpl/$id") {\n'
        "        }\n"
        '        get("/plain") {\n'
        "        }\n"
        '        route("/nested") {\n'
        '            post("/inner") {\n'
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    j_result = _analyze("J.kt", clean_j)
    assert j_result.module.parse_error is None
    assert [e.line for e in j_result.entry_points] == [6, 8, 10, 13]


def test_ktor_guard_unclosed_region():
    # A cut off after the verb's closing brace: the region opened on line 12
    # never closes, and markers already seen are still named.
    body = _KTOR_GUARD_A_HEAD + (
        "fun Application.second() {\n"
        "    routing {\n"
        '        val name = "x"\n'
        '        get("/lost") {\n'
        '            call.respondText("lost")\n'
        "        }\n"
    )
    result = _analyze("Unclosed.kt", body)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_builder_context_and_window():
    # Fixture K: builder contexts (controls, `when` arms, `method(...)`),
    # a same-line duplicate, a multiline verb and the five-line display
    # window; the regex-parent body and the `transform` arm are excluded.
    body = (
        "package app\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        val name = "x"\n'
        '        authenticate("api") {\n'
        '            get("/first") { }; post("/same-line") { }\n'
        '            route("/prefix") {\n'
        '                if (ready) get("/if") { }\n'
        '                for (item in items) { query("/for") { } }\n'
        '                while (ready) { get("/while") { } }\n'
        '                do { get("/do") { } } while (ready)\n'
        "            }\n"
        '            route(".*".toRegex()) {\n'
        '                get("/unsupported-parent") { }\n'
        "            }\n"
        "            when (value) {\n"
        "                1 -> method(HttpMethod.Get) { get(\"/when\") { } }\n"
        "                else -> transform { get(\"/not-builder\") { }\n"
        "            }\n"
        "            try {\n"
        "                consume()\n"
        "            } finally {\n"
        "                get(\n"
        '                    """/raw/$name"""\n'
        "                ) { }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Window.kt", body)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + '; 7 Ktor routes not parsed (lines 7, 9, 10, 11, 12, …)' + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == []


def test_ktor_guard_five_lost_lines_show_no_ellipsis():
    # Exactly five lost literal-path verb lines fill the display window, so
    # no ellipsis is added; the sixth lost line turns on `…`. Pins the
    # window boundary against a mutant that ellipsizes already at five.
    body5 = (
        "package app\n"
        "\n"
        "fun Application.first() {\n"
        "    routing {\n"
        '        get("/kept") {\n'
        '            call.respondText("kept")\n'
        "        }\n"
        "    }\n"
        "}\n"
        "\n"
        "fun Application.second() {\n"
        "    routing {\n"
        '        val name = "x"\n'
        '        get("/one") {\n'
        '            call.respondText("one")\n'
        "        }\n"
        '        get("/two") {\n'
        '            call.respondText("two")\n'
        "        }\n"
        '        get("/three") {\n'
        '            call.respondText("three")\n'
        "        }\n"
        '        get("/four") {\n'
        '            call.respondText("four")\n'
        "        }\n"
        '        get("/five") {\n'
        '            call.respondText("five")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    result5 = _analyze("Five.kt", body5)
    assert result5.module.parse_error == (
        _KTOR_GUARD_P + "; 5 Ktor routes not parsed (lines 14, 17, 20, 23, 26)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result5) == [("GET", "/kept", 5)]

    body6 = body5.replace(
        '            call.respondText("five")\n'
        "        }\n",
        '            call.respondText("five")\n'
        "        }\n"
        '        get("/six") {\n'
        '            call.respondText("six")\n'
        "        }\n",
    )
    result6 = _analyze("Six.kt", body6)
    assert result6.module.parse_error == (
        _KTOR_GUARD_P
        + "; 6 Ktor routes not parsed (lines 14, 17, 20, 23, 26, …)"
        + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result6) == [("GET", "/kept", 5)]


def test_ktor_guard_named_navigation_and_annotation():
    # Fixture L: `application.routing(build = { ... })` and an annotated
    # verb. The named line is the verb's line even though the path sits on
    # the next one, and annotation arguments are not statements.
    body = (
        "package app\n"
        "\n"
        "context(_: KaSession)\n"
        "fun Application.module() {\n"
        "    application.routing(build = {\n"
        "        @Trace get(\n"
        '            "/lost",\n'
        "            handler = { respond() }\n"
        "        )\n"
        "    })\n"
        "}\n"
    )
    result = _analyze("Named.kt", body)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 6)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == []


def test_ktor_guard_missing_line_outside_error_span():
    # The nesting-cap fixture plus one extra closing brace: the syntax error
    # is at the end of the file, yet the literal verb the 64-level cap hid
    # (line 67) is still named, after the existing cap notes.
    cut = "/" + "a" * 252 + "<…>"
    body = (
        "fun Application.module() {\n"
        "    routing {\n"
        '    route("' + "a" * 300 + '") {\n'
        + '    route("d") {\n' * 63
        + '    route("d") { get("/unread") { } }\n'
        + '    get("/x") { }\n'
        + "    }\n" * 64
        + "    }\n"
        "}\n"
        "}\n"
    )
    result = _analyze("Deep.kt", body)
    assert result.module.parse_error == (
        _KTOR_GUARD_P
        + "; Ktor routing nested deeper than 64 levels was not read (line 67)"
        + "; Ktor route path truncated to 256 characters (line 68)"
        + "; 1 Ktor route not parsed (line 67)"
        + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", cut, 68)]


def test_ktor_guard_wildcard_imports_before_the_module():
    # Fix round 1: an `import` line at file scope is one declaration unit --
    # path, optional `.*`, optional `as alias` -- and the next line starts a
    # statement head. A `*` that ends an import line is neither operator nor
    # operand, so a module function after a wildcard import keeps its region.
    imports = (
        "import io.ktor.http.*\n"
        "import io.ktor.server.application.*\n"
        "import io.ktor.server.response.*\n"
        "import io.ktor.server.routing.*\n"
        "import kotlinx.coroutines.*\n"
        "import java.time.*\n"
    )
    a_body = _KTOR_GUARD_A[len("package app\n\n"):]
    text1 = "package app\n\n" + imports + a_body
    result = _analyze("Wildcard.kt", text1)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 20)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 11)]

    # The real corpus shape (simulated-slow-server), minimized: wildcard
    # imports last before the function, an `intercept` statement, and a `var`
    # line as the issue-#25 trigger inside `routing`.
    slowserver = (
        "package slowserver\n"
        "\n"
        "import io.ktor.server.application.*\n"
        "import kotlinx.coroutines.*\n"
        "\n"
        "fun Application.main() {\n"
        "    intercept(ApplicationCallPipeline.Plugins) {\n"
        "        delay(2000L)\n"
        "    }\n"
        "    routing {\n"
        "        var requestCount: Int = 0\n"
        '        get("/error") {\n'
        '            call.respondText("x")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    slow_result = _analyze("Application.kt", slowserver)
    assert slow_result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 12)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(slow_result) == []

    # Clean-parse control: the guard never fires on a clean parse, wildcard
    # imports or not.
    clean = text1.replace('        val name = "x"\n', "")
    clean_result = _analyze("Wildcard.kt", clean)
    assert clean_result.module.parse_error is None
    assert _ktorg_entries(clean_result) == [("GET", "/kept", 11), ("GET", "/lost", 19)]

    # A `*` inside a body is unchanged: it still continues the statement on
    # the next line, so a verb inside that continuation is not a marker.
    multiplication = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        val x = a *\n"
        '            get("/continuation") { }\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    coverage = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(multiplication, ktor_guard=True), set()
    )
    assert coverage.lost_count == 1
    assert coverage.first_lost_lines == (5,)

    # M-2: a group header after a wildcard import -- the guard still names
    # the lost verb line and the coarse clause.
    group_body = (
        "package app\n"
        "\n"
        "import io.ktor.server.routing.*\n"
        "\n"
        "private fun Route.listing() {\n"
        '    val name = "x"\n'
        '    get("/lost") { }\n'
        "}\n"
    )
    group_result = _analyze("Listing.kt", group_body)
    assert _ktorg_entries(group_result) == []
    assert group_result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 7)" + _KTOR_GUARD_C
    )


def test_ktor_guard_spring_exclusion_isolated():
    # SPRING_EXCLUSION_LEAK pin, composed at the two seams: A's real
    # parser-error flag and its real emitted Ktor lines, a known-function
    # span list ending before line 19, and `fun gone() = 1` there. The Ktor
    # guard's lost lines must not feed PR 1's next-`fun` exclusion (which
    # would drop the "about 1" note); this tests the seams with controlled
    # spans, not how the parser classifies `gone`.
    body = _KTOR_GUARD_A + "fun gone() = 1\n"
    result = _analyze("Routes.kt", _KTOR_GUARD_A)
    # The real parser-error flag and the real emitted Ktor lines: A genuinely
    # fails to parse, genuinely emits only /kept, and (since the guard) says
    # so -- the composition below tests the two seams, not `analyze`.
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 5)]

    class _Span:
        def __init__(self, line, end_line):
            self.line = line
            self.end_line = end_line

    emitted = {e.line for e in result.entry_points}
    spring = kotlin.KotlinAnalyzer()._guard_suffix(
        body, [_Span(3, 9), _Span(11, 17)], emitted, {}
    )
    ktor = kotlin._ktor_guard_suffix(body, emitted, had_error=True)
    assert _KTOR_GUARD_P + spring + ktor == (
        _KTOR_GUARD_P
        + "; about 1 other declaration not parsed"
        + "; 1 Ktor route not parsed (line 14)"
        + _KTOR_GUARD_C
    )


# Task 8 hostile shapes and budgets (design §6): masking plus the single
# region sweep is O(N) with explicit input-bounded stacks; the pins run at
# the pure scan/mask seam with doubled-size cases and a generous 3-second
# measured ceiling per 1 MiB seam case on this runner.


def test_ktor_guard_wide_linear():
    # 20,000 sibling routing regions: one monotone sweep, a constant live
    # stack, 20,000 lost lines with only the first five retained, and the
    # doubled input staying linear.
    def body_for(regions):
        return "package app\n\n" + "".join(
            'routing {\n    get("/route-%07d") { }\n}\n' % k for k in range(regions)
        )

    body = body_for(20_000)
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(body, ktor_guard=True), set()
    )
    single = time.perf_counter() - start
    assert coverage.has_region
    assert coverage.lost_count == 20_000
    assert coverage.first_lost_lines == (4, 7, 10, 13, 16)
    assert single < 3.0
    start = time.perf_counter()
    doubled = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(body_for(40_000), ktor_guard=True), set()
    )
    double = time.perf_counter() - start
    assert doubled.lost_count == 40_000
    assert double < 6.0
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_wide: 20k={single:.3f}s 40k={double:.3f}s")


def test_ktor_guard_deep_linear():
    # 8,000 nested attributed builder braces admit the deep marker; the
    # paired 8,000 opaque braces reject it. Explicit stacks only.
    depth = 8_000
    builders = (
        "routing {\n"
        + '    route("/d") {\n' * depth
        + '        get("/deep") { }\n'
        + "    }\n" * depth
        + "}\n"
    )
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(builders, ktor_guard=True), set()
    )
    single = time.perf_counter() - start
    assert coverage.has_region
    assert coverage.lost_count == 1
    assert coverage.first_lost_lines == (depth + 2,)
    assert single < 3.0
    opaque = (
        "routing {\n"
        + "    respond {\n" * depth
        + '        get("/deep") { }\n'
        + "    }\n" * depth
        + "}\n"
    )
    start = time.perf_counter()
    opaque_cov = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(opaque, ktor_guard=True), set()
    )
    opaque_t = time.perf_counter() - start
    assert opaque_cov.has_region
    assert opaque_cov.lost_count == 0
    assert opaque_t < 3.0
    doubled = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(
            "routing {\n" + '    route("/d") {\n' * (depth * 2)
            + '        get("/deep") { }\n' + "    }\n" * (depth * 2) + "}\n",
            ktor_guard=True,
        ),
        set(),
    )
    assert doubled.lost_count == 1 and doubled.first_lost_lines == (depth * 2 + 2,)
    print(f"ktor_guard_deep: 8k={single:.3f}s opaque8k={opaque_t:.3f}s")


def test_ktor_guard_open_linear():
    # The first region never closes and sibling-looking openers pile up
    # through EOF: O(N) time, O(D) frames, Q6 and the seen markers kept.
    def text_for(openers):
        return (
            "fun Application.module() {\n"
            "    routing {\n"
            + '        route("/x") {\n' * openers
            + '        get("/lost") { }\n'
        )

    body = text_for(4_000)
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(body, ktor_guard=True), set()
    )
    single = time.perf_counter() - start
    assert coverage.has_region
    assert coverage.lost_count == 1
    assert coverage.first_lost_lines == (4_003,)
    assert kotlin._ktor_guard_suffix(body, set(), had_error=True) == (
        "; 1 Ktor route not parsed (line 4003)" + _KTOR_GUARD_C
    )
    assert single < 3.0
    start = time.perf_counter()
    doubled = kotlin._scan_ktor_guard(
        kotlin.strip_noncode(text_for(8_000), ktor_guard=True), set()
    )
    double = time.perf_counter() - start
    assert doubled.first_lost_lines == (8_003,)
    assert double < 6.0
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_open: 4k={single:.3f}s 8k={double:.3f}s")


def test_ktor_guard_mask_linear():
    # A near-1 MiB raw string of fake roots, a nested comment/template line,
    # and long comment, identifier and annotation runs: one linear masking
    # pass, and the fake roots never open a region.
    chunk = 'routing { get("/fake-root") { /* } */ val t = "${ if (true) 1 else 2 }" }\n'
    rest = (
        "// " + "x" * 200_000 + "\n"
        + "val long = " + "a" * 200_000 + "\n"
        + "@An(" + " ".join(["1"] * 20_000) + ")\n"
    )
    body = 'val text = """\n' + chunk * 8_000 + '"""\n' + rest
    start = time.perf_counter()
    stripped = kotlin.strip_noncode(body, ktor_guard=True)
    single = time.perf_counter() - start
    coverage = kotlin._scan_ktor_guard(stripped, set())
    assert not coverage.has_region
    assert coverage.lost_count == 0
    assert single < 3.0
    start = time.perf_counter()
    kotlin.strip_noncode('val text = """\n' + chunk * 16_000 + '"""\n' + rest, ktor_guard=True)
    double = time.perf_counter() - start
    assert double < 6.0
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_mask: 1MiB={single:.3f}s 2MiB={double:.3f}s")


# ---------------------------------------------------------------------------
# Fix round 2 (session 14): the strict mask's termination and broken-literal
# rules, the scan's bounds, root search outside regions, and the scan's
# statement/string rules. Seam rows call
# `_scan_ktor_guard(strip_noncode(text, ktor_guard=True), set())`.
# ---------------------------------------------------------------------------


def _ktorg_scan(text, emitted=()):
    cov = kotlin._scan_ktor_guard(strip_noncode(text, ktor_guard=True), set(emitted))
    return (cov.has_region, cov.lost_count, cov.first_lost_lines)


def test_ktor_guard_mask_terminates_on_template_division():
    # B1 (Critical): in a `tpl` frame a `/` that starts neither `//` nor `/*`
    # is ONE masked character. The mask call runs in a child process with a
    # timeout so a regression fails instead of hanging the suite; the child
    # imports the same in-tree package (the src root the parent imported,
    # passed as argv[1]) and executes nothing else, offline.
    import subprocess
    import sys

    src_root = str(Path(kotlin.__file__).resolve().parents[3])
    child = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from legacy2mcp.analysis.analyzers import kotlin\n"
        "out = kotlin.strip_noncode('val t = \"${a / b}\"\\n', ktor_guard=True)\n"
        "sys.stdout.write(repr(out))\n"
    )
    try:
        r = subprocess.run(
            [sys.executable, "-c", child, src_root],
            capture_output=True,
            timeout=30,
            check=False,  # r.returncode is asserted below
        )
    except subprocess.TimeoutExpired as err:  # the old infinite loop
        raise AssertionError("strict mask hangs on a template division") from err
    assert r.returncode == 0, r.stderr.decode()
    expected = 'val t = "' + " " * 8 + '"\n'
    assert r.stdout.decode() == repr(expected)
    # End to end: fixture A plus the division line keeps the exact inventory
    # and names the verb's line (the verb moves to line 15).
    text = _KTOR_GUARD_A_HEAD + (
        "fun Application.second() {\n"
        '    val msg = "${n / 2}"\n'
        "    routing {\n"
        '        val name = "x"\n'
        '        get("/lost") {\n'
        '            call.respondText("lost")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text)
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 15)" + _KTOR_GUARD_C
    )
    assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_broken_literal_keeps_the_next_line():
    # B2 (and the verifier's Minor 11): a plain string never crosses a line,
    # on every code path -- the mask's bulk gap hop stops at the first LF so
    # the frame pops there, and at an LF any frames nested inside a plain or
    # char literal pop down to and including it. Raw strings still cross
    # lines.
    body = (
        "fun Application.m() {\n"
        "    routing {\n"
        '        val s = "x\n'
        '        get("/lost") { }\n'
        "    }\n"
        "}\n"
    )
    lines = strip_noncode(body, ktor_guard=True).split("\n")
    assert lines[3] == '        get("     ") { }'
    assert lines[4] == "    }"
    body2 = 'val s = "${broken\nfun Application.m() {\n    routing {\n'
    lines2 = strip_noncode(body2, ktor_guard=True).split("\n")
    assert lines2[1] == "fun Application.m() {"
    assert lines2[2] == "    routing {"
    # C-1: the unwind covers EVERY open plain/char level -- a nested plain
    # inside a template cannot leave the outer frames dangling past the line.
    body3 = 'val s = "a ${"b\nfun Application.m() {\n    routing {\n'
    lines3 = strip_noncode(body3, ktor_guard=True).split("\n")
    assert lines3[1] == "fun Application.m() {"
    assert lines3[2] == "    routing {"
    # C-7: a `\` directly before LF consumes one character and emits one
    # space -- the masked line length matches the source (1:1).
    lines4 = strip_noncode('val s = "x\\\nval t = 1\n', ktor_guard=True).split("\n")
    assert lines4[0] == 'val s = "  '
    assert lines4[1] == "val t = 1"
    # Integration: fixture A with a broken literal on line 13 -- the guard
    # names the verb's line and the inventory is unchanged.
    for broken in ('        val s = "x\n', '        val s = "${x\n'):
        text = _KTOR_GUARD_A_HEAD + (
            "fun Application.second() {\n"
            "    routing {\n"
            + broken
            + '        get("/lost") {\n'
            '            call.respondText("lost")\n'
            "        }\n"
            "    }\n"
            "}\n"
        )
        result = _analyze("Routes.kt", text)
        assert result.module.parse_error == (
            _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 14)" + _KTOR_GUARD_C
        )
        assert _ktorg_entries(result) == [("GET", "/kept", 5)]


def test_ktor_guard_mask_nested_comment_linear():
    # B3: 250,000 nested block-comment openers with no closer between them
    # (about 1 MiB) mask in one linear pass -- no search that restarts per
    # opener -- with the doubled-size check like the existing hostile pins.
    def body_for(openers):
        return "/* a" * openers + "*/"

    start = time.perf_counter()
    strip_noncode(body_for(250_000), ktor_guard=True)
    single = time.perf_counter() - start
    assert single < 3.0
    start = time.perf_counter()
    strip_noncode(body_for(500_000), ktor_guard=True)
    double = time.perf_counter() - start
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_mask_nested: 250k={single:.3f}s 500k={double:.3f}s")


def test_ktor_guard_paren_depth_linear():
    # B4: 8,000 nested parens x 128,000 lines (the design's own depth budget)
    # sweep in linear time -- O(1) access to the top brace frame on every
    # non-continuation LF, measured at the scan seam.
    def text_for(parens):
        return "routing {\n" + "(1\n" * parens + "1\n" * (15 * parens)

    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(strip_noncode(text_for(8_000), ktor_guard=True), set())
    single = time.perf_counter() - start
    assert coverage.has_region and coverage.lost_count == 0
    assert single < 3.0
    start = time.perf_counter()
    kotlin._scan_ktor_guard(strip_noncode(text_for(16_000), ktor_guard=True), set())
    double = time.perf_counter() - start
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_paren_depth: 8k={single:.3f}s 16k={double:.3f}s")


def test_ktor_guard_routing_in_ordinary_lambda():
    # B5 [D Q6]: outside regions root search is ON in every frame, so a
    # visible `routing` inside an ordinary bootstrap lambda or a control
    # body opens a region; inside a region it stays off. A verb's lambda is
    # a handler and a class body never re-enables anything.
    bodies = [
        # I-3a: `application { routing { ... } }`
        (
            (
                "package app\n"
                "\n"
                "fun Application.module() {\n"
                "    application {\n"
                "        routing {\n"
                '            get("/kept") { }\n'
                '            val name = "x"\n'
                '            get("/lost") { }\n'
                "        }\n"
                "    }\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P + "; 2 Ktor routes not parsed (lines 6, 8)" + _KTOR_GUARD_C,
        ),
        # I-3b: `embeddedServer(...) { routing { ... } }` bootstrap
        (
            (
                "package app\n"
                "\n"
                "fun main() {\n"
                "    embeddedServer(Netty, port = 8080) {\n"
                "        routing {\n"
                '            get("/kept") { }\n'
                '            val name = "x"\n'
                '            get("/lost") { }\n'
                "        }\n"
                "    }.start(wait = false)\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P
            + "; about 1 other declaration not parsed"
            + "; 2 Ktor routes not parsed (lines 6, 8)"
            + _KTOR_GUARD_C,
        ),
        # I-3c: `if (flag) { routing { ... } }`
        (
            (
                "package app\n"
                "\n"
                "fun Application.module() {\n"
                "    if (flag) {\n"
                "        routing {\n"
                '            get("/kept") { }\n'
                '            val name = "x"\n'
                '            get("/lost") { }\n'
                "        }\n"
                "    }\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P + "; 2 Ktor routes not parsed (lines 6, 8)" + _KTOR_GUARD_C,
        ),
        # I-3d: `fun Application.module() = module { routing { ... } }`
        (
            (
                "package app\n"
                "\n"
                "fun Application.module() = module {\n"
                "    routing {\n"
                '        get("/kept") { }\n'
                '        val name = "x"\n'
                '        get("/lost") { }\n'
                "    }\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P + "; 2 Ktor routes not parsed (lines 5, 7)" + _KTOR_GUARD_C,
        ),
        # I-3e: a clean region plus a broken declaration elsewhere: the
        # surviving route is emitted, the coarse clause alone is appended.
        (
            (
                "package app\n"
                "\n"
                "fun Application.module() {\n"
                "    application {\n"
                "        routing {\n"
                '            get("/a") { }\n'
                "        }\n"
                "    }\n"
                "}\n"
                "\n"
                "fun broken( {\n"
                "}\n"
            ),
            [("GET", "/a", 6)],
            _KTOR_GUARD_P + "; about 1 other declaration not parsed" + _KTOR_GUARD_C,
        ),
        # R-a: a named lambda argument outside a region is a root.
        (
            (
                "package app\n"
                "\n"
                "fun main() {\n"
                "    embeddedServer(Netty, module = {\n"
                "        routing {\n"
                '            val name = "x"\n'
                '            get("/lost") { }\n'
                "        }\n"
                "    })\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P
            + "; about 1 other declaration not parsed"
            + "; 1 Ktor route not parsed (line 7)"
            + _KTOR_GUARD_C,
        ),
        # R-b: a `when` arm body outside a region admits a root.
        (
            (
                "package app\n"
                "\n"
                "fun Application.module() {\n"
                "    when (flag) {\n"
                "        true -> routing {\n"
                '            val name = "x"\n'
                '            get("/lost") { }\n'
                "        }\n"
                "    }\n"
                "}\n"
            ),
            [],
            _KTOR_GUARD_P + "; 1 Ktor route not parsed (line 7)" + _KTOR_GUARD_C,
        ),
    ]
    for body, entries, expected in bodies:
        result = _analyze("Routes.kt", body)
        assert _ktorg_entries(result) == entries, body[:60]
        assert result.module.parse_error == expected, body[:60]


def test_ktor_guard_scan_string_and_regex_rules():
    # m1: in the strict mask a template expression's nested strings' and
    # comments' delimiters are masked, so the scanner sees ONE string token
    # and a verb line after a raw-in-template line is never swallowed.
    assert _ktorg_scan('routing {\nget("/a ${f("x")}/b") { }\n}\n') == (True, 1, (2,))
    assert _ktorg_scan(
        'routing {\nval t = "a ${"""b"""}"\nget("/lost") { }\n}\n'
    ) == (True, 1, (3,))
    # m2: regex evidence for a `route(...)` builder is exactly what the
    # analyzer's own `_ktor_regex_path` rejects -- every spelling leaves the
    # body opaque, so nothing under it is named.
    for rx in (
        'Regex.fromLiteral(".*")',
        'kotlin.text.Regex(".*")',
        'Regex.Companion.fromLiteral(".*")',
        'Regex(".*")',
        '".*".toRegex()',
    ):
        assert _ktorg_scan('routing {\nroute(%s) {\nget("/x") { }\n}\n}\n' % rx) == (
            True,
            0,
            (),
        ), rx
    # m3: a direct `build = {` argument of a recognized builder call opens a
    # builder body that inherits the region.
    assert _ktorg_scan(
        'routing {\nroute("/p", build = { get("/q") { } })\n}\n'
    ) == (True, 1, (2,))
    assert _ktorg_scan(
        'routing {\nauthenticate(build = { get("/u") { } })\n}\n'
    ) == (True, 1, (2,))
    # C-3: a multi-line raw string nested in a plain string's template is not
    # cut at its first LF -- the lines inside it stay string-masked and the
    # real verb after the literal closes is named (the parser accepts the
    # shape: has_error is False).
    assert _ktorg_scan(
        'routing {\n    val s = "p ${"""q\n    get("/y") { }\n    """}"\n    get("/lost") { }\n}\n'
    ) == (True, 1, (5,))
    # R-d: a regex route spelled with an identifier path and `.toRegex()` is
    # regex evidence without a string literal.
    assert _ktorg_scan(
        'routing {\n    route(pattern.toRegex()) {\n        get("/x") { }\n    }\n}\n'
    ) == (True, 0, ())


def test_ktor_guard_scan_statement_rules():
    # m4: after an operator token the statement continues -- no statement
    # head until `;`, `}` or `->`.
    for op in ("?:", "+", "-"):
        assert _ktorg_scan('routing {\nval a = b\n%s get("/y") { }\n}\n' % op) == (
            True,
            0,
            (),
        ), op
    assert _ktorg_scan('routing {\nval a = foo[\n1\n] + get("/y") { }\n}\n') == (
        True,
        0,
        (),
    )
    # n3 (second guard): a verb preceded by `.`, `?.` or `::` is never a
    # statement head, even when the head flag was re-armed.
    assert _ktorg_scan('routing {\nval x = 1\n.get("/y") { }\n}\n') == (True, 0, ())
    # m5: a lambda inside a control header consumes neither the control's
    # pending body nor its classification.
    for head in ("if (list.any { it }) {", "for (x in xs.filter { }) {"):
        assert _ktorg_scan('routing {\n%s\nget("/x") { }\n}\n}\n' % head) == (
            True,
            1,
            (3,),
        ), head
    # m6: `.` and `?.` clear the pending builder classification.
    for row in (
        'authenticate("x").also { get("/y") { } }',
        'route("/x").let { get("/y") { } }',
    ):
        assert _ktorg_scan("routing {\n%s\n}\n" % row) == (True, 0, ()), row
    # m8: in a `when` frame only a direct arm `->` makes a statement head --
    # no head at frame entry or after an LF.
    assert _ktorg_scan(
        'routing {\nwhen (value) {\nget("/cond") -> 1\n1 -> get("/unbraced") { }\n}\n}\n'
    ) == (True, 1, (4,))
    # C-2: m8's LF rule must not leak into control bodies at arm level --
    # every control body pushed from a `when` frame is builder-shaped.
    assert _ktorg_scan(
        'routing {\n    when (v) {\n        1 -> if (c) {\n            a()\n            get("/x") { }\n        }\n    }\n}\n'
    ) == (True, 1, (5,))
    assert _ktorg_scan(
        'routing {\n    when (v) {\n        1 -> {\n            a()\n            get("/braced") { }\n        }\n    }\n}\n'
    ) == (True, 1, (5,))
    # R-e: `?.` clears the pending builder exactly like `.`.
    assert _ktorg_scan(
        'routing {\n    authenticate("x")?.also { get("/y") { } }\n}\n'
    ) == (True, 0, ())
    # R-f: an arm CONDITION on the line after an unbraced arm is not a
    # statement head (the when frame itself keeps its LF rule).
    assert _ktorg_scan(
        'routing {\n    when (v) {\n        1 -> x\n        get("/cond") -> 2\n    }\n}\n'
    ) == (True, 0, ())


def test_ktor_guard_scan_pins():
    # Pins from the measured table (all hold today; each kills a mutant that
    # survived). P-a uses the correction's chain-broken text; the measured
    # value on this tree is (True, 1, (4,)) for BOTH spellings -- the verb
    # that fires is `get("/real")` on line 4 in each (no verb head exists on
    # lines 2 or 5).
    pins = [
        # P-a: the chain broken after `)` exercises the `.` branch ...
        (
            'routing {\n    buildClient()\n        .get("/qualified") { }\n    get("/real") { }\n}\n',
            (True, 1, (4,)),
        ),
        # ... and the identifier-preceded variant is eaten by `_read_chain`.
        (
            'routing {\n    client\n        .get("/qualified") { }\n    get("/real") { }\n}\n',
            (True, 1, (4,)),
        ),
        (
            'routing {\nget("/outer") {\napp.routing {\nget("/fake") { }\n}\n}\nget("/lost") { }\n}\n',
            (True, 2, (2, 7)),
        ),
        ('routing {\nconsume({ get("/x") { } })\nget("/lost") { }\n}\n', (True, 1, (3,))),
        (
            'routing {\nwhen (value) {\n1 -> {\nget("/braced") { }\n}\n2 -> get("/unbraced") { }\n}\n}\n',
            (True, 2, (4, 6)),
        ),
        ('fun Application.other() {\nget("/a") { }\n}\n', (False, 0, ())),
        ('fun Route.listing() {\nget("/a") { }\n}\n', (True, 1, (2,))),
        ('class Plugin {\nfun Route.routes() {\nget("/a") { }\n}\n}\n', (True, 1, (3,))),
        # C-5: a lambda in a local function's default parameter inside a
        # routing body opens no region (the in-paren FN frame inherits the
        # enclosing region flag, flipped).
        (
            'routing {\n    fun h(init: () -> Unit = { routing { get("/x") { } } }) { }\n    get("/lost") { }\n}\n',
            (True, 1, (3,)),
        ),
        # M-1: a LOCAL `fun Route.x()` is not a group.
        (
            'fun Application.module() {\n    fun Route.local() {\n        get("/a") { }\n    }\n}\n',
            (False, 0, ()),
        ),
        # M-3: an escaped quote inside a verb's path is still ONE string
        # token.
        ('routing {\n    get("/a\\"b") { }\n}\n', (True, 1, (2,))),
        # R-c: a lambda inside call parens INSIDE a region admits no root.
        (
            'routing {\n    get("/outer") {\n        respond({ routing { get("/fake") { } } })\n    }\n    get("/lost") { }\n}\n',
            (True, 2, (2, 5)),
        ),
        ('routing {\nroute(Regex(".*")) {\nget("/x") { }\n}\n}\n', (True, 0, ())),
        (
            'routing {\nauthenticate("api") {\nrouting {\nget("/x") { }\n}\n}\n}\n',
            (True, 1, (4,)),
        ),
        ('private suspend fun Route.listing(): Unit {\nget("/a") { }\n}\n', (True, 1, (2,))),
        ('fun Route.listing() = route("/p") {\nget("/x") { }\n}\n', (False, 0, ())),
        ('routing = buildRoutes {\nget("/x") { }\n}\n', (False, 0, ())),
        ('routing {\nval x = 1; get("/after-semicolon") { }\n}\n', (True, 1, (2,))),
        ('routing {\nget(\n"/multi"\n) { }\n}\n', (True, 1, (2,))),
        ('routing {\n`get`("/bt") { }\nget("/real") { }\n}\n', (True, 1, (3,))),
        (
            'routing {\n/* outer /* inner */ get("/in-comment") { } */\nget("/real") { }\n}\n',
            (True, 1, (3,)),
        ),
        (
            (
                "routing {\n"
                'get("/real") { }\n'
                'get(".*".toRegex()) { }\n'
                'get("/a" + value) { }\n'
                'get<String>("/typed") { }\n'
                'client.get("/qualified") { }\n'
                'webSocket("/ws") { }\n'
                "get { }\n"
                'route(Regex(".*")) { get("/under-regex") { } }\n'
                "}\n"
            ),
            (True, 1, (2,)),
        ),
    ]
    for text, expected in pins:
        assert _ktorg_scan(text) == expected, text[:40]


def test_ktor_guard_verb_lambda_is_not_a_builder():
    # P-l: a verb's lambda is a handler -- a nested `routing` inside it is
    # not a root and its verbs are not named; both verb lines of the region
    # are lost. Seam plus the end-to-end row.
    assert _ktorg_scan(
        'routing {\nget("/outer") {\nget("/inner") { }\n}\nget("/lost") { }\n}\n'
    ) == (True, 2, (2, 5))
    text = (
        "package app\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/outer") {\n'
        '            get("/inner") { }\n'
        "        }\n"
        '        val name = "x"\n'
        '        get("/lost") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text)
    assert _ktorg_entries(result) == []
    assert result.module.parse_error == (
        _KTOR_GUARD_P + "; 2 Ktor routes not parsed (lines 5, 9)" + _KTOR_GUARD_C
    )


# ---------------------------------------------------------------------------
# Checkpoint B gate, fix round 1 (written 2026-12-17). One test per review
# finding. `_gate_scan` is the scan seam like `_ktorg_scan`, but the lost
# lines come back as a list and the emitted-line set is a parameter.
# ---------------------------------------------------------------------------


def _gate_scan(text, emitted=()):
    has_region, lost, lines = _ktorg_scan(text, emitted)
    return (has_region, lost, list(lines))


def test_ktor_guard_one_line_literals_stay_linear():
    # B-1: a `routing` body of n verbs on ONE line used to scan quadratically
    # -- the plain-string branch's LF probe ran to the end of the line for
    # every literal. The mask runs BEFORE the clock; the scan alone is timed.
    def body_for(n):
        return (
            "fun Application.module() {\n"
            "    routing { "
            + 'get("/a") { }; ' * n
            + "}\n}\n}\n"
        )

    masked = kotlin.strip_noncode(body_for(80_000), ktor_guard=True)
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(masked, set())
    single = time.perf_counter() - start
    assert coverage.lost_count == 1
    assert single < 1.5
    masked = kotlin.strip_noncode(body_for(160_000), ktor_guard=True)
    start = time.perf_counter()
    doubled = kotlin._scan_ktor_guard(masked, set())
    double = time.perf_counter() - start
    assert doubled.lost_count == 1
    assert double < 3.0
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_one_line_literals: 80k={single:.3f}s 160k={double:.3f}s")


def test_ktor_guard_one_line_backticks_stay_linear():
    # B-1: same probe on the backtick branch -- one line of n backtick
    # identifiers used to scan quadratically. The mask runs BEFORE the clock.
    def body_for(n):
        return (
            "fun Application.module() {\n"
            "    routing { "
            + "`a` {}; " * n
            + "}\n}\n}\n"
        )

    masked = kotlin.strip_noncode(body_for(160_000), ktor_guard=True)
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(masked, set())
    single = time.perf_counter() - start
    assert coverage.has_region
    assert coverage.lost_count == 0
    assert single < 2.0
    masked = kotlin.strip_noncode(body_for(320_000), ktor_guard=True)
    start = time.perf_counter()
    doubled = kotlin._scan_ktor_guard(masked, set())
    double = time.perf_counter() - start
    assert doubled.lost_count == 0
    assert double < 4.0
    assert double <= single * 3 + 0.5
    print(f"ktor_guard_one_line_backticks: 160k={single:.3f}s 320k={double:.3f}s")


def test_ktor_guard_long_qualified_root_is_a_region():
    # B-3: a `routing` root at the tail of a long `.`-joined chain was
    # invisible past `_read_chain`'s 9 links -- no region, no lost line, no
    # coarse clause. A tail reader with O(1) memory sees any depth.
    for links in (2, 9, 10, 12, 100_000):
        text = (
            "fun Application.module() {\n"
            "    "
            + ".".join("l%d" % i for i in range(links - 1))
            + ".routing {\n"
            '        get("/lost") { }\n'
            "    }\n"
            "}\n"
        )
        assert _gate_scan(text) == (True, 1, [3]), links
        assert _gate_scan(text, {3}) == (True, 0, []), links
        result = _analyze("Routes.kt", text)
        assert _ktorg_entries(result) == [("GET", "/lost", 3)], links
        assert result.frameworks == {"ktor"}, links


def test_ktor_guard_regex_route_named_build_is_opaque():
    # B-4: a named `build = {` argument of a REGEX `route(...)` granted
    # builder rights before the regex evidence was read (only at the `)`).
    # The excluded verb inside it must never be named, for every regex
    # spelling; the literal-path control still builds and is still read.
    heads = [
        'route(Regex(".*"), build = { get("/excluded") { } })',
        "route(pattern.toRegex(), build = { get(\"/excluded\") { } })",
        'route(Regex.fromLiteral("x"), build = { get("/excluded") { } })',
    ]
    for head in heads:
        text = (
            "fun Application.module() {\n"
            '    val pattern = ".*".toRegex()\n'
            "    routing {\n"
            "        " + head + "\n"
            '        get("/real") { }\n'
            "    }\n"
            "}\n"
        )
        result = _analyze("Routes.kt", text)
        assert _ktorg_entries(result) == [("GET", "/real", 5)], head
        assert _gate_scan(text) == (True, 1, [5]), head
        assert _gate_scan(text, {4, 5}) == (True, 0, []), head
    text = (
        "fun Application.module() {\n"
        '    val pattern = ".*".toRegex()\n'
        "    routing {\n"
        '        route("/p", build = { get("/excluded") { } })\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text)
    assert _ktorg_entries(result) == [
        ("GET", "/p/excluded", 4),
        ("GET", "/real", 5),
    ]
    assert _gate_scan(text) == (True, 2, [4, 5])
    assert _gate_scan(text, {4, 5}) == (True, 0, [])


def test_ktor_guard_class_in_function_scope_is_no_group_scope():
    # B-5: a CLASS frame took its group eligibility from the SCOPE slot, so
    # a second class level below executable scope re-armed it. Eligibility
    # is inherited from the enclosing frame instead.
    text_a = (
        "fun f() {\n"
        "    class Local {\n"
        "        class Nested {\n"
        "            fun Route.g() {\n"
        '                get("/not-a-group") { }\n'
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_a) == (False, 0, [])
    result = _analyze("Routes.kt", text_a)
    assert _ktorg_entries(result) == []
    text_b = (
        "fun f() {\n"
        "    class Local {\n"
        "        fun Route.g() {\n"
        '            get("/x") { }\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_b) == (False, 0, [])
    text_c = (
        "val x = run {\n"
        "    class Local {\n"
        "        fun Route.g() {\n"
        '            get("/x") { }\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_c) == (False, 0, [])
    text_d = (
        "class Outer {\n"
        "    class Nested {\n"
        "        fun Route.g() {\n"
        '            get("/member-group") { }\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_d)
    assert _ktorg_entries(result) == [("GET", "/member-group", 4)]
    assert _gate_scan(text_d) == (True, 1, [4])
    assert _gate_scan(text_d, {4}) == (True, 0, [])


def test_ktor_guard_lambda_argument_does_not_rearm_head():
    # B-6: a `}` that dropped the parentheses ENCLOSING its lambda (an empty
    # lambda argument) still re-armed the statement head, so a verb-shaped
    # LATER argument was read as a registration. The call's own `)` and the
    # next LF re-arm, as everywhere else.
    text_a = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        consume({},\n"
        '        get("/argument"))\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_a)
    assert _ktorg_entries(result) == [("GET", "/real", 5)]
    assert _gate_scan(text_a) == (True, 1, [5])
    assert _gate_scan(text_a, {5}) == (True, 0, [])
    text_b = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        val x = f(g {\n"
        "        a()\n"
        "        }\n"
        '        get("/lost") { }\n'
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_b) == (True, 1, [6])
    text_c = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        route("/p", build = { get("/a") { } });\n'
        '        get("/b") { }\n'
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_c) == (True, 2, [3, 4])
    assert _gate_scan(text_c, {3, 4}) == (True, 0, [])
    text_d = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        consume({}, {}, get("/argument"))\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_d)
    assert _ktorg_entries(result) == [("GET", "/real", 4)]
    assert _gate_scan(text_d) == (True, 1, [4])
    assert _gate_scan(text_d, {4}) == (True, 0, [])
    text_e = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        consume({},\n"
        "        {},\n"
        '        get("/argument"))\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_e)
    assert _ktorg_entries(result) == [("GET", "/real", 6)]
    assert _gate_scan(text_e) == (True, 1, [6])
    assert _gate_scan(text_e, {6}) == (True, 0, [])
    text_f = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        if (ok) { consume( } get("/lost") { }\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_f)
    assert _ktorg_entries(result) == [("GET", "/real", 4)]
    assert result.module.parse_error.endswith(
        "1 Ktor route not parsed (line 3)"
        "; Ktor routes without a path literal in this file were not checked"
    )
    assert _gate_scan(text_f) == (True, 2, [3, 4])
    assert _gate_scan(text_f, {4}) == (True, 1, [3])
    text_g = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        if (ok) {\n"
        "            consume({}, y)\n"
        '            get("/x") { }\n'
        "        }\n"
        '        get("/y") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_g)
    assert _ktorg_entries(result) == [("GET", "/x", 5), ("GET", "/y", 7)]
    assert _gate_scan(text_g) == (True, 2, [5, 7])
    assert _gate_scan(text_g, {5, 7}) == (True, 0, [])
    text_h = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        route("/p", build = { get("/a") { } }); get("/b") { }\n'
        '        consume({}, x); get("/c") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_h)
    assert _ktorg_entries(result) == [
        ("GET", "/p/a", 3),
        ("GET", "/b", 3),
        ("GET", "/c", 4),
    ]
    assert _gate_scan(text_h) == (True, 2, [3, 4])
    assert _gate_scan(text_h, {3, 4}) == (True, 0, [])
    text_i = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        consume({}?.let { it }, get("/argument"))\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_i)
    assert _ktorg_entries(result) == [("GET", "/real", 4)]
    assert _gate_scan(text_i) == (True, 1, [4])
    assert _gate_scan(text_i, {4}) == (True, 0, [])
    text_j = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        consume({}?.let { it },\n"
        '        get("/argument"))\n'
        '        get("/real") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_j)
    assert _ktorg_entries(result) == [("GET", "/real", 5)]
    assert _gate_scan(text_j) == (True, 1, [5])
    assert _gate_scan(text_j, {5}) == (True, 0, [])
    text_k = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        consume({}, value;\n"
        '        get("/lost") { }\n'
        '        get("/next") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text_k)
    assert _ktorg_entries(result) == [("GET", "/lost", 4), ("GET", "/next", 5)]
    assert _gate_scan(text_k) == (True, 2, [4, 5])
    assert _gate_scan(text_k, {4, 5}) == (True, 0, [])
    # (iv) the `;` that ends a damaged call re-arms the head on the same line
    text = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        consume({}, value; get("/lost") { }\n'
        '        get("/next") { }\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("Routes.kt", text)
    assert _ktorg_entries(result) == [("GET", "/next", 4)]
    assert _gate_scan(text) == (True, 2, [3, 4])
    assert _gate_scan(text, {4}) == (True, 1, [3])
    # (v) a damaged `(` inside a control body never consumes that body's brace:
    # the verb after the routing body is no registration
    text = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        if (ok) { consume( } get("/lost") { }\n'
        '        get("/real") { }\n'
        "    }\n"
        '    get("/after") { }\n'
        "}\n"
    )
    result = _analyze("Routes.kt", text)
    assert _ktorg_entries(result) == [("GET", "/real", 4)]
    assert _gate_scan(text) == (True, 2, [3, 4])
    assert _gate_scan(text, {4}) == (True, 1, [3])


def test_ktor_guard_safe_call_regex_evidence():
    # R-13 / D-5: `"x"?.toRegex()` set no regex evidence -- a safe call was
    # read like `.` only at a verb's `_PF`, never at the builder's evidence
    # chain. The route's body stays opaque, named `build` or trailing.
    heads = [
        'route("x"?.toRegex(), build = { get("/excluded") { } })',
        'route("x"?.toRegex()) { get("/excluded") { } }',
    ]
    for head in heads:
        text = (
            "fun Application.module() {\n"
            "    routing {\n"
            "        " + head + "\n"
            + '        get("/real") { }\n'
            + "    }\n"
            + "}\n"
        )
        result = _analyze("Routes.kt", text)
        assert _ktorg_entries(result) == [("GET", "/real", 4)], head
        assert _gate_scan(text) == (True, 1, [4]), head
        assert _gate_scan(text, {3, 4}) == (True, 0, []), head


def test_ktor_guard_kept_parentheses_stay_linear():
    # R-5 / R-8 (the robustness review): a call whose lambda arguments keep its parenthesis open
    # (n nested `f({}, ')` groups) sweeps in linear time -- the kept
    # parenthesis closes at its own `)` with O(1) bookkeeping per brace.
    # The mask runs BEFORE the clock; the scan alone is timed.
    def body_for(n):
        return (
            "fun Application.module() {\n"
            "    routing {\n"
            "        val x = "
            + "f({}, " * n
            + "0"
            + ")" * n
            + '\n        get("/lost") { }\n'
            "    }\n"
            "}\n"
        )

    masked = kotlin.strip_noncode(body_for(8_000), ktor_guard=True)
    start = time.perf_counter()
    coverage = kotlin._scan_ktor_guard(masked, set())
    single = time.perf_counter() - start
    assert coverage.lost_count == 1
    assert single < 0.5
    masked = kotlin.strip_noncode(body_for(16_000), ktor_guard=True)
    start = time.perf_counter()
    doubled = kotlin._scan_ktor_guard(masked, set())
    double = time.perf_counter() - start
    assert doubled.lost_count == 1
    assert double < 1.0
    print(f"ktor_guard_kept_parens: 8k={single:.3f}s 16k={double:.3f}s")


def test_ktor_guard_regex_veto_is_route_only():
    # R-9 (the robustness review): the regex veto at the `)` applied to EVERY builder, while
    # discovery applies it to `route` only. A non-route builder whose first
    # argument looks like a regex (`authenticate(Regex, …)`, `method(Regex,
    # …)`, `authenticate(x.toRegex(), …)`, `authenticate(Regex) { … }`)
    # reads its body; a regex `route` stays opaque in both shapes.
    preamble = (
        "fun Application.module() {\n"
        '    val Regex = "oauth"\n'
        '    val x = "a"\n'
        "    routing {\n"
    )
    heads = [
        'authenticate(Regex, build = { get("/lost") { } })',
        'method(Regex, build = { get("/lost") { } })',
        'authenticate(x.toRegex(), build = { get("/lost") { } })',
        'authenticate(Regex) { get("/lost") { } }',
    ]
    for head in heads:
        text = (
            preamble
            + "        " + head + "\n"
            + '        get("/real") { }\n'
            + "    }\n"
            + "}\n"
        )
        result = _analyze("Routes.kt", text)
        assert _ktorg_entries(result) == [
            ("GET", "/lost", 5),
            ("GET", "/real", 6),
        ], head
        assert _gate_scan(text) == (True, 2, [5, 6]), head
        assert _gate_scan(text, {5, 6}) == (True, 0, []), head
    controls = [
        'route(Regex, build = { get("/lost") { } })',
        'route(Regex) { get("/lost") { } }',
    ]
    for head in controls:
        text = (
            preamble
            + "        " + head + "\n"
            + '        get("/real") { }\n'
            + "    }\n"
            + "}\n"
        )
        assert _gate_scan(text) == (True, 1, [6]), head
        assert _gate_scan(text, {5, 6}) == (True, 0, []), head


def test_ktor_guard_broken_verb_literal_is_not_a_marker():
    # B-7: an unterminated path literal still armed the verb's marker (the
    # code below the probe set `_PF = 1`), so a LATER unrelated `)` fired
    # the verb's line. One complete string token on the verb's own line.
    text_a = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/broken\n'
        "        ) { }\n"
        '        get("/next") { }\n'
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_a) == (True, 1, [5])
    text_b = (
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/abc\n'
        "    }\n"
        "}\n"
    )
    assert _gate_scan(text_b) == (True, 0, [])
    result = _analyze("Routes.kt", text_a)
    assert _ktorg_entries(result) == []
    assert result.module.parse_error.endswith(
        "1 Ktor route not parsed (line 5)"
        "; Ktor routes without a path literal in this file were not checked"
    )


def test_ktor_groups_enum_member_group_is_indexed():
    # B-8: tree-sitter-kotlin gives an enum an `enum_class_body`, not a
    # `class_body` -- its members were classified as executable scope, so
    # `/from-enum` was silently unreported and a real mount was refused.
    # The enum must equal the ordinary class, minus the two extra lines.
    enum_file = (
        "enum class Role {\n"
        "    ADMIN,\n"
        "    USER;\n"
        "    fun helper() {\n"
        "    }\n"
        "    fun Route.enumGroup() {\n"
        '        get("/from-enum") {\n'
        "        }\n"
        "    }\n"
        "}\n"
        "fun Route.helper() {\n"
        '    get("/h") {\n'
        "    }\n"
        "}\n"
        "fun Route.top() {\n"
        "    helper()\n"
        "}\n"
    )
    result = _analyze("A.kt", enum_file)
    assert _ktor_rows(result) == [
        ("GET /from-enum", 7, [], []),
        ("GET /h", 12, [], []),
        ("GET /h", 12, [], []),
    ]
    assert result.module.parse_error is None
    class_file = (
        "class Role {\n"
        "    fun helper() {\n"
        "    }\n"
        "    fun Route.enumGroup() {\n"
        '        get("/from-enum") {\n'
        "        }\n"
        "    }\n"
        "}\n"
        "fun Route.helper() {\n"
        '    get("/h") {\n'
        "    }\n"
        "}\n"
        "fun Route.top() {\n"
        "    helper()\n"
        "}\n"
    )
    result = _analyze("A.kt", class_file)
    assert _ktor_rows(result) == [
        ("GET /from-enum", 5, [], []),
        ("GET /h", 10, [], []),
        ("GET /h", 10, [], []),
    ]
    assert result.module.parse_error is None
    wrapped = "fun f() {\n" + enum_file + "}\n"
    result = _analyze("A.kt", wrapped)
    assert _ktor_rows(result) == []
    member_enum = (
        "enum class E {\n"
        "    A;\n"
        "\n"
        "    fun g() {\n"
        "    }\n"
        "\n"
        "    fun m() {\n"
        "        routing {\n"
        "            g()\n"
        "        }\n"
        "    }\n"
        "}\n"
        "\n"
        "fun Route.g() {\n"
        '    get("/x") {\n'
        "    }\n"
        "}\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        "        g()\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("A.kt", member_enum)
    assert _ktor_rows(result) == [("GET /x", 15, [], [])]
    assert result.module.parse_error == (
        "Ktor route group 'g' could not be resolved (line 9)"
    )


def test_ktor_groups_enum_member_handler_sees_member_properties():
    # R-10 (the robustness review): `_class_scope` could not read an enum's `enum_class_body`,
    # so a handler in an enum-member group lost its member-typed effects
    # (`http` stayed unresolved). A same-name TOP-LEVEL property (a `Db`)
    # must not win: the enum member is the closest scope in both files.
    enum_file = (
        "enum class Routes {\n"
        "    ONE;\n"
        "\n"
        "    private val http = HttpClient()\n"
        "\n"
        "    fun Route.routes() {\n"
        '        get("/item") {\n'
        '            http.patch("/internal/item")\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    prefixed = (
        "class Db {\n"
        "    fun patch(s: String) {\n"
        "    }\n"
        "}\n"
        "val http = Db()\n"
        "\n"
        + enum_file
    )
    for text, line in ((enum_file, 7), (prefixed, 13)):
        result = _analyze("A.kt", text)
        entries = [e for e in result.entry_points if e.framework == "ktor"]
        assert [(e.method, e.path, e.line) for e in entries] == [
            ("GET", "/item", line)
        ]
        assert result.module.parse_error is None
        fn = next(
            f for f in result.module.functions
            if f.qualname == entries[0].handler.split("::")[1]
        )
        assert fn.calls == ["HttpClient.HttpClient.patch"]
        assert [(e.kind, e.op, e.detail) for e in fn.side_effects] == [
            ("http_out", "write", "/internal/item")
        ]


def test_ktor_handler_enum_member_is_not_a_local_name():
    # R-10's second half / D-1, D-2: the two `::reference` tables treated an
    # enum's member functions as file-wide LOCAL names, so a top-level `::h`
    # with an enum-member namesake never resolved. The enum member is a
    # member name; the top-level reference resolves and delegates. The second
    # text also has a top-level namesake, so the row cannot pass trivially.
    text_one = (
        "class Repo {\n"
        "    fun a() {\n"
        "    }\n"
        "}\n"
        "\n"
        "val repo = Repo()\n"
        "\n"
        "enum class E {\n"
        "    A;\n"
        "\n"
        "    fun h() {\n"
        "        other.b()\n"
        "    }\n"
        "}\n"
        "\n"
        "fun h() {\n"
        "    repo.a()\n"
        "}\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/x", ::h)\n'
        "    }\n"
        "}\n"
    )
    result = _analyze("A.kt", text_one)
    entries = [e for e in result.entry_points if e.framework == "ktor"]
    assert [(e.method, e.path) for e in entries] == [("GET", "/x")]
    fn = next(
        f for f in result.module.functions
        if f.qualname == entries[0].handler.split("::")[1]
    )
    assert fn.calls == ["A.kt::h"]
    assert fn.side_effects == []
    assert _func(result, "h").calls == ["Repo.Repo.a"]
    assert result.module.parse_error is None
    # With a TOP-LEVEL namesake `h` in the file the enum member must still
    # win: a reference made inside the enum may not fall through to the
    # top-level function (fail-closed, by the enum's own member bucket).
    text_two = (
        "fun h() {\n"
        "    other.b()\n"
        "}\n"
        "\n"
        "enum class E {\n"
        "    A;\n"
        "\n"
        "    fun h() {\n"
        "        repo.a()\n"
        "    }\n"
        "\n"
        "    fun Application.m() {\n"
        "        routing {\n"
        '            get("/x", ::h)\n'
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("A.kt", text_two)
    entries = [e for e in result.entry_points if e.framework == "ktor"]
    assert [(e.method, e.path) for e in entries] == [("GET", "/x")]
    qual = entries[0].handler.split("::")[1]
    assert not any(f.qualname == qual for f in result.module.functions)


def test_ktor_groups_shared_span_handlers_do_not_alias():
    # B-9: a synthetic Function reused `record.call_sites` and
    # `record.side_effects` BY REFERENCE, so the two routes of a group
    # mounted twice shared one list and one dict. Copy at emission.
    text = (
        "val http = HttpClient(CIO)\n"
        "\n"
        "fun Route.g() {\n"
        '    get("/x") {\n'
        '        http.post("https://api.example.com/charge")\n'
        "    }\n"
        "}\n"
        "\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        route("/a") {\n'
        "            g()\n"
        "        }\n"
        '        route("/b") {\n'
        "            g()\n"
        "        }\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("A.kt", text)
    fns = {f.qualname: f for f in result.module.functions}
    f1 = fns["<GET /a/x>"]
    f2 = fns["<GET /b/x>"]
    assert f1.calls == ["HttpClient.HttpClient.post"]
    assert f2.calls == ["HttpClient.HttpClient.post"]
    assert [(e.kind, e.op, e.detail) for e in f1.side_effects] == [
        ("http_out", "write", "https://api.example.com/charge")
    ]
    assert [(e.kind, e.op, e.detail) for e in f2.side_effects] == [
        ("http_out", "write", "https://api.example.com/charge")
    ]
    assert f1.call_sites == {"HttpClient.HttpClient.post": 5}
    assert f2.call_sites == {"HttpClient.HttpClient.post": 5}
    assert f1.side_effects == f2.side_effects
    assert f1.side_effects is not f2.side_effects
    assert f1.call_sites == f2.call_sites
    assert f1.call_sites is not f2.call_sites
    # S-2, closed by ruling AT (the security review asked for element copies;
    # the C-10 measurement said no): the SideEffect ELEMENTS stay shared --
    # nothing mutates them after construction, and copying them per route
    # would cost one object per effect per mount (measured: 1.41 s / 327 MB
    # against 0.37 s / 104 MB at 814 KB on a 64-mount file).


def test_ktor_guard_statement_budget_cut_names_no_line():
    # B-10 pin (code review C-3): the walk's statement budget cuts big's
    # expansion at verb 4097 (line 4103); every verb line is still emitted
    # (mounted 4096 + fallback 5000), so the guard names NO line -- only
    # the budget note and the coarse clause ride the error channel. The
    # unterminated literal on the last line makes the file an error file
    # without touching a declaration.
    lines = [
        "fun Application.module() {",
        "    routing {",
        '        route("/m") { big() }',
        "    }",
        "}",
        "fun Route.big() {",
    ]
    lines.extend(f'    get("/v{i}") {{ }}' for i in range(5000))
    lines.extend(["}", 'val x = "unterminated'])
    text = "\n".join(lines) + "\n"
    result = _analyze("A.kt", text)
    assert len(_ktor_rows(result)) == 9096
    assert result.module.parse_error == (
        "tree-sitter reported syntax errors; parsed partially"
        "; Ktor route groups cut at 4096 statements (line 4103)"
        "; Ktor routes without a path literal in this file were not checked"
    )


def test_ktor_groups_same_lambda_two_mounts_keep_their_own_auth():
    # B-10 pin (code review C-3): one source lambda under two mounts keeps
    # TWO entries with their own auth (none, then ktor.authenticate) and
    # the ` #2` handler suffix; `handle` under `method(HttpMethod.Post)`
    # reads ANY, then POST.
    text_a = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        orderRoutes()\n"
        '        authenticate("jwt") { orderRoutes() }\n'
        "    }\n"
        "}\n"
        "fun Route.orderRoutes() {\n"
        '    get("/orders") { }\n'
        "}\n"
    )
    result = _analyze("A.kt", text_a)
    assert [
        (e.method, e.path, e.line, list(e.middleware), e.handler)
        for e in result.entry_points
    ] == [
        ("GET", "/orders", 8, [], "A.kt::<GET /orders>"),
        ("GET", "/orders", 8, ["ktor.authenticate"], "A.kt::<GET /orders> #2"),
    ]
    assert result.module.parse_error is None
    text_b = (
        "fun Application.module() {\n"
        "    routing {\n"
        "        orderRoutes()\n"
        "        method(HttpMethod.Post) { orderRoutes() }\n"
        "    }\n"
        "}\n"
        "fun Route.orderRoutes() {\n"
        "    handle {\n"
        "    }\n"
        "}\n"
    )
    result = _analyze("B.kt", text_b)
    assert [
        (e.method, e.path, e.line, list(e.middleware), e.handler)
        for e in result.entry_points
    ] == [
        ("ANY", "/", 8, [], "B.kt::<ANY />"),
        ("POST", "/", 8, [], "B.kt::<POST />"),
    ]
    assert result.module.parse_error is None


def test_ktor_head_options_routes_are_never_exposable(tmp_path):
    # HEAD, OPTIONS and QUERY are outside `_EXPOSABLE_METHODS`, so propose_tools
    # marks their tools neither included nor exposable with the non-concrete
    # method note; the GET next to them stays exposable, so the test cannot
    # pass merely because the analyzer dropped every route.
    body = (
        "package app\n\n"
        "import io.ktor.server.application.Application\n"
        "import io.ktor.server.application.call\n"
        "import io.ktor.server.application.routing\n"
        "import io.ktor.server.routing.get\n"
        "import io.ktor.server.routing.head\n"
        "import io.ktor.server.routing.options\n"
        "import io.ktor.server.routing.query\n"
        "import io.ktor.server.response.respondText\n\n"
        "fun Application.module() {\n"
        "    routing {\n"
        '        get("/g") { call.respondText("ok") }\n'
        '        head("/h") { call.respondText("ok") }\n'
        '        options("/o") { call.respondText("ok") }\n'
        '        query("/q") { call.respondText("ok") }\n'
        "    }\n"
        "}\n"
    )
    _write(tmp_path, "Application.kt", body)
    analysis = run_analysis(tmp_path)
    tools = {t.path: t for t in propose_tools(analysis)}
    assert tools["/g"].method == "GET" and tools["/g"].exposable is True
    for path, method in (("/h", "HEAD"), ("/o", "OPTIONS"), ("/q", "QUERY")):
        tool = tools[path]
        assert tool.method == method
        assert tool.exposable is False
        assert tool.include is False
        assert tool.notes == [f"method {method} isn't concrete; `generate` can't wire it without review"]


def test_spring_trailing_block_initializer_types_receiver(tmp_path):
    # PR 2's `_constructor_type` sees through a trailing config block for every
    # Kotlin file, Spring Boot included: `Wrapper(rest) { }` and its bare form
    # give `withBlock`/`local`/`localBare` the `Wrapper` receiver type, so the
    # calls inside `price` resolve instead of staying unresolved spellings.
    # No golden covers this shape, so it is pinned here directly.
    body = (
        "package demo\n\n"
        "import org.springframework.stereotype.Service\n"
        "import org.springframework.web.client.RestTemplate\n\n"
        "class Wrapper(private val rest: RestTemplate, private val block: Wrapper.() -> Unit = {}) {\n"
        '    fun get(id: Int): String = rest.getForObject("https://example.test/prices/$id", String::class.java)\n'
        "}\n\n"
        "class Plain(private val rest: RestTemplate) {\n"
        '    fun get(id: Int): String = rest.getForObject("https://example.test/plain/$id", String::class.java)\n'
        "}\n\n"
        "@Service\n"
        "class PriceService {\n"
        "    private val rest = RestTemplate()\n"
        "    private val withBlock = Wrapper(rest) { }\n"
        "    private val bare = Wrapper(rest)\n"
        "    private val plain = Plain(rest)\n\n"
        "    fun price(id: Int): String {\n"
        "        val local = Wrapper(rest) { }\n"
        "        val localBare = Wrapper(rest)\n"
        "        return withBlock.get(id) + bare.get(id) + plain.get(id) + local.get(id) + localBare.get(id)\n"
        "    }\n\n"
        '    fun direct(id: Int): String = rest.getForObject("https://example.test/direct/$id", String::class.java)\n'
        "}\n"
    )
    _write(tmp_path, "PriceService.kt", body)
    analysis = run_analysis(tmp_path)
    mod = _mod(analysis, "PriceService.kt")
    assert mod.parse_error is None
    calls = next(f for f in mod.functions if f.qualname == "PriceService.price").calls
    assert "withBlock.get" not in calls and "local.get" not in calls
    assert "demo.Wrapper.Wrapper.get" in calls
    assert "demo.Plain.Plain.get" in calls


def test_ktor_wildcard_paths_are_not_exposable(tmp_path):
    # Fix round 3: Ktor's `parseConstant` maps a segment that is EXACTLY `*`
    # to `PathSegmentWildcardRouteSelector` (any single segment), so a
    # wildcard route cannot be wired to a concrete URL either -- it is
    # report-only like optional / tailcard paths. `a*` takes the `else`
    # branch and stays an ordinary constant, so the control is unaffected.
    _write(tmp_path, "Application.kt", '''\
        package app

        import io.ktor.server.application.Application
        import io.ktor.server.application.call
        import io.ktor.server.application.routing
        import io.ktor.server.routing.get

        fun Application.module() {
            routing {
                get("/files/*") {
                    call.respondText("f")
                }
                get("/files/*/{id}") {
                    call.parameters["id"]
                }
                get("/docs/a*") {
                    call.respondText("c")
                }
            }
        }
        ''')
    analysis = run_analysis(tmp_path)
    star = _tool(analysis, "/files/*")
    nested = _tool(analysis, "/files/*/{id}")
    wildcard_note = "path contains a wildcard segment (`*`); set a concrete path before exposing"
    for tool in (star, nested):
        assert tool.exposable is False, (tool.path, tool.notes)
        assert tool.include is False
        assert wildcard_note in tool.notes
        assert not any("optional or tailcard" in note for note in tool.notes)
    control = _tool(analysis, "/docs/a*")
    assert control.exposable is True
    assert control.include is True
    assert not any("wildcard" in note for note in control.notes)
    assert not any("optional or tailcard" in note for note in control.notes)
