"""Language analyzers. Each one maps a source file to a `FileResult`."""

from __future__ import annotations

from legacy2mcp.analysis.analyzers import elixir, java, javascript, kotlin, perl, ruby, scala
from legacy2mcp.analysis.analyzers.base import Analyzer, FileResult, Mount
from legacy2mcp.analysis.analyzers.cfml import CFMLAnalyzer
from legacy2mcp.analysis.analyzers.elixir import ElixirAnalyzer
from legacy2mcp.analysis.analyzers.java import JavaAnalyzer
from legacy2mcp.analysis.analyzers.kotlin import KotlinAnalyzer
from legacy2mcp.analysis.analyzers.perl import PerlAnalyzer
from legacy2mcp.analysis.analyzers.plsql import PLSQLAnalyzer
from legacy2mcp.analysis.analyzers.python import PythonAnalyzer
from legacy2mcp.analysis.analyzers.ruby import RubyAnalyzer
from legacy2mcp.analysis.analyzers.scala import ScalaAnalyzer


def default_analyzers() -> list[Analyzer]:
    analyzers: list[Analyzer] = [PythonAnalyzer(), PLSQLAnalyzer(), CFMLAnalyzer()]
    if javascript.available():
        analyzers.append(javascript.JavaScriptAnalyzer())
    if java.available():
        analyzers.append(java.JavaAnalyzer())
    if kotlin.available():
        analyzers.append(kotlin.KotlinAnalyzer())
    if elixir.available():
        analyzers.append(elixir.ElixirAnalyzer())
    if scala.available():
        analyzers.append(scala.ScalaAnalyzer())
    if ruby.available():
        analyzers.append(ruby.RubyAnalyzer())
    if perl.available():
        analyzers.append(perl.PerlAnalyzer())
    return analyzers


__all__ = [
    "Analyzer",
    "CFMLAnalyzer",
    "ElixirAnalyzer",
    "FileResult",
    "JavaAnalyzer",
    "KotlinAnalyzer",
    "Mount",
    "PLSQLAnalyzer",
    "PerlAnalyzer",
    "PythonAnalyzer",
    "RubyAnalyzer",
    "ScalaAnalyzer",
    "default_analyzers",
]
