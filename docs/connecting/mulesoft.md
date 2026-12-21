# Connect a MuleSoft API

MuleSoft APIs can be described using RAML or OpenAPI. legacy2mcp currently accepts OpenAPI/Swagger documents for REST discovery; it does not read RAML directly. Export the API's OpenAPI specification from Anypoint API Designer or Exchange before using the workflow below.

## Tested system

The following checks were run locally against the current legacy2mcp checkout. They verify the OpenAPI-to-MCP workflow, not a MuleSoft runtime integration.

| Item | Value |
|---|---|
| Environment | Local Windows development environment, PowerShell |
| OpenAPI file discovery | OpenAPI `3.0.3` fixture |
| REST URL discovery | Local Python `http.server` mock (`mock_api.py`) serving an OpenAPI `3.0.0` document |
| Contract generation | `discover --openapi-file` completed with 2 operations |
| Config generation | `init --from-contract` generated a REST config |
| Tool inspection | `inspect` exposed the expected health and account tools |
| MCP execution | MCP Inspector called `legacy_getHealth`; the mock returned `{"status":"ok"}` |
| MuleSoft runtime | Not tested |
| RAML input or RAML-to-OpenAPI conversion | Not tested |

The local mock was a Python HTTP server, not a MuleSoft application. The successful tool call confirms that legacy2mcp could invoke the mock REST endpoint through MCP; it does not establish compatibility with a running Mule 4 application.

## Prerequisites

- Install legacy2mcp.
- Obtain an OpenAPI/Swagger document for the MuleSoft API.
- Have the API's base URL available if you intend to call the generated tools.
- Make sure the API is reachable from the machine running legacy2mcp.

Install legacy2mcp:

```bash
pip install legacy2mcp
```

## Export an OpenAPI document from Anypoint

If your API is described using RAML, export or obtain its OpenAPI specification through Anypoint API Designer or Exchange, if one is available.

legacy2mcp does not currently consume RAML directly. If you need to convert RAML to OpenAPI, use a suitable RAML-to-OpenAPI conversion tool and review the resulting document before discovery. This conversion workflow has not been tested as part of this guide.

Check the exported document for the expected paths, HTTP methods, parameters, request and response schemas, and server URL. Conversion can change or omit details, so do not assume the resulting OpenAPI document is equivalent to the original RAML without reviewing it.

## Generate a contract from the OpenAPI file

Use `discover --openapi-file` to read the local specification:

```bash
legacy2mcp discover \
  --openapi-file api.yaml \
  --out contract.yaml \
  --no-chat
```

Review `contract.yaml` before generating a server. Check the discovered operations, paths, parameters, read/write classification, and any `needs_review` notes.

## Generate and inspect the MCP configuration

Create a configuration from the reviewed contract:

```bash
legacy2mcp init \
  --from-contract contract.yaml \
  --out config.yaml \
  --no-chat
```

For file-based discovery, the generated REST configuration may contain `REPLACE_ME_BASE_URL`. Set `adapters[0].config.base_url` to the actual MuleSoft API base URL before running the server.

For example:

```yaml
adapters:
  - id: legacy
    type: rest
    config:
      base_url: https://your-anypoint-api.example.com/api
```

Keep the generated endpoint definitions and other configuration settings. The snippet above only illustrates where to set the base URL; it is not a complete replacement configuration.

Inspect the tools before connecting an MCP client:

```bash
legacy2mcp inspect --config config.yaml
```

Review the generated tools and remove operations that are not needed. Keep `allow_write_operations: false` unless write operations have been explicitly reviewed and are intended to be available.

## Alternative: discover from a live API URL

If the MuleSoft API is reachable and publishes an OpenAPI/Swagger document at one of the locations probed by legacy2mcp, you can use `init --rest-url` instead of supplying a local file:

```bash
legacy2mcp init \
  --rest-url https://your-anypoint-api.example.com/api \
  --out config.yaml \
  --no-html-report \
  --no-chat
```

The command probes common OpenAPI/Swagger locations under the supplied base URL. It needs to find a valid document; a reachable REST API URL alone does not guarantee automatic discovery will succeed.

If the API does not expose its specification at a probed location, export the document and use `discover --openapi-file` instead.

## Run the MCP server

After reviewing and completing the configuration, start the server:

```bash
legacy2mcp run --config config.yaml
```

Connect an MCP client to the stdio server and test only the operations that you have reviewed and are authorized to call.

## Gotchas

- **Use `discover --openapi-file`, not `init --openapi-file`.** The file-based OpenAPI discovery option belongs to the `discover` command. Use `init --from-contract` to generate a configuration from the resulting contract.

- **RAML is not a direct input.** Export OpenAPI from Anypoint or convert the RAML document first. Review the converted specification carefully.

- **A generated contract is not a live API test.** Static discovery checks the supplied specification; it does not prove that the API is reachable or that its operations behave as described.

- **Set the real base URL.** File-based discovery may leave `REPLACE_ME_BASE_URL` in the generated configuration.

- **Review the operation list.** Do not expose every operation from a large API by default. Remove unnecessary endpoints and keep writes disabled unless they have been deliberately reviewed.

- **Test with the intended credentials and environment.** A successful discovery does not establish that the eventual MCP server has the permissions required by the MuleSoft API.

This guide's local checks used a Python mock API. A running Mule 4 application, an Anypoint-hosted API, and RAML conversion remain unverified.
