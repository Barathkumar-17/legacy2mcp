"""Tests for the PL/SQL static analyzer."""

import pytest

from legacy2mcp.analysis.analyzers.plsql import (
    _ParseError,
    _tokenize,
)


def test_keywords_are_case_insensitive():
    tokens = _tokenize("CREATE OR REPLACE PROCEDURE Test")

    assert [token.value for token in tokens] == [
        "create", "or", "replace", "procedure", "test"
    ]


def test_comments_are_ignored_and_lines_preserved():
    tokens = _tokenize(
        "-- DELETE FROM accounts;\n"
        "/* UPDATE accounts\n"
        "SET balance = 0; */\n"
        "SELECT balance FROM accounts;"
    )

    assert tokens[0].is_word("select")
    assert tokens[0].line == 4
    assert not any(token.is_word("delete") for token in tokens)
    assert not any(token.is_word("update") for token in tokens)


def test_string_literal_is_not_executable_sql():
    tokens = _tokenize("'DELETE FROM accounts'")

    assert len(tokens) == 1
    assert tokens[0].kind == "string"
    assert not tokens[0].is_word("delete")


def test_doubled_quotes():
    tokens = _tokenize("'It''s valid'")

    assert tokens[0].value == "It's valid"


@pytest.mark.parametrize(
    "source",
    [
        "q'[It's valid]'",
        "q'{It's valid}'",
        "q'(It's valid)'",
        "q'<It's valid>'",
        "q'!It's valid!'",
        "nq'[It's valid]'",
    ],
)
def test_oracle_alternative_quoting(source):
    tokens = _tokenize(source)

    assert len(tokens) == 1
    assert tokens[0].kind == "string"
    assert tokens[0].value == "It's valid"


def test_quoted_identifier_preserves_case():
    tokens = _tokenize('"CustomerOrders"')

    assert tokens[0].kind == "identifier"
    assert tokens[0].value == "CustomerOrders"


def test_named_arguments():
    tokens = _tokenize("p_method => 'GET'")

    assert [token.value for token in tokens] == [
        "p_method", "=>", "GET"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "/* unclosed comment",
        "'unclosed string",
        '"unclosed identifier',
        "q'[unclosed alternative quote",
    ],
)
def test_invalid_source_raises_parse_error(source):
    with pytest.raises(_ParseError, match="line 1"):
        _tokenize(source)


def test_package_spec_exposes_public_declarations():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    source = """
    CREATE OR REPLACE PACKAGE billing AS
        PROCEDURE create_invoice(p_id NUMBER);
        FUNCTION get_balance(p_id NUMBER) RETURN NUMBER;
    END billing;
    /
    """

    public, definitions = _read_program(_tokenize(source))

    assert [routine.qualname for routine in public] == [
        "billing.create_invoice",
        "billing.get_balance",
    ]
    assert definitions == []


def test_package_body_contains_private_helpers():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    source = """
    CREATE OR REPLACE PACKAGE BODY billing AS
        PROCEDURE remove_invoice IS
        BEGIN
            DELETE FROM invoices;
        END remove_invoice;

        PROCEDURE cancel_invoice IS
        BEGIN
            remove_invoice;
        END cancel_invoice;
    END billing;
    /
    """

    public, definitions = _read_program(_tokenize(source))

    assert public == []
    assert [routine.qualname for routine in definitions] == [
        "billing.remove_invoice",
        "billing.cancel_invoice",
    ]


def test_nested_control_flow():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    source = """
    CREATE OR REPLACE PROCEDURE process_invoice AS
    BEGIN
        IF 1 = 1 THEN
            FOR item IN 1..5 LOOP
                BEGIN
                    NULL;
                END;
            END LOOP;
        END IF;
    END process_invoice;
    /
    """

    public, definitions = _read_program(_tokenize(source))

    assert len(public) == 1
    assert len(definitions) == 1
    assert definitions[0].name == "process_invoice"


def test_case_expression():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    source = """
    CREATE FUNCTION get_status RETURN VARCHAR2 AS
    BEGIN
        RETURN CASE WHEN 1 = 1 THEN 'yes' ELSE 'no' END;
    END get_status;
    /
    """

    public, definitions = _read_program(_tokenize(source))

    assert len(public) == 1
    assert definitions[0].name == "get_status"


