# fw-context-mcp — MCP Server

fw-context-mcp is an MCP (Model Context Protocol) server. fw-context-mcp exposes the fw-context symbol index as tools for AI assistants. fw-context-mcp communicates over **JSON-RPC 2.0**, through stdio.

## What it is

Your AI assistant (for example, Claude Code or OpenCode) starts fw-context-mcp as a persistent subprocess. fw-context-mcp provides **37 tools** to navigate embedded firmware codebases:

| Category | Tools |
|----------|-------|
| **Search & lookup** | `search_code`, `lookup_symbol`, `smart_search`, `semantic_search`, `search_bodies`, `search_content`, `find_variables` |
| **Understanding** | `get_file_map`, `get_source`, `explain_symbol`, `get_symbol_context`, `read_file` |
| **Call graph** | `find_callers`, `find_references`, `find_call_path`, `find_all_callers_recursive`, `find_callees_recursive`, `find_dead_code`, `find_hotspots`, `find_wrapper_callers`, `find_indirect_call_sites`, `find_indirect_targets`, `trace_data_flow`, `get_vector_table` |
| **Class analysis** | `get_inheritance_chain`, `get_class_members`, `get_template_instances`, `get_method_overrides` |
| **Index maintenance** | `get_project_status`, `get_build_info`, `check_dependencies`, `configure_llm`, `reindex_file`, `reset_index`, `list_projects`, `get_project_info`, `check_ollama` |

For the full tool reference, with schemas and examples, see **[Tools Reference](docs/tools.md)**.

