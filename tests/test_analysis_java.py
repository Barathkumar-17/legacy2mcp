from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import java
from legacy2mcp.analysis.walk import SourceFile

pytestmark = pytest.mark.skipif(not java.available(), reason="tree-sitter not installed")


def _analyze(rel: str, code: str):
    analyzer = java.JavaAnalyzer()
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language="java"), textwrap.dedent(code))


def _func(result, qualname):
    return next(f for f in result.module.functions if f.qualname == qualname)


def _effects(result, qualname):
    return [(e.kind, e.op, e.detail) for e in _func(result, qualname).side_effects]


def test_java_package_imports_and_classes():
    result = _analyze(
        "src/main/java/com/example/OrderService.java",
        """
        package com.example;

        import java.util.List;
        import java.util.Optional;
        import org.springframework.stereotype.Service;

        /**
         * Core order management service.
         */
        public class OrderService extends BaseService implements IOrderService {

            /**
             * Looks up an order by identifier.
             */
            public Optional<Order> findById(String id) {
                return Optional.empty();
            }
        }
        """,
    )
    assert result.module.path == "src/main/java/com/example/OrderService.java"
    assert result.module.name == "com.example.OrderService"
    assert result.module.imports == {
        "List": "java.util.List",
        "Optional": "java.util.Optional",
        "Service": "org.springframework.stereotype.Service",
    }
    assert len(result.module.classes) == 1
    cls = result.module.classes[0]
    assert cls.name == "OrderService"
    assert cls.bases == ["BaseService", "IOrderService"]
    assert cls.docstring == "Core order management service."
    assert cls.methods == ["OrderService.findById"]

    fn = _func(result, "OrderService.findById")
    assert fn.docstring == "Looks up an order by identifier."
    assert len(fn.params) == 1
    assert fn.params[0].name == "id"
    assert fn.params[0].type == "String"


def test_spring_controller_routes_and_params():
    result = _analyze(
        "src/main/java/com/example/OrderController.java",
        """
        package com.example;

        import org.springframework.web.bind.annotation.*;
        import org.springframework.security.access.prepost.PreAuthorize;

        @RestController
        @RequestMapping("/api/v1/orders")
        public class OrderController {

            @GetMapping("/{id}")
            @PreAuthorize("hasRole('USER')")
            public Order getOrder(@PathVariable("id") String orderId, @RequestParam(name = "detail") boolean detail) {
                return null;
            }

            @PostMapping
            public Order createOrder(@RequestBody Order order) {
                return order;
            }

            @DeleteMapping("/{id}")
            public void deleteOrder(@PathVariable String id) {
            }
        }
        """,
    )
    assert "spring" in result.frameworks
    routes = sorted((e.name, e.method, e.path, tuple(e.middleware)) for e in result.entry_points)
    assert routes == [
        ("DELETE /api/v1/orders/{id}", "DELETE", "/api/v1/orders/{id}", ()),
        ("GET /api/v1/orders/{id}", "GET", "/api/v1/orders/{id}", ("spring_security.PreAuthorize",)),
        ("POST /api/v1/orders", "POST", "/api/v1/orders", ()),
    ]

    get_fn = _func(result, "OrderController.getOrder")
    param_locs = [(p.name, p.location) for p in get_fn.params]
    assert ("id", "path") in param_locs
    assert ("detail", "query") in param_locs

    post_fn = _func(result, "OrderController.createOrder")
    assert any(p.location == "body" for p in post_fn.params)