def test_unclosed_package():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    with pytest.raises(_ParseError, match="Unclosed package"):
        _read_program(_tokenize(
            "CREATE PACKAGE billing AS PROCEDURE pay;"
        ))


def test_unclosed_procedure():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    with pytest.raises(_ParseError, match="Unclosed BEGIN"):
        _read_program(_tokenize(
            "CREATE PROCEDURE pay AS BEGIN NULL;"
        ))


def test_mismatched_control_block():
    from legacy2mcp.analysis.analyzers.plsql import _read_program

    source = """
    CREATE PROCEDURE pay AS
    BEGIN
        IF 1 = 1 THEN
            NULL;
        END LOOP;
    END pay;
    """

    with pytest.raises(_ParseError, match="Mismatched END"):
        _read_program(_tokenize(source))


@pytest.mark.parametrize(
    ("statement", "kind", "operation", "verb", "detail"),
    [
        (
            "INSERT INTO invoices VALUES (1);",
            "db", "write", "insert", "invoices",
        ),
        (
            "UPDATE invoices SET balance = 0;",
            "db", "write", "update", "invoices",
        ),
        (
            "DELETE FROM invoices WHERE id = 1;",
            "db", "write", "delete", "invoices",
        ),
        (
            "MERGE INTO billing.invoices USING incoming ON (1=1);",
            "db", "write", "merge", "billing.invoices",
        ),
        (
            "SELECT amount INTO result FROM invoices;",
            "db", "read", "select", "invoices",
        ),
        (
            "CURSOR c IS SELECT id FROM customers;",
            "db", "read", "select", "customers",
        ),
        (
            "UTL_HTTP.REQUEST('https://example.com');",
            "http_out", "write", "request", "",
        ),
        (
            "UTL_SMTP.WRITE_DATA(conn, message);",
            "email", "write", "write_data", "",
        ),
        (
            "UTL_MAIL.SEND(message);",
            "email", "write", "send", "",
        ),
        (
            "APEX_MAIL.SEND(message);",
            "email", "write", "send", "",
        ),
        (
            "DBMS_AQ.ENQUEUE(queue_name);",
            "queue", "write", "enqueue", "",
        ),
        (
            "UTL_FILE.PUT_LINE(handle, message);",
            "file", "write", "put_line", "",
        ),
        (
            "UTL_FILE.GET_LINE(handle, message);",
            "file", "read", "get_line", "",
        ),
        (
            "EXECUTE IMMEDIATE sql_text;",
            "db", "unknown", "execute immediate", "",
        ),
    ],
)
def test_side_effect_patterns(
    statement, kind, operation, verb, detail
):
    from legacy2mcp.analysis.analyzers.plsql import _side_effects

    effects = _side_effects(tuple(_tokenize(statement)))

    assert len(effects) == 1
    effect = effects[0]

    assert effect.kind == kind
    assert effect.op == operation
    assert effect.verb == verb
    assert effect.detail == detail
    assert effect.line == 1


def test_comments_and_strings_do_not_create_side_effects():
    from legacy2mcp.analysis.analyzers.plsql import _side_effects

    source = """
    -- DELETE FROM invoices;
    /* UTL_MAIL.SEND(message); */
    message := 'UPDATE invoices SET balance = 0';
    """

    assert _side_effects(tuple(_tokenize(source))) == []


def test_select_with_join():
    from legacy2mcp.analysis.analyzers.plsql import _side_effects

    source = """
    SELECT a.id INTO result
    FROM accounts a
    JOIN invoices i ON a.id = i.account_id;
    """

    effects = _side_effects(tuple(_tokenize(source)))

    assert [effect.detail for effect in effects] == [
        "accounts", "invoices"
    ]
    assert all(effect.op == "read" for effect in effects)


