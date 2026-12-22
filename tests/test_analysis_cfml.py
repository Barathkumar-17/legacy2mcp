from pathlib import Path

from legacy2mcp.analysis.analyzers import cfml
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk import rules
from legacy2mcp.analysis.walk import LANGUAGE_BY_EXT, SourceFile

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def analyze(tmp_path: Path, rel: str, text: str):
    source = SourceFile(path=tmp_path / Path(rel).name, rel=rel, language="cfml")
    return cfml.CFMLAnalyzer().analyze(source, text)


def routes(tmp_path: Path, rel: str, text: str):
    return {(e.method, e.path): e.handler for e in analyze(tmp_path, rel, text).entry_points}


def effects(tmp_path: Path, rel: str, text: str, qualname: str | None = None):
    result = analyze(tmp_path, rel, text)
    found = [f for f in result.module.functions if qualname is None or f.qualname == qualname]
    return [(e.kind, e.op, e.detail, e.verb, e.line) for f in found for e in f.side_effects]


def test_cfml_extensions_are_walked():
    assert LANGUAGE_BY_EXT[".cfm"] == LANGUAGE_BY_EXT[".cfc"] == "cfml"


def test_pages_become_routes_at_their_own_path(tmp_path: Path):
    assert routes(tmp_path, "index.cfm", "<p>hi</p>") == {("ANY", "/"): "index.cfm::index"}
    assert routes(tmp_path, "orders/index.cfm", "<p>hi</p>") == {("ANY", "/orders/"): "orders/index.cfm::orders/index"}
    assert routes(tmp_path, "orders/list.cfm", "<p>hi</p>") == {
        ("ANY", "/orders/list.cfm"): "orders/list.cfm::orders/list"
    }


def test_the_request_prelude_is_not_a_url(tmp_path: Path):
    assert routes(tmp_path, "Application.cfm", "<cfparam name='url.x' default='1'>") == {}
    # Application.cfc is a component: no route, but its functions are read.
    result = analyze(tmp_path, "Application.cfc", "<cfcomponent><cffunction name='onRequestStart'></cffunction></cfcomponent>")
    assert result.entry_points == []
    assert [f.qualname for f in result.module.functions] == ["Application.onRequestStart"]


def test_remote_component_methods_are_routes(tmp_path: Path):
    found = routes(
        tmp_path,
        "api/Orders.cfc",
        """<cfcomponent>
  <cffunction name="list" access="remote" returntype="array"></cffunction>
  <cffunction name="save" access="public"></cffunction>
  <cffunction name="drop" access="remote"></cffunction>
</cfcomponent>
""",
    )
    assert found == {
        ("ANY", "/api/Orders.cfc?method=list"): "api/Orders.cfc::Orders.list",
        ("ANY", "/api/Orders.cfc?method=drop"): "api/Orders.cfc::Orders.drop",
    }


def test_coldbox_handler_actions(tmp_path: Path):
    found = routes(
        tmp_path,
        "handlers/admin/Users.cfc",
        """<cfcomponent extends="coldbox.system.EventHandler">
  <cffunction name="index" access="public"></cffunction>
  <cffunction name="show" access="public"></cffunction>
  <cffunction name="onMissingAction" access="public"></cffunction>
  <cffunction name="helper" access="private"></cffunction>
</cfcomponent>
""",
    )
    assert found == {
        ("ANY", "/admin/Users"): "handlers/admin/Users.cfc::Users.index",
        ("ANY", "/admin/Users/show"): "handlers/admin/Users.cfc::Users.show",
    }


def test_a_component_that_does_not_extend_EventHandler_is_not_a_handler(tmp_path: Path):
    found = routes(
        tmp_path,
        "handlers/Thing.cfc",
        '<cfcomponent extends="model.Base"><cffunction name="index" access="public"></cffunction></cfcomponent>',
    )
    assert found == {}