Call `get_project_status` first in each session. It gives the health of the index and the list of the builds of the project. A project can hold more than one build: a board is a `variant`, and a program (for example the application or the bootloader) is an `image`. On a project of more than one build, each query tool needs the arguments of one build, as the error lists them: `variant`, `image`, or the two. A build without an image name needs only `variant`, and a build without a variant name needs only `image`. fw-context selects no build. A query without them gets an error that lists each build, and the agent repeats the call with the arguments of one build. See [A project of several builds](docs/tools.md#mcp-tools).

## Protocol

fw-context-mcp uses JSON-RPC 2.0 over stdin and stdout. Each line contains one JSON object. A newline character (`\n`) ends each line.

### Initialization

```
Client → Server:
  {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05",…}}

Server → Client:
  {"jsonrpc":"2.0","id":1,"result":{…}}

Client → Server:
  {"jsonrpc":"2.0","method":"notifications/initialized"}
```

### Calling a tool

```
Client → Server:
  {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_code","arguments":{"query":"uart init"}}}

Server → Client:
  {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"<json>"}],"isError":false}}
```

The `text` field is a JSON-encoded string. Parse the string to get the return value.

### Listing tools

```
Client → Server:  {"jsonrpc":"2.0","id":99,"method":"tools/list","params":{}}
Server → Client:  {"jsonrpc":"2.0","id":99,"result":{"tools":[{…},…]}}
```

## Integration

### Claude Code

```bash
# uv tool / pipx install (the program in ~/.local/bin)
claude mcp add --scope user fw-context fw-context-mcp

# source install, Linux and macOS
claude mcp add --scope user fw-context ~/.fw-context/.venv/bin/fw-context-mcp
```

```powershell
# source install, Windows
claude mcp add --scope user fw-context $HOME\.fw-context\.venv\Scripts\fw-context-mcp.exe
```

Run `fw-context ai-tools enable claude-code`, then `fw-context init`, to do this automatically. `fw-context init` sets up only the AI tools that you select. It also adds usage instructions to `CLAUDE.md` of the project (the default `--scope project`). With `--scope global`, it writes them to `~/.claude/CLAUDE.md`. With `--scope all`, it writes them to the two files.

### OpenCode

Add to `~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "fw-context": {
      "command": ["fw-context-mcp"],
      "enabled": true,
      "type": "local"
    }
  }
}
```
If `fw-context-mcp` is not on your PATH, use the full path:

| Installation | `command` |
|---|---|
| `uv tool` / `pipx`, Linux | `["/home/<user>/.local/bin/fw-context-mcp"]` |
| `uv tool` / `pipx`, macOS | `["/Users/<user>/.local/bin/fw-context-mcp"]` |
| `uv tool` / `pipx`, Windows | `["C:\\Users\\<user>\\.local\\bin\\fw-context-mcp.exe"]` |
| Source, Linux | `["/home/<user>/.fw-context/.venv/bin/fw-context-mcp"]` |
| Source, Windows | `["C:\\Users\\<user>\\.fw-context\\.venv\\Scripts\\fw-context-mcp.exe"]` |

JSON reads a backslash as the start of an escape sequence, thus a Windows
path in JSON has two backslashes (`\\`) or forward slashes.

### Other MCP clients

Start the server as a subprocess:

```bash
fw-context-mcp
```

If the program is not on your PATH, use the full path. For a `uv tool`
or `pipx` install, the program is at `~/.local/bin/fw-context-mcp`. For a
source install, it is at `~/.fw-context/.venv/bin/fw-context-mcp`. On
Windows the program has the extension `.exe`, and the venv has its
programs in `Scripts`. To find the path on your system, run
`which fw-context-mcp` on Linux and macOS, and `where.exe fw-context-mcp`
on Windows.

## Error handling

**JSON-RPC errors** (protocol level):
```json
{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Invalid request parameters"}}
```

**Tool-level errors** (the tool ran, but did not complete):
```json
{"result":{"content":[{"type":"text","text":"{\"error\": \"No index found for …\"}"}],"isError":false}}
```

Tool errors use `isError: false`. The tool call succeeded, but the result contains an error field. Only JSON-RPC protocol errors use the top-level `error` key.

### Staleness and the state of the index

Each query tool compares the files that its answer names with the index. When a file changed after the last index run, a list gets a leading row with `warning` and `"stale": true`, and a dict gets `stale_warning` and `stale`. The query does not reindex the file: the file-watcher daemon starts the index run.

When the index of the build of the query is not current, the answer also gives the state of the index. A list gets one more leading row, and a dict gets `index_state` and `index_warning`:

```json
[
  {"warning": "The index of this build is not current: files changed after the last index run. The watcher scheduled an index run. Wait until the run ends, …", "index_state": "pending"},
  {"warning": "Results can be out of date — 1 file(s) changed after the last index run.", "stale": true},
  {"name": "spi_init", …}
]
```

`index_state` is `"reindexing"` or `"pending"` (wait for the run), `"not_scheduled"` (no run updates the index: the warning names the command, or `get_project_status` names it), or `"failed"` (the last index run failed). See [The state of the index](docs/tools.md#the-state-of-the-index).

#### Ghost-record purge after file deletion

When a source file is deleted from disk (e.g. after a git branch switch),
the next `fw-context index` run automatically removes its symbols, references,
and edges from the index. The query-time staleness check now detects deleted
files and triggers a background reindex, which in turn runs the purge.

A safety guard prevents accidental mass deletion: the automatic purge aborts
when more than 20 percent of indexed files are missing from disk. This guards
against offline network mounts or a wrong project root.

Configure the threshold in `.fw-context/config.toml`:

```toml
[index]
purge_max_missing_percent = 20   # default; set to 100 to disable the guard
```

The log contains a warning when the guard blocks a purge:

```
Ghost-file purge aborted: 150/200 files (75.0%) missing from disk (threshold 20%).
Possible offline mount or wrong project root.
```

### Database corruption

No query tool checks the integrity of the database, because the check reads the full file. A query that reads a damaged page fails with the error of SQLite, for example `database disk image is malformed`:

- A query tool gives a dict that holds `error` with that text.
- `get_project_status` and `get_build_info` fail as a call: the client gets an error of the tool with that text.

To find if the database is damaged, call `check_dependencies`. Its check `db-integrity` runs `PRAGMA quick_check` at each call, and it does not change the database. The check has `status: "error"` when it cannot read the database, and its `message` tells the cause. When the message shows damage (for example `malformed`), call `reset_index(confirm=true)` to delete the database, and run `fw-context index` to make it again. A lock or a missing permission does not damage the database: repair that cause.

## Environment

- **CWD:** The server resolves the project root from its working directory when the request does not provide `project_root`. Launch the server from the firmware project root.
- **The core tools need no network connection** (search, lookup, source, graph). `smart_search` and `explain_symbol` can optionally use a local Ollama server.
- **The server asks PyPI for a newer release** in a background thread at server start. After a request that succeeded, it asks again only after 24 hours. A request that failed has no effect on the tools, and the next server start tries again. No tool waits for the request. `[updates] check = false` in the global config, or `FW_CONTEXT_NO_UPDATE_CHECK=1`, stops it. See [`[updates]`](docs/configuration.md#updates--release-check).
- **The server keeps one connection for the queries of each index database.** It opens that connection again after a reindex or an error of the connection. A call reads the config of the build through a short read-only connection.

## Debugging

```bash
# Manual tool listing
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | fw-context-mcp

# Ollama debug log (when debug_log is set in config)
# (Windows PowerShell: Get-Content -Wait -Encoding utf8 $HOME\.fw-context\llm-debug.jsonl)
tail -f ~/.fw-context/llm-debug.jsonl
```
