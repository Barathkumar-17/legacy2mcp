from __future__ import annotations

import pytest

from legacy2mcp import cli, doctor, start


def test_python_too_old_fails_with_fix():
    c = doctor.check_python((3, 9))
    assert c.status == "fail" and "3.10" in c.fix
    assert doctor.check_python((3, 12)).status == "ok"


def test_missing_analyze_extra_is_warning_with_install_command(monkeypatch):
    monkeypatch.setattr(doctor, "_has_module", lambda name: name != "tree_sitter")
    c = doctor.check_analyze()
    assert c.status == "warn"
    assert "tree-sitter" in c.detail and "legacy2mcp[analyze]" in c.fix


def test_missing_core_is_failure(monkeypatch):
    monkeypatch.setattr(doctor, "_has_module", lambda name: name != "zeep")
    checks = doctor.run_checks()
    assert doctor.exit_code(checks) == 1
    assert "FAIL" in doctor.render(checks)


def test_warnings_alone_do_not_fail(monkeypatch):
    monkeypatch.setattr(doctor, "_has_module", lambda name: name in doctor.CORE_MODULES)
    assert doctor.exit_code(doctor.run_checks()) == 0


def test_ai_key_absence_is_not_a_problem():
    assert doctor.check_ai_key({}).status == "ok"
    assert "ANTHROPIC_API_KEY" in doctor.check_ai_key({"ANTHROPIC_API_KEY": "x"}).detail


def test_doctor_config_check(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("not: [valid")
    assert doctor.check_config(str(bad)).status == "fail"
    assert doctor.check_config(str(tmp_path / "missing.yaml")).status == "fail"


def test_doctor_cli_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_has_module", lambda name: name != "zeep")
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor"])
    assert exc.value.code == 1
    assert "pip install --upgrade legacy2mcp" in capsys.readouterr().out


@pytest.mark.parametrize(
    "choice,value,expected",
    [
        ("1", "/src/app", ["analyze", "/src/app", "--no-ai", "--out", "./legacy2mcp-analysis"]),
        ("2", "http://x/?wsdl", ["init", "--wsdl-url", "http://x/?wsdl"]),
        ("3", "http://api", ["init", "--rest-url", "http://api"]),
        ("4", "http://site", ["init", "--webpage-url", "http://site"]),
    ],
)
def test_build_argv(choice, value, expected):
    assert start.build_argv(choice, value) == expected


def _answers(*vals):
    it = iter(vals)
    return lambda _prompt: next(it)


def test_start_codebase_runs_analyze_and_prints_next_steps(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_has_module", lambda name: True)
    ran = []
    code = start.run_start(ran.append, interactive=True, input_fn=_answers("1", str(tmp_path)))
    assert code == 0
    assert ran == [["analyze", str(tmp_path), "--no-ai", "--out", "./legacy2mcp-analysis"]]
    out = capsys.readouterr().out
    assert "report.html" in out and "legacy2mcp generate" in out


def test_start_wsdl_runs_init():
    ran = []
    assert start.run_start(ran.append, interactive=True, input_fn=_answers("2", "http://h/s?wsdl")) == 0
    assert ran == [["init", "--wsdl-url", "http://h/s?wsdl"]]


def test_start_missing_extra_stops_with_fix(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_has_module", lambda name: name != "pathspec")
    ran = []
    assert start.run_start(ran.append, interactive=True, input_fn=_answers("1", str(tmp_path))) == 1
    assert ran == [] and "legacy2mcp[analyze]" in capsys.readouterr().err


def test_start_without_tree_sitter_still_analyses_with_a_note(tmp_path, monkeypatch, capsys):
    # Only pathspec is required: Python projects need no tree-sitter.
    monkeypatch.setattr(doctor, "_has_module", lambda name: not name.startswith("tree_sitter"))
    ran = []
    assert start.run_start(ran.append, interactive=True, input_fn=_answers("1", str(tmp_path))) == 0
    assert ran and ran[0][0] == "analyze"
    assert "note:" in capsys.readouterr().err


def test_start_bad_input_and_non_interactive(tmp_path, capsys):
    ran = []
    assert start.run_start(ran.append, interactive=True, input_fn=_answers("9")) == 2
    assert start.run_start(ran.append, interactive=True, input_fn=_answers("1", str(tmp_path / "nope"))) in (1, 2)
    assert start.run_start(ran.append, interactive=False) == 2
    assert ran == []