def test_fw1_controller_actions(tmp_path: Path):
    found = routes(
        tmp_path,
        "controllers/registrations.cfc",
        """<cfcomponent>
  <cffunction name="before" access="public"><cfargument name="rc" type="struct"></cffunction>
  <cffunction name="create" access="public">
    <cfargument name="rc" type="struct">
    <cfset rc.id = 1>
  </cffunction>
  <cffunction name="helper" access="public"><cfargument name="x" type="string"></cffunction>
  <cffunction name="secret" access="private"><cfargument name="rc" type="struct"></cffunction>
</cfcomponent>
""",
    )
    assert found == {
        ("ANY", "/index.cfm?action=registrations.create"): "controllers/registrations.cfc::registrations.create"
    }


def test_side_effects_cover_the_documented_kinds(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        """<cfquery name="a" datasource="d">INSERT INTO orders (id) VALUES (1)</cfquery>
<cfquery name="b" datasource="d">SELECT * FROM orders</cfquery>
<cfstoredproc procedure="dbo.Archive" datasource="d"></cfstoredproc>
<cfhttp url="https://api.example.com/charge" method="post"></cfhttp>
<cfhttp url="https://api.example.com/rates"></cfhttp>
<cfmail to="a@example.com" from="b@example.com" subject="x">hi</cfmail>
<cffile action="write" file="/tmp/out.csv">
<cffile action="read" file="/tmp/in.csv">
<cflogin>
  <cflocation url="/login.cfm">
</cflogin>
""",
    ) == [
        ("db", "write", "orders", "INSERT", 1),
        ("db", "read", "orders", "SELECT", 2),
        ("db", "unknown", "dbo.Archive", "stored procedure", 3),
        ("http_out", "write", "https://api.example.com/charge", "post", 4),
        ("http_out", "read", "https://api.example.com/rates", "get", 5),
        ("email", "write", "", "send", 6),
        ("file", "write", "/tmp/out.csv", "write", 7),
        ("file", "read", "/tmp/in.csv", "read", 8),
        ("auth", "read", "", "cflogin", 9),
    ]


def test_script_calls_are_side_effects(tmp_path: Path):
    assert effects(
        tmp_path,
        "lib/Mailer.cfc",
        """component {
    public void function send(required string to) {
        cfmail(to=arguments.to, from="x@example.com", subject="hi") {
            writeOutput("body");
        }
        queryExecute("DELETE FROM mail_log WHERE address = ?", [arguments.to]);
    }
}
""",
    ) == [
        ("email", "write", "", "send", 3),
        ("db", "write", "mail_log", "DELETE", 6),
    ]


def test_a_query_of_queries_is_not_a_database_read(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        '<cfquery name="mem" dbtype="query">SELECT * FROM q1</cfquery>',
    ) == []


def test_sql_that_cannot_be_classified_is_never_read_only(tmp_path: Path):
    assert effects(tmp_path, "p.cfm", '<cfquery name="x" datasource="d">#variables.sql#</cfquery>') == [
        ("db", "unknown", "", "dynamic sql (interpolated)", 1)
    ]
    assert effects(tmp_path, "p.cfm", '<cfset r = queryExecute(variables.sql)>') == [
        ("db", "unknown", "", "queryExecute", 1)
    ]


def test_a_stored_procedure_is_a_write_to_review_not_a_read():
    from legacy2mcp.analysis.model import SideEffect

    effect = SideEffect(kind="db", op="unknown", call="cfstoredproc", line=4,
                        detail="dbo.Archive", verb="stored procedure")
    level, reason = rules.classify_effect(effect, "dbo.Archive")
    assert level == rules.LOW
    assert "dbo.Archive" in reason and "not visible" in reason


def test_inputs_and_where_a_caller_supplies_them(tmp_path: Path):
    found = analyze(
        tmp_path,
        "register.cfm",
        """<cfparam name="form.email" default="">
<cfset id = url.id>
<cfset echo = form.email>
<cfset name = rc.name>
<cfset rc.written = 1>
""",
    )
    params = {p.name: p.location for p in found.entry_points[0].params}
    assert params == {"email": "form", "id": "query", "name": None}
    assert "written" not in params  # a scope write is not an input