def test_java_servlet_detection():
    result = _analyze(
        "src/main/java/com/example/UserServlet.java",
        """
        package com.example;

        import javax.servlet.http.HttpServlet;
        import javax.servlet.http.HttpServletRequest;
        import javax.servlet.http.HttpServletResponse;
        import javax.servlet.annotation.WebServlet;

        @WebServlet(urlPatterns = {"/users", "/customers"})
        public class UserServlet extends HttpServlet {

            @Override
            protected void doGet(HttpServletRequest req, HttpServletResponse resp) {
                String id = req.getParameter("id");
                String filter = req.getParameter("filter");
            }

            @Override
            protected void doPost(HttpServletRequest req, HttpServletResponse resp) {
            }
        }
        """,
    )
    assert "servlet" in result.frameworks
    names = sorted(e.name for e in result.entry_points)
    assert names == [
        "GET /customers",
        "GET /users",
        "POST /customers",
        "POST /users",
    ]
    do_get = _func(result, "UserServlet.doGet")
    param_names = [p.name for p in do_get.params]
    assert "id" in param_names
    assert "filter" in param_names


def test_jaxrs_resource_detection():
    result = _analyze(
        "src/main/java/com/example/ProductResource.java",
        """
        package com.example;

        import javax.ws.rs.*;
        import javax.ws.rs.core.Response;

        @Path("/products")
        public class ProductResource {

            @GET
            @Path("/{sku}")
            public Response getProduct(@PathParam("sku") String sku, @QueryParam("verbose") boolean verbose) {
                return Response.ok().build();
            }

            @POST
            public Response addProduct(@FormParam("name") String name) {
                return Response.ok().build();
            }
        }
        """,
    )
    assert "jax-rs" in result.frameworks
    names = sorted((e.name, e.method, e.path) for e in result.entry_points)
    assert names == [
        ("GET /products/{sku}", "GET", "/products/{sku}"),
        ("POST /products", "POST", "/products"),
    ]
    get_fn = _func(result, "ProductResource.getProduct")
    assert any(p.name == "sku" and p.location == "path" for p in get_fn.params)
    assert any(p.name == "verbose" and p.location == "query" for p in get_fn.params)


def test_side_effects_db_and_sql():
    result = _analyze(
        "src/main/java/com/example/OrderDao.java",
        """
        package com.example;

        public class OrderDao {
            public void executeWork(JdbcTemplate jdbcTemplate, OrderRepository repo, EntityManager em) {
                jdbcTemplate.query("SELECT id, amount FROM orders WHERE status = 'PAID'", rowMapper);
                jdbcTemplate.update("DELETE FROM audit_log WHERE created_at < NOW()");
                repo.findById(123L);
                repo.save(new Order());
                em.persist(new LogEntry());
            }
        }
        """,
    )
    effects = _effects(result, "OrderDao.executeWork")
    assert ("db", "read", "orders") in effects
    assert ("db", "write", "audit_log") in effects
    assert ("db", "read", "OrderRepository") in effects
    assert ("db", "write", "OrderRepository") in effects
    assert ("db", "write", "EntityManager") in effects


def test_side_effects_http_email_payment_file():
    result = _analyze(
        "src/main/java/com/example/PaymentProcessor.java",
        """
        package com.example;

        import com.stripe.model.Charge;
        import java.nio.file.Files;

        public class PaymentProcessor {
            public void process(RestTemplate restTemplate, JavaMailSender mailSender, KafkaTemplate kafka) {
                restTemplate.getForObject("https://api.external.com/verify", String.class);
                restTemplate.postForObject("https://api.external.com/charge", request, String.class);
                Charge.create(params);
                mailSender.send(message);
                kafka.send("order-topic", payload);
                Files.write(path, bytes);
            }
        }
        """,
    )
    effects = _effects(result, "PaymentProcessor.process")
    assert ("http_out", "read", "https://api.external.com/verify") in effects
    assert ("http_out", "write", "https://api.external.com/charge") in effects
    assert ("payment", "write", "") in effects or any(e[0] == "payment" and e[1] == "write" for e in effects)
    assert ("email", "write", "") in effects
    assert ("queue", "write", "order-topic") in effects
    assert ("file", "write", "") in effects


