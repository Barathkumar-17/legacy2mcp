# legacy2mcp demo recording - driven by VHS (https://github.com/charmbracelet/vhs)
#
#   brew install vhs
#   vhs demo/demo.tape        # run from the repo root -- needs network access
#                             # to the public Swagger Petstore demo API, and
#                             # the analyze extra (tree-sitter) for part 4:
#                             # pip install -e ".[dev]" covers both
#
# Produces demo/legacy2mcp.gif and demo/legacy2mcp.mp4.
# Keep every Type line ASCII-only: VHS mistypes non-ASCII characters.

Output demo/legacy2mcp.gif
Output demo/legacy2mcp.mp4

Set Shell "bash"
Set FontSize 16
Set Width 1280
Set Height 720
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 30ms
Set Margin 0

# --- setup (hidden): prompt, PATH, clean slate ---
Hide
Type "export PS1='$ '"
Enter
Type "[ -d .venv ] && export PATH=$PWD/.venv/bin:$PATH"
Enter
Type "rm -rf config.yaml /tmp/ktor-report && clear"
Enter
Sleep 1s
Show

Type "# legacy2mcp: turn a WSDL, database, or REST API into safe, typed MCP tools"
Sleep 800ms
Enter
Sleep 1s

Type "# 1. Point it at a live REST API -- it finds the OpenAPI spec itself"
Enter
Sleep 400ms
Type "legacy2mcp init --rest-url https://petstore3.swagger.io/api/v3 --out config.yaml"
Enter
Sleep 4s

Type "# 2. Introspect -> one typed MCP tool per endpoint, read-only by default"
Enter
Sleep 400ms
Type "legacy2mcp inspect --config config.yaml | jq 'map(.name)'"
Enter
Sleep 3s

Type "# 3. Each tool carries a real JSON Schema, built from the live spec"
Enter
Sleep 400ms
Type "legacy2mcp inspect --config config.yaml | jq '.[2]'"
Enter
Sleep 3500ms

Type "# deletePet is in the spec too, but stays hidden: it's a write."
Enter
Type "# Every call is schema-validated. Every call is audit-logged."
Enter
Sleep 2500ms

Hide
Type "clear"
Enter
Show

Type "# 4. No API at all? Map the codebase first -- here a Kotlin Ktor backend"
Enter
Sleep 400ms
Type "legacy2mcp analyze tests/fixtures/analyze/ktor_shop --no-ai --out /tmp/ktor-report"
Enter
Sleep 4s

Type "# Every route traced to its side effects, with a risk per flow"
Enter
Sleep 400ms
Type "jq -r '.flows[] | [.risk, .entry_name] | @tsv' /tmp/ktor-report/analysis.json"
Enter
Sleep 4s

Type "# Also: SOAP/WSDL, 12 SQL dialects (now Teradata, Sybase ASE, Access),"
Enter
Type "# Elasticsearch/OpenSearch, Redis, Cassandra, SAP RFC, GraphQL, queues."
Enter
Sleep 3s

Hide
Type "rm -rf config.yaml /tmp/ktor-report"
Enter
Show
Sleep 500ms