def test_arguments_and_framework_inputs(tmp_path: Path):
    arguments = analyze(
        tmp_path,
        "api/Orders.cfc",
        """<cfcomponent>
  <cffunction name="show" access="remote">
    <cfargument name="orderId" type="numeric" required="true">
    <cfargument name="verbose" type="boolean" required="false">
  </cffunction>
</cfcomponent>
""",
    ).entry_points[0]
    assert [(p.name, p.type, p.required, p.location) for p in arguments.params] == [
        ("orderId", "numeric", True, None),
        ("verbose", "boolean", False, None),
    ]

    coldbox = analyze(
        tmp_path,
        "handlers/Orders.cfc",
        """<cfcomponent extends="coldbox.system.EventHandler">
  <cffunction name="show" access="public">
    <cfargument name="event" type="any">
    <cfset var id = event.getValue("id")>
  </cffunction>
</cfcomponent>
""",
    ).entry_points[0]
    assert {p.name: p.location for p in coldbox.params} == {"event": None, "id": None}


def test_an_included_page_is_followed_and_its_write_is_not_dropped(tmp_path: Path):
    root = tmp_path / "site"
    (root / "admin").mkdir(parents=True)
    (root / "includes").mkdir(parents=True)
    (root / "admin" / "report.cfm").write_text('<cfinclude template="../includes/_audit.cfm">\n')
    (root / "includes" / "_audit.cfm").write_text(
        '<cfquery datasource="d">\n  INSERT INTO audit_log (actor) VALUES (1)\n</cfquery>\n'
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /admin/report.cfm")
    assert flow.risk == "low_risk_write"
    assert any(step.kind == "call" and step.function.endswith("includes/_audit") for step in flow.steps)
    assert any(reason.where == "includes/_audit.cfm:1" for reason in flow.reasons)


def test_a_write_behind_a_service_object_is_not_read_only(tmp_path: Path):
    root = tmp_path / "site"
    (root / "model").mkdir(parents=True)
    (root / "model" / "RegistrationService.cfc").write_text(
        """<cfcomponent>
  <cffunction name="register" access="public">
    <cfargument name="email" type="string" required="true">
    <cfquery datasource="d">INSERT INTO registrations (email) VALUES ('#arguments.email#')</cfquery>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "register.cfm").write_text(
        """<cfset svc = createObject("component", "model.RegistrationService")>
<cfset svc.register(form.email)>
"""
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /register.cfm")
    assert flow.risk == "low_risk_write"
    assert flow.authenticated is False
    assert any(step.kind == "call" and step.function.endswith("RegistrationService.register") for step in flow.steps)


def test_a_method_chained_off_getInstance_is_followed(tmp_path: Path):
    root = tmp_path / "site"
    (root / "model").mkdir(parents=True)
    (root / "handlers").mkdir(parents=True)
    (root / "model" / "RegistrationService.cfc").write_text(
        """<cfcomponent>
  <cffunction name="cancel" access="public">
    <cfargument name="id" type="numeric" required="true">
    <cfquery datasource="d">DELETE FROM registrations WHERE id = #arguments.id#</cfquery>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "handlers" / "Registrations.cfc").write_text(
        """<cfcomponent extends="coldbox.system.EventHandler">
  <cffunction name="cancel" access="public">
    <cfargument name="event" type="any">
    <cfset getInstance("model.RegistrationService").cancel(event.getValue("id"))>
  </cffunction>
</cfcomponent>
"""
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /Registrations/cancel")
    assert flow.risk == "high_risk"
    assert any("deletes registrations" in reason.text for reason in flow.reasons)


def test_a_script_component_is_read(tmp_path: Path):
    result = analyze(
        tmp_path,
        "lib/ReportMailer.cfc",
        """component output="false" {
    property name="datasource";

    public void function sendSummary(required string to, required string body) {
        cfmail(to=arguments.to, from="r@example.com", subject="Summary") {
            writeOutput(arguments.body);
        }
        fileWrite("/var/log/reports.log", arguments.to);
    }

    remote struct function health() {
        return { "ok": true };
    }
}
""",
    )
    # The component body itself declares a property and two functions, so it
    # has no code of its own and is not kept as a function.
    assert [(f.qualname, f.line) for f in result.module.functions] == [
        ("ReportMailer.sendSummary", 4),
        ("ReportMailer.health", 11),
    ]
    assert [(s.kind, s.op) for s in result.module.functions[0].side_effects] == [("email", "write"), ("file", "write")]
    assert [(p.name, p.type, p.required) for p in result.module.functions[0].params] == [
        ("to", "string", True),
        ("body", "string", True),
    ]
    assert {(e.method, e.path) for e in result.entry_points} == {("ANY", "/lib/ReportMailer.cfc?method=health")}


def test_a_byte_order_mark_does_not_hide_a_script_component(tmp_path: Path):
    # ColdBox's own JDBCStore.cfc starts with one; left in place it would stop
    # the file being read as a script component and its queries would vanish.
    result = analyze(
        tmp_path,
        "lib/Store.cfc",
        "\ufeffcomponent {\n"
        '    public void function purge() {\n'
        '        queryExecute("DELETE FROM cache");\n'
        "    }\n"
        "}\n",
    )
    assert result.module.parse_error is None
    assert [(s.kind, s.op, s.detail) for s in result.module.functions[0].side_effects] == [
        ("db", "write", "cache")
    ]


def test_a_script_block_inside_a_page(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        """<cfscript>
  function purge(id) {
    queryExecute("DELETE FROM sessions WHERE id = ?", [arguments.id]);
  }
  purge(url.id);
</cfscript>
""",
    ) == [("db", "write", "sessions", "DELETE", 3)]


def test_a_login_guard_is_authentication_and_a_branch_is_not(tmp_path: Path):
    guarded = analyze(
        tmp_path,
        "admin/refund.cfm",
        """<cflogin>
  <cfif NOT isUserLoggedIn()>
    <cflocation url="/login.cfm">
  </cfif>
</cflogin>
<cfquery datasource="d">DELETE FROM registrations WHERE id = #url.id#</cfquery>
""",
    )
    assert guarded.entry_points[0].middleware == ["cflogin"]

    # A <cflogin> block that only renders something is not a gate, and a page
    # that merely asks who is logged in must not be reported as authenticated.
    branch = analyze(
        tmp_path,
        "help.cfm",
        """<cflogin>
  <p>Please sign in.</p>
</cflogin>
<cfif isUserLoggedIn()><p>Welcome back</p></cfif>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert branch.entry_points[0].middleware == []


def test_getauthuser_inside_a_logged_in_branch_is_not_a_gate(tmp_path: Path):
    # The most common way this is written: show the name only when the caller is
    # already logged in. Anyone can fetch this page, so it is not authenticated.
    branch = analyze(
        tmp_path,
        "hello.cfm",
        """<cfif isUserLoggedIn()>
  <cfset who = getAuthUser() />
  <cfoutput>Hello #who#</cfoutput>
</cfif>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert branch.entry_points[0].middleware == []

    # The same call outside such a branch is a gate: it throws for a caller who
    # is not logged in.
    gate = analyze(
        tmp_path,
        "who.cfm",
        """<cfset who = getAuthUser() />
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert gate.entry_points[0].middleware == ["cflogin"]

    # An else branch is the other side of the same question, and a second
    # condition inside the block can open a gate again.
    other = analyze(
        tmp_path,
        "either.cfm",
        """<cfif isUserLoggedIn()>
  <cfset who = getAuthUser() />
<cfelse>
  <cfset who = getAuthUser() />
</cfif>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert other.entry_points[0].middleware == ["cflogin"]


def test_getauthuser_inside_a_script_login_branch_is_not_a_gate(tmp_path: Path):
    branch = analyze(
        tmp_path,
        "hello.cfm",
        """<cfscript>
  if ( isUserLoggedIn() ) {
    who = getAuthUser();
  }
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert branch.entry_points[0].middleware == []

    gate = analyze(
        tmp_path,
        "who.cfm",
        """<cfscript>
  who = getAuthUser();
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert gate.entry_points[0].middleware == ["cflogin"]


def test_a_braceless_script_login_branch_is_not_a_gate(tmp_path: Path):
    # CFScript allows a single statement with no braces; that body is the
    # logged-in side of the question too, so it proves nothing about the page.
    same_line = analyze(
        tmp_path,
        "hello.cfm",
        """<cfscript>
  if (isUserLoggedIn()) who = getAuthUser();
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert same_line.entry_points[0].middleware == []

    next_line = analyze(
        tmp_path,
        "hello2.cfm",
        """<cfscript>
  if (isUserLoggedIn())
      who = getAuthUser();
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert next_line.entry_points[0].middleware == []

    # A comment line between the `if` and its body is not the body.
    commented = analyze(
        tmp_path,
        "hello4.cfm",
        """<cfscript>
  if (isUserLoggedIn())
  // greet
  who = getAuthUser();
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert commented.entry_points[0].middleware == []

    # A real gate after the masked statement still counts.
    followed = analyze(
        tmp_path,
        "hello3.cfm",
        """<cfscript>
  if (isUserLoggedIn()) who = getAuthUser();
  admin = getAuthUser();
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert followed.entry_points[0].middleware == ["cflogin"]


def test_a_gate_written_in_a_script_condition_still_counts(tmp_path: Path):
    # getAuthUser() throws when nobody is logged in, so asking about it in the
    # condition gates the page even though the branch body is not the gate.
    first = analyze(
        tmp_path,
        "who.cfm",
        """<cfscript>
  if (getAuthUser() != "") {
    x = 1;
  }
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert first.entry_points[0].middleware == ["cflogin"]

    second = analyze(
        tmp_path,
        "admin.cfm",
        """<cfscript>
  if (isUserLoggedIn() && getAuthUser() == "admin") {
    a = 1;
  }
</cfscript>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert second.entry_points[0].middleware == ["cflogin"]

    # The tag form of the same thing, for the same reason.
    tag = analyze(
        tmp_path,
        "who_tag.cfm",
        """<cfif getAuthUser() NEQ "">
  <cfset x = 1>
</cfif>
<cfquery datasource="d">DELETE FROM notes WHERE id = #url.id#</cfquery>
""",
    )
    assert tag.entry_points[0].middleware == ["cflogin"]


def test_an_unclosed_cflogin_does_not_authenticate_the_next_function(tmp_path: Path):
    # A file this broken is not CFML that runs, but the safe answer is still
    # "not authenticated": a guard left open must not leak into the next unit.
    result = analyze(
        tmp_path,
        "api/Orders.cfc",
        """<cfcomponent>
  <cffunction name="broken" access="remote">
    <cflogin>
  </cffunction>
  <cffunction name="save" access="remote">
    <cfquery datasource="d">DELETE FROM orders</cfquery>
  </cffunction>
</cfcomponent>
""",
    )
    middleware = {e.path: e.middleware for e in result.entry_points}
    assert middleware["/api/Orders.cfc?method=save"] == []


def test_parse_failure_is_recorded_not_fatal(tmp_path: Path):
    broken = analyze(tmp_path, "p.cfm", "<cfscript>\n  function ok() {\n    return 1;\n  }\n")
    assert broken.module.parse_error is not None
    assert broken.module.language == "cfml"

    # A tag the scanner cannot read does not hide what follows it.
    recovered = analyze(
        tmp_path,
        "q.cfm",
        '<cfquery datasource="d" name="x>SELECT 1</cfquery>\n<cfquery datasource="d">DELETE FROM orders</cfquery>\n',
    )
    assert recovered.module.parse_error is not None
    assert [(s.kind, s.op, s.detail) for s in recovered.module.functions[0].side_effects] == [
        ("db", "write", "orders")
    ]


def test_commented_out_tags_are_ignored(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        """<!--- <cfquery datasource="d">DELETE FROM orders</cfquery> --->
<cfquery datasource="d">SELECT * FROM orders</cfquery>
""",
    ) == [("db", "read", "orders", "SELECT", 2)]


def test_component_level_code_is_kept_as_a_function(tmp_path: Path):
    result = analyze(
        tmp_path,
        "model/Bootstrap.cfc",
        """<cfcomponent>
  <cfset variables.ready = queryExecute("UPDATE settings SET value = 1")>
  <cffunction name="read" access="public">
    <cfquery datasource="d">SELECT * FROM settings</cfquery>
  </cffunction>
</cfcomponent>
""",
    )
    assert [f.qualname for f in result.module.functions] == ["Bootstrap", "Bootstrap.read"]
    assert [(s.kind, s.op, s.detail) for s in result.module.functions[0].side_effects] == [("db", "write", "settings")]


def test_nothing_in_the_scanned_repo_is_executed(tmp_path: Path):
    # A tag that would run a program, and a component that would be created:
    # both are read as text, and the run still produces an entry point.
    result = analyze(
        tmp_path,
        "p.cfm",
        """<cfexecute name="/bin/rm" arguments="-rf /" timeout="5">
<cfobject component="model.RegistrationService" name="svc">
<cfset svc.register(form.email)>
""",
    )
    assert result.module.parse_error is None
    assert [e.path for e in result.entry_points] == ["/p.cfm"]
    assert "model.RegistrationService.register" in result.module.functions[0].calls


def test_fixture_high_risk_flow_points_at_real_lines():
    analysis = run_analysis(FIXTURES / "cf_registrations")
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /admin/refund.cfm")
    assert flow.risk == "high_risk"
    assert flow.authenticated is True
    reasons = {r.text for r in flow.reasons}
    assert "sends data to an external service (api.stripe.com)" in reasons
    assert "sends email outside the system" in reasons
    root = FIXTURES / "cf_registrations"
    for reason in flow.reasons:
        assert reason.where, f"a reason must point at a line: {reason.text}"
        path, _, line = reason.where.rpartition(":")
        source = root / path
        assert source.is_file(), reason.where
        assert 1 <= int(line) <= len(source.read_text().splitlines()), reason.where


def test_fixture_summary_matches_the_fixture():
    analysis = run_analysis(FIXTURES / "cf_registrations")
    assert analysis.summary.languages["cfml"].files == 19
    assert analysis.summary.frameworks == ["cfml", "coldbox", "fw1"]
    assert analysis.summary.risk["high_risk"] == 2  # the admin refund and the handler that deletes
    # The unauthenticated write the issue asks for, and the one include-guarded
    # page whose guard lives in another file.
    flows = {f.entry_name: f for f in analysis.flows}
    assert flows["ANY /register.cfm"].risk == "low_risk_write"
    assert flows["ANY /register.cfm"].authenticated is False
    assert flows["ANY /admin/reports.cfm"].authenticated is False
    assert flows["ANY /index.cfm?action=registrations.create"].risk == "low_risk_write"


# -- dynamic SQL ------------------------------------------------------------


def test_an_interpolated_query_keeps_the_verb_and_table_read_from_the_literal_text(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        '<cfquery name="x" datasource="d">SELECT id FROM orders WHERE id = #url.id#</cfquery>',
    ) == [("db", "read", "orders", "SELECT (interpolated)", 1)]


def test_a_bound_hole_and_a_computed_value_are_not_reported(tmp_path: Path):
    # <cfqueryparam> binds the expression it is given, and #now()# is a value
    # the code computes rather than a variable a caller supplies.
    assert effects(
        tmp_path,
        "p.cfm",
        """<cfquery name="x" datasource="d">
  SELECT id FROM orders
  WHERE id = <cfqueryparam value="#url.id#" cfsqltype="cf_sql_integer">
  AND created_at < #now()#
</cfquery>""",
    ) == [("db", "read", "orders", "SELECT", 1)]


def test_a_doubled_hash_in_sql_is_a_literal_not_a_hole(tmp_path: Path):
    assert effects(
        tmp_path,
        "p.cfm",
        '<cfquery name="x" datasource="d">SELECT id FROM orders WHERE tag = \'a##b\'</cfquery>',
    ) == [("db", "read", "orders", "SELECT", 1)]


def test_the_interpolation_is_a_reason_and_does_not_change_the_risk(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "search.cfm").write_text(
        '<cfquery name="x" datasource="d">SELECT id FROM orders WHERE id = #url.id#</cfquery>\n'
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /search.cfm")
    assert flow.risk == "read_only"
    notes = [r for r in flow.reasons if "cfqueryparam" in r.text]
    assert len(notes) == 1
    assert notes[0].level == "info"
    assert notes[0].where == "search.cfm:1"
    assert "orders" in notes[0].text


def test_a_delete_with_interpolation_is_still_a_delete():
    from legacy2mcp.analysis.model import SideEffect

    effect = SideEffect(kind="db", op="write", call="cfquery", line=2, detail="orders",
                        verb="DELETE (interpolated)")
    assert rules.is_delete(effect)
    assert rules.classify_effect(effect, "orders")[0] == rules.HIGH


# -- tags and CFScript ------------------------------------------------------


def test_script_http_requests_are_reported_where_they_are_sent(tmp_path: Path):
    assert effects(
        tmp_path,
        "lib/Client.cfc",
        """component {
    public void function push(required string url) {
        var req = new http(url=arguments.url, method="post");
        req.send();
    }
    public void function dry(required string url) {
        var req = new http(url=arguments.url, method="put");
    }
    public void function inline(required string url) {
        new http(url=arguments.url, method="delete").send();
    }
}
""",
    ) == [
        ("http_out", "write", "", "post", 4),
        ("http_out", "write", "", "delete", 10),
    ]


def test_script_tag_as_function_forms_are_side_effects(tmp_path: Path):
    assert effects(
        tmp_path,
        "lib/Tools.cfc",
        """component {
    public void function save(required string path) {
        cffile(action="write", file=arguments.path, output="x");
        cfhttp(url="https://api.example.com/rates", method="get");
    }
}
""",
    ) == [
        ("file", "write", "", "write", 3),
        ("http_out", "read", "https://api.example.com/rates", "get", 4),
    ]


# -- routes -----------------------------------------------------------------


def test_a_login_check_in_application_cfc_gates_the_pages_it_covers(tmp_path: Path):
    root = tmp_path / "site"
    (root / "admin").mkdir(parents=True)
    (root / "admin" / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfset var who = getAuthUser()>
    <cfreturn true>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "admin" / "orders.cfm").write_text('<cfquery datasource="d">SELECT * FROM orders</cfquery>\n')
    (root / "public.cfm").write_text('<cfquery datasource="d">SELECT * FROM events</cfquery>\n')
    analysis = run_analysis(root)
    flows = {f.entry_name: f for f in analysis.flows}
    assert flows["ANY /admin/orders.cfm"].authenticated is True
    assert flows["ANY /public.cfm"].authenticated is False
    covered = next(e for e in analysis.entry_points if e.path == "/admin/orders.cfm")
    assert covered.middleware == ["admin/Application.cfc::onRequestStart"]


def test_an_application_cfc_prelude_gates_remote_component_methods_too(tmp_path: Path):
    # onRequestStart runs for every request in the tree, a remote method
    # call included; onRequest only wraps a template.
    root = tmp_path / "site"
    (root / "api").mkdir(parents=True)
    (root / "api" / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfset var who = getAuthUser()>
    <cfreturn true>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "api" / "Orders.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="list" access="remote" returntype="array">
    <cfquery datasource="d">SELECT * FROM orders</cfquery>
  </cffunction>
</cfcomponent>
"""
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /api/Orders.cfc?method=list")
    assert flow.authenticated is True


def test_onrequest_alone_does_not_gate_a_remote_method(tmp_path: Path):
    root = tmp_path / "site"
    (root / "api").mkdir(parents=True)
    (root / "api" / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequest" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfset var who = getAuthUser()>
    <cfinclude template="#arguments.targetPage#">
  </cffunction>
</cfcomponent>
"""
    )
    (root / "api" / "Orders.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="list" access="remote" returntype="array">
    <cfquery datasource="d">SELECT * FROM orders</cfquery>
  </cffunction>
</cfcomponent>
"""
    )
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /api/Orders.cfc?method=list")
    assert flow.authenticated is False


def test_application_cfc_is_a_gate_only_when_it_checks_the_caller(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfreturn true>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "orders.cfm").write_text('<cfquery datasource="d">SELECT * FROM orders</cfquery>\n')
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /orders.cfm")
    assert flow.authenticated is False


def test_the_closest_application_cfc_is_the_one_that_runs(tmp_path: Path):
    # ColdFusion runs the Application.cfc nearest the page, so a subdirectory's
    # own prelude is not extended by the one above it.
    root = tmp_path / "site"
    (root / "admin").mkdir(parents=True)
    (root / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfset var who = getAuthUser()>
    <cfreturn true>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "admin" / "Application.cfc").write_text(
        """<cfcomponent output="false">
  <cffunction name="onRequestStart" access="public" returntype="boolean">
    <cfargument name="targetPage" type="string" required="true">
    <cfreturn true>
  </cffunction>
</cfcomponent>
"""
    )
    (root / "admin" / "orders.cfm").write_text('<cfquery datasource="d">SELECT * FROM orders</cfquery>\n')
    (root / "public.cfm").write_text('<cfquery datasource="d">SELECT * FROM events</cfquery>\n')
    analysis = run_analysis(root)
    flows = {f.entry_name: f for f in analysis.flows}
    assert flows["ANY /public.cfm"].authenticated is True
    assert flows["ANY /admin/orders.cfm"].authenticated is False


# -- includes ---------------------------------------------------------------


def test_custom_tags_are_calls_into_another_file(tmp_path: Path):
    result = analyze(
        tmp_path,
        "pages/thanks.cfm",
        """<cf_status_badge seats="3">
<cfmodule template="../lib/badge.cfm">
<cfmodule name="status_badge">
<cfimport taglib="/tags" prefix="ui">
<ui:button label="Go">
<o:p>Pasted out of Word</o:p>
""",
    )
    assert result.module.functions[0].calls == ["customtags/status_badge", "lib/badge", "tags/button"]


def test_a_write_behind_a_custom_tag_is_not_dropped(tmp_path: Path):
    root = tmp_path / "site"
    (root / "customtags").mkdir(parents=True)
    (root / "customtags" / "audit.cfm").write_text(
        '<cfquery datasource="d">INSERT INTO audit_log (actor) VALUES (1)</cfquery>\n'
    )
    (root / "page.cfm").write_text("<cf_audit>\n")
    analysis = run_analysis(root)
    flow = next(f for f in analysis.flows if f.entry_name == "ANY /page.cfm")
    assert flow.risk == "low_risk_write"
    assert any(step.kind == "call" and step.function.endswith("customtags/audit") for step in flow.steps)


# -- encoding ---------------------------------------------------------------


def test_a_windows_1252_file_is_decoded_with_a_fallback(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    (root / "bulletin.cfm").write_bytes(b'<cffile action="read" file="/var/r\xe9sum\xe9.csv">\n')
    analysis = run_analysis(root)
    effect = analysis.modules[0].functions[0].side_effects[0]
    assert effect.detail == "/var/r\u00e9sum\u00e9.csv"


# -- the fixture covers all five --------------------------------------------


def test_fixture_covers_the_five_details():
    analysis = run_analysis(FIXTURES / "cf_registrations")
    flows = {f.entry_name: f for f in analysis.flows}
    modules = {m.path: m for m in analysis.modules}

    # Dynamic SQL: the read is still a read, and the hole is a reason.
    assert flows["ANY /search.cfm"].risk == "read_only"
    assert any("interpolating #variables#" in r.text for r in flows["ANY /search.cfm"].reasons)

    # Tags and CFScript: a script-syntax CFC's new http() and queryExecute().
    post = next(f for f in modules["lib/ReportMailer.cfc"].functions
                if f.qualname == "ReportMailer.postSummary")
    assert [(s.kind, s.op, s.verb) for s in post.side_effects] == [
        ("http_out", "write", "post"),
        ("db", "write", "INSERT (interpolated)"),
    ]

    # Routes: the Application.cfc prelude gates the pages under it.
    assert flows["ANY /reports/monthly.cfm"].authenticated is True

    # Includes: a custom tag is a call, in both spellings.
    assert "customtags/status_badge" in modules["thanks.cfm"].functions[0].calls

    # Encoding: a Windows-1252 page keeps its accented path.
    assert modules["bulletin.cfm"].functions[0].side_effects[0].detail == "/var/reports/inscrits-r\u00e9sum\u00e9.csv"