def test_async_annotation_flag():
    result = _analyze(
        "src/main/java/com/example/AsyncWorker.java",
        """
        package com.example;

        import org.springframework.scheduling.annotation.Async;

        public class AsyncWorker {
            @Async
            public void runInBackground() {
            }

            public void runSync() {
            }
        }
        """,
    )
    bg_fn = _func(result, "AsyncWorker.runInBackground")
    assert bg_fn.is_async is True

    sync_fn = _func(result, "AsyncWorker.runSync")
    assert sync_fn.is_async is False


def test_tree_sitter_resilient_to_syntax_errors():
    result = _analyze(
        "src/main/java/com/example/Broken.java",
        """
        package com.example;
        public class Broken {
            @GetMapping("/working")
            public void ok() {
                // incomplete syntax below
                if (
            }
        }
        """,
    )
    assert result.module.parse_error is not None
    assert any(e.name == "GET /working" for e in result.entry_points)


def test_analyze_spring_shop_fixture():
    from legacy2mcp.analysis.pipeline import run_analysis

    fixture_dir = Path(__file__).parent / "fixtures" / "analyze" / "spring_shop"
    analysis = run_analysis(fixture_dir)
    assert "spring" in analysis.summary.frameworks
    assert "java" in analysis.summary.languages
    assert analysis.summary.languages["java"].files == 4

    route_names = {ep.name for ep in analysis.entry_points}
    assert "GET /api/orders" in route_names
    assert "GET /api/orders/{id}" in route_names
    assert "POST /api/orders" in route_names

    assert analysis.graph.stats["internal_calls"] > 0

    post_flow = next(f for f in analysis.flows if f.entry_name == "POST /api/orders")
    assert post_flow.risk == "high_risk"
    assert any("PaymentService.chargeCard" in step.function for step in post_flow.steps)


def test_request_mapping_without_method_emits_any():
    result = _analyze(
        "src/main/java/com/example/LegacyController.java",
        """
        package com.example;

        import org.springframework.web.bind.annotation.*;

        @RestController
        public class LegacyController {
            @RequestMapping("/legacy/action")
            public String handleAction() {
                return "ok";
            }
        }
        """,
    )
    assert len(result.entry_points) == 1
    ep = result.entry_points[0]
    assert ep.method == "ANY"
    assert ep.name == "ANY /legacy/action"


def test_class_level_security_annotations_propagate():
    result = _analyze(
        "src/main/java/com/example/AdminController.java",
        """
        package com.example;

        import org.springframework.web.bind.annotation.*;
        import org.springframework.security.access.prepost.PreAuthorize;

        @RestController
        @PreAuthorize("hasRole('ADMIN')")
        public class AdminController {
            @GetMapping("/admin/users")
            public void listUsers() {}

            @PostMapping("/admin/users")
            @Secured("ROLE_SUPERUSER")
            public void createUser() {}
        }
        """,
    )
    by_name = {ep.name: ep for ep in result.entry_points}
    assert "spring_security.PreAuthorize" in by_name["GET /admin/users"].middleware
    assert "spring_security.PreAuthorize" in by_name["POST /admin/users"].middleware
    assert "spring_security.Secured" in by_name["POST /admin/users"].middleware


def test_no_misfires_on_httpsession_client_and_customer_service():
    result = _analyze(
        "src/main/java/com/example/SafeServlet.java",
        """
        package com.example;

        import javax.servlet.http.HttpSession;
        import com.example.OrderClient;
        import com.example.CustomerService;

        public class SafeServlet {
            private OrderClient client;
            private CustomerService customerService;

            public void handle(HttpSession session) {
                Object user = session.getAttribute("user");
                client.get("123");
                customerService.create("acc");
            }
        }
        """,
    )
    assert _effects(result, "SafeServlet.handle") == []