def test_select_for_update_flags_row_locks():
    from legacy2mcp.analysis.analyzers.plsql import _side_effects

    source = "SELECT id INTO result FROM accounts FOR UPDATE;"

    effects = _side_effects(tuple(_tokenize(source)))

    assert len(effects) == 2
    assert effects[0].op == "read"
    assert effects[1].op == "unknown"
    assert effects[1].verb == "select for update"



def test_effect_preserves_source_line():
    from legacy2mcp.analysis.analyzers.plsql import _side_effects

    source = "BEGIN\nNULL;\nDELETE FROM invoices;\nEND;"

    effects = _side_effects(tuple(_tokenize(source)))

    assert effects[0].line == 3


def test_package_calls_resolve_across_files(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "billing.pks").write_text("""
CREATE PACKAGE billing AS
    FUNCTION get_balance RETURN NUMBER;
    PROCEDURE record_invoice;
    PROCEDURE cancel_invoice;
END billing;
/
""")

    (tmp_path / "billing.pkb").write_text("""
CREATE PACKAGE BODY billing AS
    PROCEDURE remove_invoice IS
    BEGIN
        DELETE FROM invoices WHERE id = 1;
    END remove_invoice;

    FUNCTION get_balance RETURN NUMBER IS
        result NUMBER;
    BEGIN
        SELECT balance INTO result FROM accounts;
        RETURN result;
    END get_balance;

    PROCEDURE record_invoice IS
    BEGIN
        INSERT INTO invoices VALUES (1);
    END record_invoice;

    PROCEDURE cancel_invoice IS
    BEGIN
        remove_invoice;
    END cancel_invoice;
END billing;
/
""")

    analysis = run_analysis(tmp_path)
    flows = {flow.entry_name: flow for flow in analysis.flows}

    assert set(flows) == {
        "billing.get_balance",
        "billing.record_invoice",
        "billing.cancel_invoice",
    }

    assert flows["billing.get_balance"].risk == "read_only"
    assert flows["billing.record_invoice"].risk == "low_risk_write"

    cancellation = flows["billing.cancel_invoice"]

    assert cancellation.risk == "high_risk"
    assert (
        "billing.pkb::billing.remove_invoice"
        in cancellation.functions
    )

    assert any(
        reason.level == "high_risk"
        and "deletes" in reason.text
        and reason.where == "billing.pkb:5"
        for reason in cancellation.reasons
    )


def test_invalid_source_does_not_stop_scan(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "broken.pkb").write_text(
        "CREATE PACKAGE BODY broken AS PROCEDURE run;"
    )

    (tmp_path / "working.prc").write_text(
        "CREATE PROCEDURE example AS BEGIN NULL; END;"
    )

    analysis = run_analysis(tmp_path)
    modules = {module.path: module for module in analysis.modules}

    assert modules["broken.pkb"].parse_error
    assert modules["working.prc"].parse_error is None
    assert len(analysis.entry_points) == 1


@pytest.mark.parametrize(
    "extension", [".pks", ".pkb", ".sql", ".prc", ".fnc"]
)
def test_walk_recognizes_plsql(tmp_path, extension):
    from legacy2mcp.analysis.walk import walk

    (tmp_path / f"example{extension}").write_text(
        "CREATE OR REPLACE PACKAGE example AS END example;",
        encoding="utf-8",
    )

    result = walk(tmp_path)

    assert len(result.files) == 1
    assert result.files[0].language == "plsql"


def test_ords_routes_and_risks(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "routes.sql").write_text("""
BEGIN
    ORDS.DEFINE_MODULE(
        p_module_name => 'billing',
        p_base_path => '/billing/'
    );

    ORDS.DEFINE_TEMPLATE(
        p_module_name => 'billing',
        p_pattern => 'invoice/:id'
    );

    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoice/:id',
        p_method => 'GET',
        p_source => 'SELECT * FROM invoices WHERE id = :id'
    );

    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoice/:id',
        p_method => 'POST',
        p_source => q'[
            BEGIN
                INSERT INTO invoices VALUES (1);
            END;
        ]'
    );
END;
/
""")

    analysis = run_analysis(tmp_path)
    flows = {flow.method: flow for flow in analysis.flows}

    assert flows["GET"].risk == "read_only"
    assert flows["POST"].risk == "low_risk_write"
    assert flows["POST"].authenticated is False
    assert flows["GET"].path == "/billing/invoice/{id}"

    assert any(
        reason.level == "info"
        and "authentication" in reason.text
        for reason in flows["POST"].reasons
    )