def test_same_class_bare_and_this_calls_resolve():
    from legacy2mcp.analysis.graph.resolve import Resolver

    result = _analyze(
        "src/main/java/com/example/HelperService.java",
        """
        package com.example;

        public class HelperService {
            public void entry() {
                validate();
                this.audit();
            }

            private void validate() {}
            private void audit() {}
        }
        """,
    )
    resolver = Resolver([result.module])
    entry_fn = _func(result, "HelperService.entry")
    resolved = {
        resolver.function(c, caller_module=result.module, caller_qualname=entry_fn.qualname)
        for c in entry_fn.calls
    }
    assert "src/main/java/com/example/HelperService.java::HelperService.validate" in resolved
    assert "src/main/java/com/example/HelperService.java::HelperService.audit" in resolved


def test_servlet_web_xml_and_unmapped_placeholder(tmp_path):
    web_xml = tmp_path / "src" / "main" / "webapp" / "WEB-INF" / "web.xml"
    web_xml.parent.mkdir(parents=True)
    web_xml.write_text(
        """<web-app>
            <servlet>
                <servlet-name>ReportServlet</servlet-name>
                <servlet-class>com.example.ReportServlet</servlet-class>
            </servlet>
            <servlet-mapping>
                <servlet-name>ReportServlet</servlet-name>
                <url-pattern>/reports/export</url-pattern>
            </servlet-mapping>
        </web-app>""",
        encoding="utf-8",
    )
    mapped_path = tmp_path / "src" / "main" / "java" / "com" / "example" / "ReportServlet.java"
    mapped_path.parent.mkdir(parents=True)
    code = """
    package com.example;
    import javax.servlet.http.HttpServlet;
    public class ReportServlet extends HttpServlet {
        protected void doGet(HttpServletRequest req, HttpServletResponse resp) {}
    }
    """
    analyzer = java.JavaAnalyzer()
    mapped_res = analyzer.analyze(
        SourceFile(path=mapped_path, rel="src/main/java/com/example/ReportServlet.java", language="java"),
        textwrap.dedent(code),
    )
    assert [ep.name for ep in mapped_res.entry_points] == ["GET /reports/export"]

    unmapped_res = _analyze(
        "src/main/java/com/example/OrphanServlet.java",
        """
        package com.example;
        import javax.servlet.http.HttpServlet;
        public class OrphanServlet extends HttpServlet {
            protected void doGet(HttpServletRequest req, HttpServletResponse resp) {}
        }
        """,
    )
    assert [ep.path for ep in unmapped_res.entry_points] == ["/<unmapped:OrphanServlet>"]


def test_unmapped_servlet_placeholder_is_not_exposable(tmp_path):
    """An unmapped servlet placeholder path must NOT be auto-wired by generate."""
    from legacy2mcp.analysis.pipeline import run_analysis
    from legacy2mcp.analysis.tools.propose import propose_tools

    java_dir = tmp_path / "src" / "main" / "java" / "com" / "example"
    java_dir.mkdir(parents=True)
    (java_dir / "OrphanServlet.java").write_text(
        textwrap.dedent("""\
        package com.example;
        import javax.servlet.http.HttpServlet;
        import javax.servlet.http.HttpServletRequest;
        import javax.servlet.http.HttpServletResponse;
        public class OrphanServlet extends HttpServlet {
            protected void doGet(HttpServletRequest req, HttpServletResponse resp) {}
        }
        """),
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    tools = propose_tools(analysis)
    orphan_tools = [t for t in tools if "OrphanServlet" in (t.path or "")]
    assert orphan_tools, "expected at least one tool proposal for the orphan servlet"
    for t in orphan_tools:
        assert not t.exposable, "placeholder path must not be exposable"
        assert not t.include, "placeholder path must not be auto-included"
        assert any("route path could not be resolved" in n for n in t.notes), (
            "expected note about unresolvable route path"
        )


def test_web_xml_walk_bounded_to_scan_root(tmp_path):
    """web.xml above the scan root must NOT be found."""
    # Place a web.xml *above* the directory that will be scanned.
    outer_web_xml = tmp_path / "WEB-INF" / "web.xml"
    outer_web_xml.parent.mkdir(parents=True)
    outer_web_xml.write_text(
        """\
<web-app>
    <servlet>
        <servlet-name>HiddenServlet</servlet-name>
        <servlet-class>com.example.HiddenServlet</servlet-class>
    </servlet>
    <servlet-mapping>
        <servlet-name>HiddenServlet</servlet-name>
        <url-pattern>/hidden</url-pattern>
    </servlet-mapping>
</web-app>""",
        encoding="utf-8",
    )
    # The actual scan root is a subdirectory.
    scan_dir = tmp_path / "app"
    java_dir = scan_dir / "src" / "main" / "java" / "com" / "example"
    java_dir.mkdir(parents=True)
    (java_dir / "HiddenServlet.java").write_text(
        textwrap.dedent("""\
        package com.example;
        import javax.servlet.http.HttpServlet;
        import javax.servlet.http.HttpServletRequest;
        import javax.servlet.http.HttpServletResponse;
        public class HiddenServlet extends HttpServlet {
            protected void doGet(HttpServletRequest req, HttpServletResponse resp) {}
        }
        """),
        encoding="utf-8",
    )
    # The source file's path and rel must be derived from scan_dir.
    source_path = java_dir / "HiddenServlet.java"
    rel = "src/main/java/com/example/HiddenServlet.java"
    # Derive scan root the same way the analyzer does.
    scan_root = source_path.parents[len(rel.split("/")) - 1]
    assert scan_root == scan_dir  # sanity check

    from legacy2mcp.analysis.analyzers.java import _servlet_paths_from_web_xml

    paths = _servlet_paths_from_web_xml(source_path, "HiddenServlet", "com.example", scan_root)
    assert paths == [], (
        "web.xml above the scan root must not be read; got: " + str(paths)
    )




_WEB_XML = """<?xml version="1.0"?>
<!DOCTYPE web-app PUBLIC "-//Sun Microsystems, Inc.//DTD Web Application 2.3//EN"
    "http://java.sun.com/dtd/web-app_2_3.dtd">
<web-app>
    <servlet><servlet-name>R</servlet-name><servlet-class>com.example.R</servlet-class></servlet>
    <servlet-mapping><servlet-name>R</servlet-name><url-pattern>/r</url-pattern></servlet-mapping>
</web-app>"""


def test_web_xml_parses_with_a_servlet_dtd_doctype(tmp_path):
    path = tmp_path / "web.xml"
    path.write_text(_WEB_XML, encoding="utf-8")
    root = java._parse_untrusted_xml(path)
    assert root is not None and root.tag == "web-app"


@pytest.mark.parametrize(
    "doc",
    [
        # billion laughs
        '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><web-app>&b;</web-app>',
        # XXE
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><web-app>&e;</web-app>',
    ],
)
def test_web_xml_with_entity_declarations_is_refused(tmp_path, doc):
    path = tmp_path / "web.xml"
    path.write_text(doc, encoding="utf-8")
    assert java._parse_untrusted_xml(path) is None


def test_web_xml_in_utf16_is_refused(tmp_path):
    path = tmp_path / "web.xml"
    path.write_bytes(_WEB_XML.replace('version="1.0"?>', 'version="1.0" encoding="UTF-16"?>', 1).encode("utf-16"))
    assert java._parse_untrusted_xml(path) is None


def test_web_xml_falls_back_to_the_standard_parser_without_defusedxml(tmp_path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_defusedxml(name, *args, **kwargs):
        if name == "defusedxml" or name.startswith("defusedxml."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_defusedxml)
    path = tmp_path / "web.xml"
    path.write_text(_WEB_XML, encoding="utf-8")
    root = java._parse_untrusted_xml(path)
    assert root is not None and root.tag == "web-app"