def test_scheduler_stored_procedure(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "cleanup.prc").write_text("""
CREATE PROCEDURE cleanup AS
BEGIN
    DELETE FROM expired_records;
END cleanup;
/
""")

    (tmp_path / "jobs.sql").write_text("""
BEGIN
    DBMS_SCHEDULER.CREATE_JOB(
        job_name => 'cleanup_job',
        job_type => 'STORED_PROCEDURE',
        job_action => 'CLEANUP'
    );
END;
/
""")

    analysis = run_analysis(tmp_path)

    job = next(
        flow for flow in analysis.flows
        if flow.entry_kind == "scheduled_job"
    )

    assert job.risk == "high_risk"
    assert job.authenticated is None
    assert "cleanup.prc::cleanup" in job.functions


def test_scheduler_plsql_block(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "jobs.sql").write_text("""
BEGIN
    DBMS_SCHEDULER.CREATE_JOB(
        job_name => 'notify_job',
        job_type => 'PLSQL_BLOCK',
        job_action => 'BEGIN UTL_MAIL.SEND(message); END;'
    );
END;
/
""")

    analysis = run_analysis(tmp_path)

    assert len(analysis.flows) == 1
    assert analysis.flows[0].risk == "high_risk"


def test_legacy_dbms_job_submit(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "jobs.sql").write_text("""
BEGIN
    DBMS_JOB.SUBMIT(
        job_number,
        'DELETE FROM expired_records;'
    );
END;
/
""")

    analysis = run_analysis(tmp_path)

    assert len(analysis.flows) == 1
    assert analysis.flows[0].entry_kind == "scheduled_job"
    assert analysis.flows[0].risk == "high_risk"


def test_registration_inside_comment_is_ignored(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "example.sql").write_text("""
-- DBMS_JOB.SUBMIT(job, 'DELETE FROM accounts;');
""")

    assert run_analysis(tmp_path).entry_points == []


def test_dynamic_sql_is_flagged_in_flow(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "dynamic.prc").write_text("""
CREATE PROCEDURE dynamic_operation AS
BEGIN
    EXECUTE IMMEDIATE sql_text;
END dynamic_operation;
/
""")

    analysis = run_analysis(tmp_path)
    flow = analysis.flows[0]

    assert flow.risk != "read_only"

    assert any(
        "dynamic SQL" in reason.text
        and reason.where == "dynamic.prc:4"
        for reason in flow.reasons
    )


def test_unknown_ords_source_not_proposed_as_safe(tmp_path):
    from legacy2mcp.analysis.pipeline import run_analysis

    (tmp_path / "routes.sql").write_text("""
BEGIN
    ORDS.DEFINE_MODULE('billing', '/billing/');
    ORDS.DEFINE_TEMPLATE('billing', 'invoice');
    ORDS.DEFINE_HANDLER(
        p_module_name => 'billing',
        p_pattern => 'invoice',
        p_method => 'GET',
        p_source => generated_sql
    );
END;
/
""")

    analysis = run_analysis(tmp_path)

    assert len(analysis.flows) == 1
    assert analysis.flows[0].risk != "read_only"
    assert len(analysis.tools) == 1
    assert analysis.tools[0].safe is False
    assert analysis.tools[0].include is False


def test_merge_delete_clause_is_high_risk():
    from legacy2mcp.analysis.analyzers.plsql import _side_effects
    from legacy2mcp.analysis.risk.rules import classify_effect

    source = """
    MERGE INTO invoices i USING incoming n ON (i.id = n.id)
    WHEN MATCHED THEN
        UPDATE SET i.amount = n.amount
        DELETE WHERE i.amount = 0;
    """

    effects = _side_effects(tuple(_tokenize(source)))

    deletion = next(
        effect for effect in effects
        if effect.verb == "delete"
    )

    assert deletion.detail == "invoices"
    assert classify_effect(deletion)[0] == "high_risk"
