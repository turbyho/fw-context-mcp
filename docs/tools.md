# Tools Reference

This is the complete reference for all fw-context CLI commands and MCP server tools.

## CLI commands

Each command that operates on one project takes `--project DIR`, the
project root. The default is the current directory. These commands take no
`--project`: `fw-context list`, `fw-context version`, `fw-context llm key`,
`fw-context llm login`, `fw-context llm logout`, `fw-context llm models`,
and `fw-context llm remove`.

### `fw-context index`

Build or update the symbol index from `compile_commands.json`.

> **Incremental by default.** `fw-context` reuses an existing
> `compile_commands.json`, and re-parses only the changed files. Use
> `--build` to force a clean build and a full re-index when needed, for
> example after an SDK update or a build system change. Use `--force` to
> skip the hash checks and force a re-index of all files, embeddings,
> and caches, without rebuilding, for example after a schema
> change or a tool update. `--force` keeps the LLM analysis: it comes
> from the cache. Use `--force-llm` to make the analysis again. That
> takes much longer than an index run.

A file is changed when its content, the content of a header that it
includes, or its compiler flags changed. fw-context compares hashes and no
file time: `git checkout` and `touch` start no parse, and a copy that keeps
an old time (`cp -p`) does. The `-D` macros of `[index] transient_defines`
(a build time, a build counter) do not count, see
[Configuration](configuration.md).

A run that stops before its end (a watchdog, `Ctrl+C`, a manual
`reindex_file`) keeps the files that it parsed: the run writes its manifest
each minute. The next run parses the other files. It also expands the
macros again, which the stopped run did not do. Each run does the steps
over the whole build (the slot edges, the SDK model, PageRank).

```bash
# Incremental (default) — reuse existing compile_commands.json, fast:
fw-context index

# Force clean build + full re-index:
fw-context index --build

# Force full re-index of all files, embeddings, and caches
# (skips the hash checks — use after schema changes or tool updates):
fw-context index --force

# Make the LLM analysis of each symbol again (takes hours on a large project):
fw-context index --force-llm

# Explicit path, verbose
fw-context index compile_commands.json -v

# Skip cross-references for faster indexing on large projects
fw-context index --no-refs

# Skip embeddings (no Ollama available)
fw-context index --no-embeddings

# Skip LLM symbol analysis
fw-context index --no-analyze

# Custom vendor and project directories
fw-context index --vendor-paths sdk third_party --project-paths src lib
```

| Option | Default | Description |
|--------|---------|-------------|
| `compile_commands.json` | from config | Path to the compilation database (skips build) |
| `--project DIR` | `.` | Project root directory |
| `--build` | off | Force a clean build and regenerate `compile_commands.json` |
| `--no-clean` | off | With `--build`: skip the clean step, and do an incremental build |
| `--vendor-paths DIR…` | `[index] vendor_paths` | Vendor and SDK directories, added to the directories that the build system detects. The option replaces `[index] vendor_paths`. A `[[build.variants]]` entry adds its own directories to it. |
| `--project-paths DIR…` | `[index] project_paths` | Project directories. They win over each vendor pattern. The option replaces `[index] project_paths`. A `[[build.variants]]` entry adds its own directories to it. |
| `--name NAME` | directory name | Project name override |
| `-j N`, `--jobs N` | `[index] jobs` (automatic) | Parse the translation units with N processes. The automatic count is one process for each physical core, and fewer when the free memory is short. `--jobs 1` uses no other process. The index is the same with each value. |
| `--no-refs` | off | Skip cross-reference / call graph indexing |
| `--embeddings` | `[index] index_embeddings` (`true`) | Generate symbol embeddings |
| `--no-embeddings` | off | Skip embedding generation. Wins over `--embeddings`. |
| `--analyze` | `[llm] analyze_symbols` (`true`) | Generate the LLM symbol analysis (summary, inputs, outputs) |
| `--no-analyze` | off | Skip LLM symbol analysis. Wins over `--analyze`. |
| `--analyze-vendor` | `[llm] analyze_vendor` (`false`) | Also analyze the vendor and SDK code |
| `--no-analyze-vendor` | off | Skip the analysis of the vendor and SDK code. Wins over `--analyze-vendor` and the config. |
| `--background` | off | The mode of the file-watcher daemon. The run does not rebuild a stale `compile_commands.json`, does not repair it, and prunes no registry rows. It builds only when the backend can build on its own. |
| `--force` | off | Force re-index of all files, embeddings, PageRank, and hotspot cache (skips the hash checks). The LLM analysis comes from the cache. |
| `--llm <profile>` | the profile of the project | The LLM profile of the analysis of this run. Without it, the command asks at its start on a terminal when two profiles or more can run. See [The LLM profile of one run](#the-llm-profile-of-one-run). |
| `--force-llm` | off | Make the LLM analysis of each symbol again. The analyses of the caches from before the command do not apply, and the new ones replace the entries of the local cache, and of the cache server when the token has `can_overwrite`. It turns on the analysis. With `--no-analyze`, the command stops with an error. A command that stops, or that does not reach each symbol (Ollama did not answer), leaves the old analyses of the symbols that it did not reach. The next `--force-llm` with the same chat model continues from the time of the first command: the file `force_llm.json` of the index keeps it until a command reaches each symbol. With an Ollama profile, it needs Ollama 0.30.1 or later. |
| `--variant NAME` | all variants | Restrict indexing to one build variant (name from `[[build.variants]]`) |
| `--variants A,B` | all variants | Comma-separated list of build variants to index |
| `--image NAME` | all images | Index only this image of the build (Zephyr sysbuild, ESP-IDF). The build stays complete. |
| `--exclude-image NAME` | none | Do not index this image of the build (repeatable) |
| `--no-prune` | off | Keep the global-registry rows that nothing on disk confirms |
| `--takeover` | off | Terminate another running foreground index run of this project instead of refusing |
| `-v` | off | Verbose progress output |

**Automatic build:**

Without `--build`, a run can build by itself.

A run that you start builds as `--build` does when the build is not there:
`compile_commands.json` does not exist, or a `directory` of its entries does
not exist. fw-context asks the compiler of each unit in that directory.
When fw-context cannot run the build (STM32CubeIDE, TI CCS, a
`[build] command` in a background run, or a background run of a backend
that compiles in your tree), the run stops with an error and does not
index. A run with an explicit `compile_commands.json`, or a project with
`[[build.variants]]`, does not do this check.

A run also builds when an index exists and one of these conditions is true:

- The build is not there (a background run).
- A source file on disk is not in `compile_commands.json`. Such a file has
  no translation unit, thus a reindex skips it.
- The tree has a different checkout than the index: another branch, or
  a detached HEAD at another commit (for example the commit of a tag).
  `compile_commands.json` belongs to the old checkout. For the rules of
  this comparison, see [`get_project_status`](#get_project_status).

The run builds only when the backend can build on its own (see
[Build Configuration](build.md#automatic-build)). Each build, this one and
one that you start, goes to `.fw-context/build/<variant>/out`, or
`.fw-context/build/default/out` for a project without variants.
`--build` and `--background` are mutually exclusive, except for this
automatic build.

When a run stops without an index (the build is not there, or the run
failed), fw-context writes the reason to `build_problem.json` next to the
index. Each answer of a query tool of the project gives the state
`"failed"` with that text. When a run of several builds went on after a
build that failed, the file has a text for each failed build, and only the
answers about these builds give the state (see [The state of the index](#the-state-of-the-index)).
`get_project_status` gives it as a reason, with the status
`reindex_needed`. The next run that indexes a build removes the text about
the project, and a run removes the texts of the builds that it indexed. `get_project_status` removes a reason that said the build is not
there when it finds the build again. A failed automatic build is not
paused: the next background run builds again.

#### The state of the index

When the index of the build of a query is not current, each answer of a
query tool says so. The maintenance tools do not:
`get_project_status` and `get_build_info` give `reindex_state` of each
build, from the full check of the build.

- A dict gets `index_state` and `index_warning`. For `"failed"` it also
  gets `build_warning`, the text of the failed run.
- A list gets a leading row `{"warning": …, "index_state": …}`.
- No `index_state` means that the quick checks of the query found no
  reason. They can miss a changed header, a changed file that the answer
  does not name, or a new source file when the answer is not empty.
  `get_project_status` does the full check.
- When a watch of the daemon does not work, a dict gets `watch_warning`
  and a list gets a leading row `{"warning": …, "watch_warning": true}`,
  also when the index is current. See
  [`watch_warning`](#watch_warning).

| `index_state` | When | What the caller does |
|---|---|---|
| `"reindexing"` | The index is not current, and an index run is active. | Waits, and repeats the call or `get_project_status` after about 30 s. Uses the old answer only when the user says so. |
| `"pending"` | The index is not current, and the watcher scheduled an index run. | The same as `"reindexing"`. |
| `"failed"` | The index is not current, and the last index run failed. | Gives the text to the user: it names the command. |
| `"not_scheduled"` | The index is not current, and no index run updates it. | Tells the user to run `fw-context index` (`--build` after a checkout, and for a new source file that fw-context does not build in the background). Where fw-context does not do that build (a database of the user, a build in an IDE, or a build system that fw-context does not know), the warning tells the user to make `compile_commands.json` outside of fw-context, then to run `fw-context index`. The warning and `get_project_status` name the same action. When the query cannot read the config, the warning names no command and sends you to `get_project_status`. |

An index run that is active or scheduled wins over `"failed"`: during the
run that repairs a failed run, the command of the failed run starts a
second run of the same work.

A query checks only what costs no scan: the checkout, a changed
`compile_commands.json`, the schema, the row format, an index without
full header tracking, and the files that the answer names. While an index
run is active or scheduled, and these checks find no reason, it also
compares the hash of each file of its build: the state then tells whether
the run changes this build. A build that the run does not change stays
current. Changed headers, a changed file that the answer does not name
while no run is active or scheduled, and a new source file in an answer
that is not empty are in the status tools only (`get_project_status`,
`get_build_info`).

**When another index run is in progress:**

Only one index run can own a project's index at a time. A manual run takes
the index before it builds anything, so a refused run never cleans the build
directory or rewrites `compile_commands.json`. This holds for a single build
and for `[[build.variants]]`.

- **A background run** (the file-watcher daemon starts these): a manual run
  always takes over. It sends `SIGTERM`, and the background run stops with
  exit code 75 (superseded); the daemon retries it later. A run that does
  not stop within 10 seconds gets `SIGKILL`.
- **Another foreground run**: the new run is refused with exit code 69, and
  the message names the PID of that run. Add `--takeover` to terminate it
  the same way and index anyway.
- **A `--background` run** never takes over from another run.

Before it sends `SIGTERM`, the run that takes over writes
`reindex.takeover` in the index directory, with its own PID and the PID of
the run that it stops. Thus the stopped run knows why it stopped:

| Cause of the `SIGTERM` | Exit code | Message | Daemon retries |
|---|---|---|---|
| Another index run takes over | 75 | `Superseded: …` | Yes |
| Anything else (a CI timeout, `kill`, the shutdown of the daemon) | 143 | `Terminated: …` | No |

A run that already released the index when the `SIGTERM` of a takeover
arrives ignores that signal. The other run only wanted the index, and it
already has it.

Each build runs in its own process group. When a run stops, it stops the
whole group, the compilers of `make -j`, `bear` and `pio` included, before
the other run builds in the same directory. A run that `SIGKILL` stops
cannot do that. It records its build group in `reindex.build`, and the next
run that owns the index stops that group first.

The build is not in the session of the terminal, thus it does not get the
`SIGHUP` of a closed terminal. The index run gets it, and stops as with a
foreign `SIGTERM`: `Terminated`, exit code 143, and the build group stops
too.

The signals and the process group of this section apply to Linux and
macOS. On Windows, fw-context asks a run to stop through a named stop event
in place of `SIGTERM`, and stops it with `TerminateProcess` in place of
`SIGKILL`. A build runs in a job object in place of a process group, and
the job object stops each process of the build. See
[File watcher and processes](platforms.md#file-watcher-and-processes).

**The global registry:**

`fw-context index` and `fw-context init` write this project into the global
registry at `~/.fw-context/projects.db`. Then they remove the rows that
nothing on disk confirms. The registry only grew before this, and two rows
of one name make the `project="<name>"` tool selector fail with an
ambiguity error.

A row stays when one of these conditions is true:

- An index database of that project ID is in the index directory.
- The project root holds a `.fw-context/config.toml` that declares that
  same project ID.

The command names each row that it removes, up to five names. To keep the
rows, use `--no-prune`. A live project can look stale: this happens when
its filesystem is not mounted, and its index is not in the default index
directory. If such a row goes, the next `init` or `index` of that project
writes it again.

A `--background` run removes no row. The file-watcher daemon starts those
runs, no flag can reach them, and their output goes to `reindex.log`.

For a multi-variant project, `fw-context index --build` builds and indexes
every variant. Use `--variant`, `--variants`, `--image`, or
`--exclude-image` to narrow the run. See
[Build Configuration → Multi-project and multi-image builds](build.md).

A build that fails does not stop the other builds. The command then
returns exit code 1, and stderr names each build that failed.

**Generating `compile_commands.json`:**

| Build system | Command |
|-------------|---------|
| **Zephyr** | `west build -b <board> -- -DCMAKE_EXPORT_COMPILE_COMMANDS=ON` |
| **PlatformIO** | `pio run --target compiledb` |
| **Mbed OS** | `fw-context index --build` (the Mbed OS backend records the commands of `mbed compile`) |
| **CMake** | `bear -- cmake --build build` or `cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON` |
| **Make** | `fw-context index --build` (the Makefile backend reads the log of `make -Bnkwp`), or `bear -- make` |
| **Custom** | `bear -- <your-build-command>` |

### `fw-context search`

Full-text search over indexed symbols from the command line.

```bash
fw-context search "uart_init"
fw-context search "spi transfer" --limit 10
fw-context search "ble_*"                # prefix wildcard
fw-context search '"i2c read"'           # exact phrase
fw-context search "uart_init" --variant nrf52840-dev --image app
```

The search reads ONE build, as each MCP query does. On a project of
several builds, give `--variant` and `--image` of one build. A search
without them, or with the options of no build, gets an error that lists
each build with its options, and the command returns 1. A variant that
the config declares and the index does not hold gets the command that
indexes it.
`fw-context status` lists the builds. A project of one build needs no
option.

### `fw-context status`

Show the state of the index, and of each build of the project.

```bash
$ fw-context status
Project : /home/user/firmware
Status  : reindex_needed
          1 of 2 builds are not up to date — nrf52840-dev/app: not_scheduled. Read reindex_reasons for the action, and builds for each build.
Builds  : 2
  nrf52840-dev/app      reindex_needed (not_scheduled)  symbols=29 464  files=896  indexed=2026-10-07 23:23:56
      compile_commands.json changed after the last index run. Run `fw-context index`.
  nrf52840-dev/mcuboot  ready                           symbols=14 329  files=778  indexed=2026-10-07 23:00:25
```

The command prints what the MCP tool
[`get_project_status`](#get_project_status) gives: the status and the
message of the project, then one line for each build with its status, the
state of the index run (`reindex_state`) when the build is not current,
its counts, and its reasons. A build without a variant name and an image
name shows as `(no name)`. A variant that the config declares and the index
does not hold gets the command that indexes it. A project that is not
initialized, that has no index, or whose config file cannot be used
(`config_error`) gets the message and the command returns 1. A value of a
config file that fw-context did not use gives a warning in the log on
stderr, as in each other command, and the exit code does not change.

### `fw-context list`

List all indexed projects.

```bash
$ fw-context list
PROJECT     PATH                    BUILDS  SYMBOLS  FILES  INDEXED
zephyr-app  /home/user/zephyr-app        7        -      -  2026-10-08 00:18:04
pio-app *   /home/user/pio-app           1    8 586    952  2026-10-04 16:20:45
```

The table shows what the MCP tool [`list_projects`](#list_projects)
gives. A project of several builds shows no counts (`-`): a file that two
builds compile is in the index of each, thus a sum counts it two times.
`fw-context status` gives the counts of each build. `*` marks a project
whose schema or row format is old, or whose compile_commands.json of a
build changed. `fw-context status` gives each reason, also a checkout, a
failed run and modified files. `INDEXED` is the time of the newest build.
`fw-context list -v` adds a line below each project with the path of its
index database (`db=…`).

### `fw-context db`

Manage the index database.

```bash
fw-context db list                   # list all builds
fw-context db stats <hash>           # show statistics for a build
fw-context db delete <hash>          # delete a specific build
fw-context db delete --all           # delete the entire index
fw-context db cleanup                # remove orphaned per-build artifacts
```

#### `fw-context db list`

List all rows of builds for a project, with per-row statistics. Each row
shows its label (`variant/image`, or `(no name)`), its state and its
description:

- `queried`, with a `*` marker: the row that the queries of its build
  read, the newest completed row of that `(variant, image)` pair.
- `indexing`: a row that an index run writes, or that a stopped run left.
- `older row`: an older row of a pair, which an interrupted run left.

The row shows the first 12 characters of its `config_hash`.
`fw-context db list -v` shows the full hash of 64 characters.

```bash
$ fw-context db list
Project: my-zephyr-app  path=/home/user/zephyr-app

*a1b2c3d4e5f6  nrf52840-dev/app  queried  branch: main
  First indexed:   2026-10-07 23:00:31     Last indexed:   2026-10-07 23:23:56
  Symbols:         29,464                  Files:          896  Refs:    81,203

*7f8e9d0c1b2a  nrf52840-dev/mcuboot  queried  branch: main
  First indexed:   2026-10-07 22:50:12     Last indexed:   2026-10-07 23:00:25
  Symbols:         14,329                  Files:          778  Refs:    40,117

* = the row that the queries of its build read
```

#### `fw-context db stats`

Show detailed statistics for a specific build: symbols by kind, LLM
analysis coverage, embedding count, reference count, PageRank coverage,
and more.

```bash
$ fw-context db stats a1b2c3d4e5f6
Build:          a1b2c3d4e5f6...
  Label:        nrf52840-dev/app
  Board:        nrf52840dk/nrf52840
  Description:  branch: main
  First indexed: 2026-10-07 23:00:31
  Last indexed: 2026-10-07 23:23:56
  ...

Symbols by kind:
  function                   9874
  macro                      7012
  variable                   4203
  ...
  ---                         ---
  TOTAL                     29464
  Definitions (is_definition=1): 18950

LLM analysis (project): 2980/2980 analyzed
LLM analysis (vendor):  0/5470 analyzed
  Skipped:        0 project, 0 vendor
  analyze_vendor: False
  Complete:       True
Embeddings:     29464 symbols with embeddings
Files:          896
References:     81203
Macros:         7012
Indirect calls: 156
Indirect edges: 412
Overrides:      42
Hotspot cache:  20
PageRank cov:   29464 / 29464 symbols
```

#### `fw-context db delete`

Delete a specific build, by its config hash. You can resolve a hash with
the first 12 or more characters.

```bash
fw-context db delete a1b2c3d4e5f6       # delete a build (interactive confirmation)
fw-context db delete a1b2c3d4e5f6 -y    # skip confirmation
fw-context db delete --all              # delete the entire index
fw-context db delete --all -y           # delete all without confirmation
```

`-y` is the short form of `--yes`.

You cannot delete a row that the queries of its build read (`queried` in
`fw-context db list`) without `--force`. The queries of that build then
read an older row of the build, or no row. You cannot delete an
`indexing` row without `--force`: a run that still writes it writes it
again when it ends, without the data of the delete. You cannot delete the
only build that the queries read: use `--all` instead.

#### `fw-context db cleanup`

Remove orphaned `compile_commands.<hash>.json` artifacts that have no
matching build in the index.

```bash
fw-context db cleanup                  # clean up for current project
fw-context db cleanup --project /path  # clean up for specific project
```

### `fw-context init`

Provision a project in one command: audit and fix dependencies, generate
`compile_commands.json` when possible, set up the AI tools that you
selected, and print a checklist of the remaining manual steps.

```bash
fw-context init                         # full provisioning (the selected AI tools)
fw-context init --quick                 # skip AI tool registration only
fw-context init --dry-run               # preview without writing
fw-context init --force                 # overwrite collisions
fw-context init --skip-doctor           # skip the dependency audit
fw-context init --skip-build            # skip compile_commands.json generation
fw-context init --non-interactive       # disable prompts (CI/pipe)
fw-context init --name NAME             # project name in the global registry
fw-context init --no-prune              # keep the stale global-registry rows
fw-context init --scope global          # write the global instruction files
fw-context init --instructions-only     # write the instructions, skip MCP registration
```

`--scope {all,global,project}` selects the instruction files, the skills
and the agents that `fw-context init` writes. The default is `project`:
only the files of the current project. `global` writes only the files in
your home directory, and `all` writes the two. The scope does not select
the AI tools: each scope uses the selection of the config, see
[`fw-context ai-tools`](#fw-context-ai-tools).

`--instructions-only` writes the instructions, and does not register the
MCP server.

`fw-context init` runs these steps, in order:

1. **Dependencies** — audit and auto-fix fixable issues, such as missing
   pip packages. Model pulls (`ollama pull`) never run in this step.
   `fw-context init` never removes a config value of the wrong type: only
   `fw-context doctor --fix --only config`, or a full
   `fw-context doctor --fix`, does that. `--skip-doctor` skips this step.
2. **LLM profiles** — convert the old `[llm]` backend keys (`ollama_url`,
   `model`, `chat_api_base` and the other keys) of the three config files
   to LLM profiles of the global config. This step runs before the first
   load of the config, because the old keys are an error. See
   [The old `[llm]` backend keys](configuration.md#the-old-llm-backend-keys).
   `--skip-doctor` does not skip this step.
3. **Build system** — detect the build system and its parameters, or ask
   for a missing value (see the interactive fallback below).
4. **Project ID** — generate the ID, and register the project in the
   global registry.
5. **Build environment** — detect the environment that the build needs on
   this machine, and write it to `.fw-context/local.toml`.
6. **Config files** — create the global config, `.fw-context/config.toml`
   and `.fw-context/local.toml` from their templates, or add the options
   that a file does not have.
7. **Build** — generate `compile_commands.json` when the project is
   buildable. A project of several variants builds with
   `fw-context index --build`.
8. **AI tools** — for each selected AI tool, register the MCP server and
   inject the instructions. Without a selection, ask for the tools and
   save the answer to the global config. fw-context detects no tool.
9. **Project files** — add the `.gitignore` entries, and install the
   skills and the agents of the selected AI tools.
10. **LLM** — configure the LLM backend (see the LLM step below).
11. **Embedding model** — detect the embedding model, and save it one time.
12. **Checklist** — print the remaining manual steps, grouped by category.

**Interactive fallback.** When build-system detection fails (no project
markers, no board, no FQBN), `fw-context init` asks for the missing value.
Each prompt has a default; press Enter to accept it. The answers are
written to `.fw-context/config.toml`. In a pipe, or with
`--non-interactive`, the missing value goes to the checklist instead.

The command is idempotent. A second run asks `Change? [y/N]` for each
value of the build that the project config sets (the build system and its
parameters), for the selection of the AI tools, and for an LLM backend
that a project file sets. Press Enter to keep the current value.

**The AI tools step.** The step shows the selected tools, and the config
file that selects each one. When the machine has no selection, it prints
the tools of the table below, and you give their numbers or IDs. `none`
tells that you use no AI tool. An empty answer selects nothing: the step
then writes no file of an AI tool, and the next run asks again. After
`Change? [y/N]`, the new selection goes to the global config (each
project), or to `.fw-context/local.toml` (this project only). In a pipe,
or with `--non-interactive`, the step asks no question: without a
selection, it writes no file, and the checklist names
`fw-context ai-tools enable <id>`.

**The LLM step.** The step tells where the LLM backend comes from. When a
project file sets it, the step asks `Change? [y/N]` first. Then it has two
steps:

1. **The services that you use.** The local Ollama is detected. An Ollama
   on another computer and the cloud services (Ollama Cloud, the ChatGPT
   plan, OpenRouter, DeepSeek, another OpenAI-compatible API) you select by
   numbers; the step sets up each one (the model, the key or the sign-in)
   and sends a test request. Enter sets up nothing.
2. **The service of the LLM analysis, and the service of the
   embeddings**: two lists of the services that are set up, the local
   Ollama first. Each row shows the model with its quality, its speed on
   this machine or its price, and ⚠ where the source code goes. The list
   of the LLM analysis also has `d`: no LLM analysis (`[llm]
   analyze_symbols = false`; the embeddings stay).

A profile that cannot run (no key, no sign-in) shows the command that
repairs it, and you cannot select it.
Enter keeps the current setting of a list. Option 0 (when
`.fw-context/local.toml` sets the chat or the embeddings, and
`.fw-context/config.toml` does not select the backend) removes those keys,
and the global settings then apply. In a project, each choice then asks:
this project only (`.fw-context/local.toml`), or each project (the global
default). An Ollama profile of the chat is also the Ollama profile of this
machine (see
[One Ollama profile for each machine](configuration.md#one-ollama-profile-for-each-machine)).
See [How config works](configuration.md#how-config-works).

In non-interactive mode, the LLM step writes nothing. When only the global
config sets the backend, the step prints the settings. When no file sets
it, the step prints how to configure it.

**The embedding model.** When no config file sets `[llm] embed_model`,
fw-context detects the model from the hardware. Step 11 saves that name
one time to the global config, thus a later detection cannot select a
different model. Nothing is saved when the LLM is off.

`--quick` skips step 8, and the skills and the agents of step 9. It still
creates the project ID, the config files, the `.gitignore` entries, and
runs the dependency audit, the build, and the checklist.

| Tool | ID | MCP registration (global) | Instructions, `--scope project` | Instructions, `--scope global` |
|------|----|---------------------------|---------------------------------|--------------------------------|
| Claude Code | `claude-code` | `claude mcp add --scope user` | `CLAUDE.md` | `~/.claude/CLAUDE.md` |
| OpenCode | `opencode` | `~/.config/opencode/opencode.json` | `AGENTS.md` | `~/.config/opencode/rules/fw-context.md` |
| Kilo Code | `kilocode` | `~/.config/kilo/kilo.json` | `AGENTS.md` | `~/.kilo/rules/fw-context.md` |
| Codex | `codex` | `codex mcp add` | `.codex/rules/fw-context.md` | `~/.codex/rules/fw-context.md` |
| Cursor | `cursor` | `~/.cursor/mcp.json` | `.cursor/rules/fw-context.mdc` | `~/.cursor/rules/fw-context.mdc` |

The MCP registration is global for each tool, and does not change with
`--scope`. A tool that one project disables (`[ai_tools]` in its
`local.toml`) thus keeps its registration: only the files of that project
are not written. Kilo Code and OpenCode read the same `AGENTS.md` of a
project. When the two are selected, the file gets one fw-context section.

The skill `fw-review` goes to the skill directory of each selected tool:
`.claude/skills`, `.opencode/skills`, `.kilo/skills`, `.cursor/skills`, and
for Codex `.agents/skills` (Codex does not read `.codex/skills`). With
`--scope global`, the directories are the same ones in the home directory,
for OpenCode `~/.config/opencode/skills`.

`fw-context init` writes no file and no directory of a tool that is not
selected. It does not remove and does not update the files that are there
for such a tool. When such an instruction file holds a fw-context section,
the command names the file.

A separate instruction file that fw-context owns (`.codex`, `.cursor`)
carries section markers. A later run updates the text between the markers
in place. A file that a version before 0.29.2 wrote has no markers, and
`fw-context init` skips it. Run `fw-context init --force` once to replace
such a file.

### `fw-context ai-tools`

Select the AI tools that `fw-context init` sets up. fw-context does not
detect them: an installed tool is not always a tool that you use.

```bash
fw-context ai-tools list                       # each tool, its state, the file that sets it
fw-context ai-tools enable claude-code cursor  # for this machine (the global config)
fw-context ai-tools disable cursor             # for this machine
fw-context ai-tools disable cursor --project   # only for the project of the current directory
fw-context ai-tools enable codex --project /path/to/project
```

The IDs are `claude-code`, `opencode`, `kilocode`, `codex` and `cursor`.
Without `--project`, `enable` and `disable` write the table `[ai_tools]` of
the global config. With `--project`, they write the table of
`.fw-context/local.toml` of that project, and the state applies only
there. The project must be one that `fw-context init` set up. Put
`--project` after the IDs when you give it no directory.

The commands write the config only. Run `fw-context init` in a project to
write the files of the selected tools. `disable` removes no file.

`list` shows the states that apply in the project of the current
directory, or with `--project DIR` in that project. See
[`[ai_tools]`](configuration.md#ai_tools--ai-tools).

### `fw-context quickstart`

Alias for `fw-context init --quick`. Provision the project, but skip AI
tool registration only. Use this command for CI, or when the AI tools
already work.

```bash
fw-context quickstart                  # deps + build + config + checklist
```

This command shares the `--project`, `--dry-run`, `--skip-doctor`,
`--skip-build`, `--non-interactive`, and `--name` flags with
`fw-context init`.

### `fw-context init-variants`

Manage `[[build.variants]]` in `.fw-context/config.toml`, for a project
that is already initialized. This command adds, removes, or lists build
variants, without re-running the agent and dependency provisioning.

```bash
fw-context init-variants list                          # list declared variants
fw-context init-variants add --name <name> --board <board>
fw-context init-variants add --name <name> --board <board> --description "text"
fw-context init-variants add --name <name> --env BOARD_ENV=DEV
fw-context init-variants remove <name>
```

| Subcommand | Description |
|-----------|-------------|
| `list` | Read `[[build.variants]]` from `config.toml` (what the config declares) |
| `add` | Append one variant to `config.toml` |
| `remove` | Remove one variant from `config.toml` |

`list` shows what the config declares. It does not show what fw-context
has indexed. After you add or remove a variant, run `fw-context index
--build` to index the new set. The `builds` list of the MCP tool
`get_project_status` shows what fw-context has indexed.

### `fw-context export`

Export the symbol index as portable JSON.

```bash
fw-context export                     # stdout
fw-context export -o index.json       # file
fw-context export --no-refs           # symbols only
fw-context export --variant nrf52840-dev --image app -o app.json
```

`-o` is the short form of `--output`.

The format is `fw-context-export/1`. This format is suitable for sharing
between machines, for debugging, or as input to other tools.

An export holds ONE build. `--variant` and `--image` select it as in
`fw-context search`. The JSON names the build: `config_hash`, `variant`,
`image` and `board`.

### `fw-context analyze`

Run LLM symbol analysis on an already-indexed project. This command is
useful when the index was built with `--no-analyze` and you want to add
analysis later. Without options, it analyzes only the symbols that have
no current analysis. To make the analysis of each symbol again, without
an index run, use `--force-llm`. It does what `fw-context index
--force-llm` does to the analysis, and the two continue each other.

The cache key of an analysis holds the code of the symbol, not the
prompt. Thus after a release with a new prompt, the earlier analyses stay
until `--force-llm`. Since 2026-10, the model also gets the definition of
a global variable (the initializer and the comment of its line). Thus the
next run analyses each global variable with a definition again one time,
without `--force-llm`, and embeds it again, because its summary changes.
A large firmware project can have 2000 or more global variables: on a paid
LLM profile, that run costs more than a usual run. A global variable in a
table that does not fit the context of the model gets no analysis
(`skip:toolarge`), as a function of that size.

```bash
fw-context analyze                        # analyze current project
fw-context analyze --project /path        # specific project
fw-context analyze --variant nrf52840-dev --image app   # one build
fw-context analyze --force-llm            # make each analysis again (takes hours on a large project)
fw-context analyze --force-llm --llm deepseek   # with another LLM profile, without a question
fw-context analyze --analyze-vendor       # also analyze the vendor and SDK code
fw-context analyze --no-analyze-vendor    # skip the vendor and SDK code
```

`--analyze-vendor` also analyzes the vendor and SDK code, as
`[llm] analyze_vendor = true` does. `--no-analyze-vendor` skips that code,
and wins over `--analyze-vendor` and the config.

The command holds the index lock of the project, as `fw-context index`
does. When an index run (also a background run) holds the index, the
command says so and waits for its end: it never stops the run. While the
command runs, the background reindex does not start. The status tools do
not report the analysis as an index run, thus an LLM does not wait for it.

Without `--variant` and `--image`, the command analyzes each build of the
project, and prints one line for each build. The analysis is
content-addressed, thus a symbol that one build already analyzed is not
sent to the model again. With the options of one build, it analyzes only
that build. Options that name no build get the error of
`fw-context search`, and the command returns 1. The command does not
change the time of the index run of a build.

fw-context generates the analysis for each function or method. fw-context
uses the full function body (through the libclang extent) and the callee
names, as supplementary context. fw-context stores the results in the
`llm_analysis` table, and denormalizes the results into the FTS5 index. So
symbols become searchable by their purpose, not only by their name.

Configure with `[llm] analyze_symbols` and `[llm] analyze_vendor` in
`~/.fw-context/config.toml`. The chat model and `num_ctx` are keys of the
selected LLM profile (`[llm.profiles.<name>]`, see
[Configuration](configuration.md)). With an `ollama` profile, `num_ctx` is
the upper limit of the context of the analysis: fw-context selects the
largest context that is as fast as the smallest one, from the measured
speed of the model on this machine, and writes it to the log. A manual run
measures. The background reindex and `reindex_file` use the stored
calibration, and `num_ctx` without one. A model that does not load at the
smallest context for memory stops the run with an error. See
[The context of the LLM analysis](configuration.md#the-context-of-the-llm-analysis).

### The LLM profile of one run

The project has one LLM profile, which the background reindex uses. A
manual `fw-context index` or `fw-context analyze` can use another one for
its LLM analysis, for example an API for a full `--force-llm` run:

- `--llm <profile>` selects the profile without a question. A profile
  that does not exist, or that has no API key or ChatGPT sign-in, stops
  the command with an error: fw-context never selects another profile in
  its place.
- Without `--llm`, the command asks at its start, before the parse of the
  sources. It asks only on a terminal in the foreground (not in a job
  started with `&`), not with `--background`, only when the run makes the
  LLM analysis (also through `--force-llm` or `--analyze`), and only when
  two profiles or more can run. Enter keeps the profile of the project,
  and so does no answer in 60 seconds. On Windows the question comes only
  when stdin is the console (not `< NUL`).
  `fw-context analyze` also tells how many definitions the analysis
  reads, and how many of them have no analysis.
- `--llm` of a run without the LLM analysis (`--no-analyze`) has no
  effect. A profile with a value that cannot be used stops the command;
  `fw-context doctor` names the value. The exit code of an error of
  `--llm` is 2 for `index` and 1 for `analyze`, as their other errors of
  the arguments.
- The profile changes the chat of the run only. The embeddings stay on
  their server and model: a different embedding model gives vectors of a
  different meaning. The timeout of the embeddings is two times the
  `timeout` of the profile of the run.
- At the end of the analysis, also after Ctrl-C or a stop, fw-context
  logs the usage that the provider reports: the requests, the input
  tokens (and the part from the cache of the provider), the output
  tokens, the cost when the provider reports it (OpenRouter), and the
  time. When a provider reports no usage, the line says so. fw-context
  does not estimate a price.

The analyses of one build can come from different models. `fw-context db
stats` shows the count of the analyses of each model, and the
`analysis` of `get_project_status` has `models` (model: count) beside
`model` (the model of the most analyses).

### `fw-context cache stats`

Show cache statistics for one or both tiers. The `--remote` flag queries
the server in real time, and shows a per-model breakdown with percentages.
When you run this command inside a project directory that has an existing
index, this flag also shows how many of that project's symbols the server
has cached.

```bash
fw-context cache stats                    # both tiers
fw-context cache stats --remote           # Tier 2 only (remote server)
```

Output:
```
$ fw-context cache stats --remote
Remote cache (Tier 2): https://fw-cache.example.com
  Total entries: 14486
  Newest entry:  2026-07-06 11:32:23
  Models:
    qwen2.5-coder:14b: 14476 (100%)
  Project cache: 3138/3138 cached (452361ffbf84f774)

$ fw-context cache stats
Local cache (Tier 1): 3160 entries  (/home/user/.fw-context/llm_cache.db)
Remote cache (Tier 2): https://fw-cache.example.com
  Total entries: 14486
  ...
  Project cache: 3138/3138 cached (452361ffbf84f774)
```

When the server gives no statistics, the line under the URL names the
cause, with the same causes as for `fw-context cache push`. For example:
`The server rejected the token (401/403) — check [cache_server] token`. The
exit status is 0, because this command only shows a status.

### `fw-context cache clear`

Delete cache entries for one or both tiers.

```bash
fw-context cache clear                    # local cache (Tier 1) only
fw-context cache clear --remote           # project's entries from server (Tier 2)
fw-context cache clear --all              # both tiers
fw-context cache clear --remote -y        # skip confirmation prompt
```

`-y` is the short form of `--yes`.

The `--remote` flag reads all the content hashes from the project's
`llm_analysis_cache` table, and sends the hashes to the server's
`POST /cache/clear` endpoint. This flag requires `[cache_server]` in
`.fw-context/local.toml`, and a token with `can_write` permission.

All clear operations are safe. fw-context rebuilds the cache entries
automatically, on the next `fw-context index --analyze` or
`fw-context analyze` run.

### `fw-context cache push`

Upload the local cache entries that the remote cache server does not have
yet. The server keeps each entry that it already has. To replace those
entries with the local ones, add `--overwrite`.

```bash
fw-context cache push                       # missing entries only, batch size from config (100)
fw-context cache push --batch 500           # larger batches for faster transfer
fw-context cache push --overwrite           # also replace the server's entries
```

The client never sends more than 1000 entries in one request, the most that
the server accepts; a larger `--batch` is capped at 1000. A `--batch` below
1 is a usage error. A `[cache_server] batch_size` below 1 stops the command
with exit status 1 and the message
`error: [cache_server] batch_size must be a positive integer, not <value>`.

This command requires `[cache_server]` and a token with `can_write`.
`--overwrite` also requires `can_overwrite`. The command reports progress in
batches, and ends with the number of entries inserted and already on the
server. It exits with status 1 when the server does not give its
statistics, or when the server refuses a write. A refused write stops the
push; no further batch goes. When the statistics fail, the message names
the cause:

| Cause | Message says |
|---|---|
| The server rejects the token (401/403) | check `[cache_server] token` |
| 429: the token failed too often | check the token, then wait and try again |
| The body is not a JSON object | a proxy can be in front of the server |
| No connection | check the URL and the network |

A local entry that breaks a limit of the server stays local. The command
does not send it, and lists it in a warning (the first five, then a count).
The other entries go. See [Cache Server](cache-server.md).

### `fw-context cache remote-init`

Interactive wizard to configure the remote cache server connection. This
wizard prompts you for the URL and the token. This wizard verifies
connectivity, and writes `[cache_server]` to `.fw-context/local.toml`.

```bash
fw-context cache remote-init                 # configure for current project
fw-context cache remote-init --project DIR   # configure for specific project
```

The wizard:

1. Shows the currently configured URL (if any)
2. Prompts for the server URL (press Enter to keep current or accept default)
3. Prompts for the authentication token (required — paste your read or read+write token)
4. Verifies the connection: calls ``/health`` then ``/cache/stats`` with the token
5. Writes the ``[cache_server]`` section to ``local.toml`` (idempotent)

Typical output:

```
No remote cache configured.

Cache server URL [https://fw-cache.example.com]: https://fw-cache.example.com

Token (paste your read or read+write token): <token>

Verifying connection to https://fw-cache.example.com ...
  Connected. Server has 14486 cached entries.

Remote cache configured: https://fw-cache.example.com
Config written to: /path/to/project/.fw-context/local.toml
Run 'fw-context cache stats --remote' to verify.
```

### `fw-context finetune`

Fine-tune the embedding model on project code. This command generates
synthetic training pairs from the symbol index, and trains the embedding
model to produce better vector representations of your codebase.

```bash
fw-context finetune                          # fine-tune on current project
fw-context finetune --project /path          # fine-tune on specific project
fw-context finetune --sample-limit 500       # limit training pairs
fw-context finetune --epochs 5               # number of training epochs
fw-context finetune --batch-size 32          # training batch size
```

This command requires the `st` extra: `pip install fw-context-mcp[st]`.
You can control the number of synthetic pairs with `--sample-limit`
(default 2000). More epochs and pairs give better quality, but take
more time.

### `fw-context doctor`

Audit the installation: check dependencies, database integrity, disk
space, and configuration. This command reports issues, and can attempt
automatic repairs.

```bash
fw-context doctor                    # audit, report issues
fw-context doctor --fix              # audit and attempt repair
fw-context doctor --json             # machine-readable JSON output
fw-context doctor --project /path    # audit specific project
fw-context doctor --only clang-resource,disk-space   # run only these checks
fw-context doctor --fix --only config                # repair only the config files
```

`--only NAMES` takes a comma-separated list of the check names below. An
unknown name stops the command with exit code 2. `--fix --only <names>`
without `config` does not repair the config files.

`fw-context doctor` runs these checks, in this order:

- `pysqlite3` — the `pysqlite3` package is installed, and the `sqlite3`
  redirect of fw-context is active.
- `sqlite-ext` — SQLite can load extensions (`enable_load_extension()`).
- `sqlite-vec` — the `sqlite-vec` extension loads into SQLite.
- `libclang-python` — the `libclang-ng` package is installed, in the
  version that fw-context pins, and the old `libclang` package is not
  installed next to it (the two install the same `clang` package).
- `libclang-so` — fw-context finds the native libclang shared library of
  the `libclang-ng` package, and the library loads.
- `clang-resource` — the clang compiler headers of the libclang major
  version are there. Not critical: without them, some GCC headers do not
  parse, and the index holds the errors.
- `clang` — the clang program runs (`clang --version`). fw-context finds
  it in `PATH`, and on Windows also in `C:\Program Files\LLVM\bin`. Not
  critical: without it, each macro row of the index says `no_answer`, and
  fw-context reads no assembly unit.
- `watchfiles` — the `watchfiles` package is installed. The background
  file watcher needs it.
- `tomli-w` — the `tomli-w` package is installed. `fw-context init` needs
  it to write the config files.
- `config` — the config files load (see below).
- `ai-tools` — the AI tools of the machine are selected, and the project
  holds the current instruction file of each selected tool (see
  [`fw-context ai-tools`](#fw-context-ai-tools)). Not critical, and without
  a fix: the message names the command of each finding. The MCP tool
  `get_project_status` gives the same findings in
  [`setup_issues`](#setup_issues).
- `llm-models` — the list of the models of Ollama in the global config is
  the list of this release (see
  [`[llm.models]`](configuration.md#llmmodels-and-llmembed_models--the-list-of-the-models-of-ollama)).
  Not critical. `--fix` adds, updates and removes the entries of
  fw-context, and keeps each entry that you changed or added.
- `llm-profile` — the project uses the Ollama profile of this machine and
  the global embedding model (see
  [One Ollama profile for each machine](configuration.md#one-ollama-profile-for-each-machine)).
  Not critical. `--fix` makes `.fw-context/local.toml` select the Ollama
  profile of this machine; the other findings are only reported.
- `gpu-tools` — on Linux, `nvidia-smi` gives the GPU memory on a machine
  with an NVIDIA GPU. Without it, the recommendation of a model counts no
  GPU. `degraded` with the package to install when `nvidia-smi` is not
  installed (`nvidia-utils` on Arch and Manjaro, `nvidia-smi` on Debian),
  or with its error and the usual causes when it fails (a driver update
  without a restart, the kernel driver nouveau). No fix, because the
  install needs root. `skipped` without an NVIDIA GPU, when no model of
  the config runs on the Ollama of this machine, and on Windows and macOS.
- `ollama` — the Ollama server answers. `skipped` when the LLM is off.
  `degraded` when the server is older than the version of one of its uses:
  0.40.15 when it runs the embeddings (an older server can stop its runner
  on a long embedding input), 0.30.1 when it runs the chat model (an older
  server can cut a long prompt without an error, or give a wrong token
  count). `fw-context index` then does not do that use with the server.
  `error` when `chat_api_format` is not valid: the chat use of the server
  is then not known, and the version check did not run.
- `chat-model` — the chat model is installed on the Ollama server of the
  chat calls. When that server is not the server of the check `ollama`,
  the check is `degraded` for a version older than 0.30.1. For an API
  profile and the ChatGPT plan: the model list of
  the provider holds the model, and the context of the model is known
  (see [The context of an API model](configuration.md#the-context-of-an-api-model)).
  `error` when not, with `fw-context llm setup`; `degraded` when the key
  `context` of the profile differs from the list.
- `embed-model` — the embedding model is installed on the Ollama server.
  `skipped` for an API profile of the embeddings: that API runs the
  model, and the check sends no request to it.
- `llm-recommend` — no local model of the list is better than the chat
  model and the embedding model of the config (see
  [The recommendation of a model](configuration.md#the-recommendation-of-a-model)).
  `fw-context doctor` measures each installed model without a stored
  speed on the Ollama of this machine; `check_dependencies` only reads the
  stored speeds. Not critical, no fix: select the model with
  `fw-context llm setup`. For each role that runs on Ollama, the message
  also names the best cloud model of the list, with its price and the host
  that gets the code.
- `db-integrity` — `PRAGMA quick_check` of the index database. When it
  finds damage, the check runs `PRAGMA integrity_check`.
- `obsolete-files` — the files, directories and config keys of an older
  fw-context. `--fix` removes them.
- `disk-space` — the free space on the disk of the index. Less than
  512 MB makes the check `degraded`, less than 128 MB makes it an error.

The check `config` names a config file that cannot be read, or that is
not UTF-8 or not valid TOML. It also lists each value that fw-context
cannot use: a value of the wrong type, a section that is not a table, a
variant without a name, a URL that is not valid, a problem of an LLM
profile. See
[A config file that fw-context cannot use](configuration.md#a-config-file-that-fw-context-cannot-use).
`--fix` removes each such value. Then the value of a lower file, or the
default, applies. `--fix` converts the old `[llm]` backend keys to LLM
profiles, and does not remove them (see
[The old `[llm]` backend keys](configuration.md#the-old-llm-backend-keys)). Use `--fix --only config` to do only this fix: a full
`--fix` can also pull a missing model. The checks that read the config
(Ollama, the models, the database and the disk) are `skipped` while the
config does not load. After `--fix` repairs the config, they run. A value
that fw-context did not use, because a lower file or the default applies
(a timeout or a switch, for example), makes the check `degraded` and not
critical: the other checks run. When `--only` names one of these checks
and the config does not load, the command also gives the check `config`.

When you run this command with `--fix`, it attempts to repair fixable
issues automatically. The command reports issues that it cannot fix, and
tells you how to fix them manually.

`--fix` pulls a missing model onto the Ollama server that the check
asks, also when that server is on a different machine:

- The embedding model: the Ollama server of the embeddings. This is the
  `url` of the profile that `[llm] embed_profile` names, else of the
  selected profile when it is an Ollama profile, else
  `http://localhost:11434`.
- The chat model: the `url` of the selected profile, when it is an Ollama
  profile. When the selected profile is an API profile, that API runs the
  chat model, and the check `chat-model` checks the model list of the API
  instead.

The manual command sets `OLLAMA_HOST`, because the `ollama` CLI reads the
server from it. It sets it also for the default server, because the
`OLLAMA_HOST` of your shell can name a different server. For example:
`OLLAMA_HOST=http://gpu-box:11434 ollama pull qwen2.5-coder:14b`. On
Windows, the command has the syntax of PowerShell. In `cmd.exe`, first
run `set OLLAMA_HOST=<url>`, and then `ollama pull <model>`.

### `fw-context cleanup`

Remove the files, directories and config keys that an older fw-context
wrote and that no release reads now. The list is in
[Obsolete keys and files](configuration.md#obsolete-keys-and-files).
`fw-context index` and `fw-context doctor --fix` do the same cleanup, thus
you need this command only to see the list, or to clean now.

```bash
fw-context cleanup --dry-run         # show the list, change nothing
fw-context cleanup                   # remove the items in the list
fw-context cleanup --project /path   # clean a specific project
```

The command gives one line for each item. Exit code 1 means that a path
could not be read or changed.

The files of the project are in the build directory that an index run
builds in, thus the command removes them under the index lock of the
project, as `fw-context index` holds it, when it has a file to remove. It
then stops a background index run. While a manual run holds the index,
the files stay, and the command names the run as a path that it could
not clean.

`fw-context db cleanup` is a different command: it removes the per-build
files of the index that no build uses.

### `fw-context watch`

Manage the background watcher daemon that auto-reindexes changed source files.

```bash
fw-context watch status              # show daemon status
fw-context watch restart             # restart the daemon
fw-context watch restart --project /path  # specific project
```

#### `fw-context watch status`

Show the watcher daemon status for the current project: whether the daemon
is running, its PID and uptime, the modified file count of each build, and
the state of the index. The PID comes from the answer of the daemon to a
ping, as for `watch restart`. The uptime comes from the PID file, and the
command shows it only when the file gives the same PID.

The `Index:` line gives the state of the index:

- `Index:      running`: an index run holds the index, or a `reindex_file`
  or a `reset_index` writes to it.
- `Index:      scheduled`: the daemon has work that it did not complete.
  The work waits for the debounce, for a manual operation, or for the
  start of the run.
- `Index:      idle`: no run is active, and the daemon has no work.

```bash
$ fw-context watch status
Project:    my-zephyr-app
Path:       /home/user/zephyr-app
DB dir:     /home/user/.fw-context/index/a1b2c3d4
Daemon:     running (pid 12345, uptime 3600s)
Port file:  /home/user/.fw-context/index/a1b2c3d4/daemon.port (port 50731) (active)
Modified:   3 file(s) in build nrf52840-dev/app
Modified:   0 file(s) in build nrf52840-dev/mcuboot
Index:      idle
Last index: 09:35:18 INFO [45/45] main.cpp: unchanged
```

`Last index:` shows the newest line of `reindex.log` that begins a
fw-context record: a log record, a `fw-context: error:` line, or the
`Project:` header. The output of the build tools in the same file is
skipped. After a failed build, the line is thus the `fw-context: error:`
line, not the quoted tool output below it.

#### `fw-context watch restart`

Stop the current watcher daemon, and start a new one. The command uses
the lock of the daemon (`watcher.lock`) to find out if a daemon runs, and
the answer of the daemon to a ping to get its PID. It does not use the PID
in the PID file alone: a PID file that a stopped daemon left can name
another process now.

1. When another process holds the lock, the command sends a ping to the
   daemon. The daemon answers with its PID and a proof that it knows the
   token of the port file (`daemon.port`): an HMAC of a new random value
   of the ping. The answer does not hold the token itself. A daemon that
   starts holds the lock before it opens its port, thus the command waits
   up to 15 seconds for the answer.
2. The command asks that PID to stop: `SIGTERM` on Linux and macOS, the
   stop event on Windows.
3. When the lock is not free after 15 seconds, the command stops the
   daemon with `SIGKILL` (on Windows `TerminateProcess`), and waits 5
   seconds more for the lock. The daemon itself gives its index run 10
   seconds to stop, and then removes the markers of the run.
4. The command starts a new daemon. After 0.5 seconds it sends one ping.
   When the daemon does not answer yet, the command tells you to run
   `fw-context watch status` a moment later. The command removes no file
   of the old daemon: an MCP server can start a new daemon at the same
   time, and the new daemon writes the PID file and the port file again.

When a process holds the lock and no daemon answers in 15 seconds, the
command stops nothing and exits with an error. The error gives the PID in
the PID file. That PID can be the daemon, if the daemon hangs, or a
different process. Make sure that the PID is the daemon (its command line
holds `fw_context_mcp.mcp.daemon`), stop it, and run the command again.

A daemon of fw-context 0.36.0 or earlier answers no ping: it listens on
`daemon.sock`. On Linux and macOS the command gets the PID and the user of
that daemon from the system (the process that listens on the socket), and
stops it when it runs as your user. A process of a different user on
`daemon.sock` gets no stop: the error names its PID and its user. The LLM
client of that version can start the old daemon again, thus after an
upgrade:

1. Restart the LLM client.
2. Run `fw-context watch restart`.

Only your user must be able to read `daemon.port`: a different user who
reads the token can answer a ping after the daemon ended, and give a PID
of their choice. On Linux and macOS the file has mode 0600. On Windows a
mode does not limit the readers: the access control list of the directory
does. The default index directory (`%USERPROFILE%\.fw-context\index`) is
in your profile, which other users cannot read (administrators can). When
you set `db_dir` to a directory outside of your profile, make sure that
other users cannot read it.

```bash
$ fw-context watch restart
Stopping daemon (pid 12345)...
Old daemon stopped.
Starting new daemon...
Daemon restarted successfully.
```

### `fw-context llm setup`, `list`, `test`, `default`, `remove`, `recommend`

Set up and manage the LLM profiles. The profiles are in the global
config; a project selects one. See
[configuration.md](configuration.md#how-config-works) for the setup.

```bash
fw-context llm setup                     # the setup of the LLM services
fw-context llm list                      # each profile, its host, what it needs
fw-context llm test <profile>            # the model and its context, then a request without code
fw-context llm default <profile>         # the profile of this project (local.toml)
fw-context llm default <profile> --global  # the profile of each project that selects none
fw-context llm default <profile> --ollama  # the Ollama profile of this machine
fw-context llm remove <profile>          # the profile, its own key, its ChatGPT sign-in
fw-context llm recommend [--again]       # measure the local models, recommend a chat and an embedding model
```

- `setup` asks questions, thus it needs a terminal. It has the two steps
  of the LLM step of `fw-context init` (without a project, each choice is
  the global default), then a step 3 that removes the profiles that you
  do not use. It does not remove a profile in use, with the rules of
  `remove`.
- `list` marks the global default and the profile of the project, shows
  `⚠ <host>` for a profile that sends the source code to another host
  (also a cloud model of Ollama), and names the command for a profile
  without a key or a sign-in.
- `test` checks that the model list of the API holds the model of an API
  or ChatGPT profile and gives its context (or that the profile sets
  `context`), then sends a request without code. See
  [The context of an API model](configuration.md#the-context-of-an-api-model).
- `default` without `--global` writes `[llm] profile` to
  `.fw-context/local.toml` and sends a test request; a failed test puts
  the old file back. It refuses an Ollama profile that is not the Ollama
  profile of this machine (use `--llm` for one run). `--global` with an
  Ollama profile also makes it the Ollama profile of this machine;
  `--ollama` does only that.
- `recommend` prints a table of the chat models and of the embedding
  models of the list: the quality, the measured speed or the estimate,
  and the recommended model (see
  [The recommendation of a model](configuration.md#the-recommendation-of-a-model)).
  `--again` measures each installed model again.
- `remove` refuses a profile that `[llm] profile` or `[llm] embed_profile`
  of the global config selects. It also refuses the local Ollama profile
  of this machine while the local Ollama answers: select another one with
  `default <profile> --ollama` first. While another Ollama on this
  machine gives no model list, it refuses each profile of a local Ollama
  that answers: fw-context then cannot tell the Ollama profile of this
  machine. The profile of an Ollama on another computer can always go.
  When `[llm] ollama_profile` names the profile, the removal removes that
  key too. When the removal changes the Ollama profile of this machine, a
  note tells what it is then. The key of a provider (`provider:<name>`)
  stays, because the other profiles of that provider use it.

Exit codes: 0 when the command did its work; 1 for a profile that does
not exist, is in use (`remove`) or does not answer (`test`), no terminal
for `setup`, or a config file that cannot be used.

### `fw-context llm key`

Store, remove and show the API key of an LLM profile. A config file never
holds a key. The order of the places that fw-context reads is in
[configuration.md](configuration.md#api-keys).

```bash
fw-context llm key set <profile>       # store the key
fw-context llm key set provider:openrouter  # the key of each profile of a provider
fw-context llm key status [<profile>]  # show the place of the key
fw-context llm key delete <profile>    # remove the stored key
```

- `set` reads the key without an echo on a terminal, else one line of
  stdin. Do not give the key as an argument: the process list and the
  shell history show an argument. The key goes to the keyring of the
  system. When no keyring can be used, it goes to `secrets.toml` in the
  global directory (`$FW_CONTEXT_HOME`, else `~/.fw-context`) with mode
  0600. A profile that the global config does not have yet gives a note,
  not an error. A key with a space, a control character or a character
  that is not ASCII is refused.
- `status` names the place of the key of each profile that uses an API:
  the environment variable, the keyring, or `secrets.toml`. It never shows
  the key.
- `delete` removes the key from the keyring and from `secrets.toml`. An
  environment variable stays.

Exit codes: 0 when the command did its work; 1 for an empty key, a
profile name that is not valid, or a key that no place could store.

### `fw-context llm login`, `logout`, `models`

Sign a profile of provider `chatgpt` in with ChatGPT, sign it out, and list
the models of its plan. See
[configuration.md](configuration.md#chatgpt-plan).

```bash
fw-context llm login <profile>    # sign in in the browser
fw-context llm models <profile>   # the models of the plan
fw-context llm logout <profile>   # revoke the sign-in, remove the tokens
```

- `login` opens the browser and waits up to 10 minutes for the callback
  on `127.0.0.1` (port 1455, or a free port). When no browser opens, open
  the URL that the command shows. The command refuses a profile that the
  global config does not have, or that has another provider.
- `logout` revokes the refresh token at OpenAI and removes the tokens. The
  registration of the client stays for the next sign-in. When the
  revocation is not confirmed, disconnect fw-context in ChatGPT Settings.
- `fw-context llm key status` shows the account of each `chatgpt` profile,
  never a token.

Exit codes: 0 when the command did its work; 1 for a profile that is not a
`chatgpt` profile, a sign-in that failed, or a request that failed.

### `fw-context version`

Show version information.

```bash
$ fw-context version
fw-context-mcp <version>
```

When the MCP server found a newer release on PyPI, a second line names
it. The command reads the stored answer of the MCP server and sends no
request itself.

---

## MCP tools

Your AI assistant calls these tools over JSON-RPC. The MCP server keeps
one connection to each index database for the life of the process. A lock
lets one query at a time use that connection.

Each tool except `get_project_info` accepts an optional `project_root`
parameter, which defaults to a value that fw-context detects automatically
from the current working directory. Every input block below shows this
parameter, but you typically omit it, because the automatic detection
handles the common case. `get_project_info` takes only `project_id`.

**A question about a different project.** Every tool answers about one
project. To ask about a project that is not the project of the current
directory, give the `project` parameter — the `name` or the `project_id`
that `list_projects` shows. It is an alternative to `project_root`, which
takes the root path. Give one of the two, not both. The `project`
parameter must go on each call, `get_project_status` included, because
fw-context keeps no session state. The exception is `get_project_info`,
which takes no `project` and no `project_root`.

```
list_projects   →  {"name": "boot-loader", "project_id": "<32 hex chars>", "root_path": "/…/boot-loader"}
lookup_symbol   →  {"name": "main", "project": "boot-loader"}
```

A parameter name that no tool declares causes an error that names it.
Earlier releases dropped such an argument without a message, and the tool
then answered about the project of the current directory.

A project name that matches more than one project in the registry causes
an error. The error lists each candidate with its `project_id` and root
path. Repeat the call with the `project_id`.

**A project of several builds.** One query answers for one build. A
build is one `(variant, image)` pair: `variant` is the board (or the
PlatformIO environment), and `image` is the program, for example the
application or the bootloader. Every tool that answers about code accepts
the `variant` and `image` parameters, `smart_search` and `semantic_search`
included. The caller selects the build, and fw-context selects none:

- A project of one build needs no selector. A selector that does not
  name that build causes an error.
- On a project of more than one build, give the arguments of one build
  exactly as the error lists them: `variant`, `image`, or the two.
  fw-context uses no default and does not complete a part of a pair. It
  does not select the application that the build system names, and it
  does not select the only image of a variant.
- To select a build without an image name, give only `variant`.
- To select a build without a variant name, give only `image`. A project
  without `[[build.variants]]` has such builds, for example an ESP-IDF
  project or a Zephyr sysbuild.
- `variant="*"` is refused. To learn whether a symbol is in two builds, ask
  once for each build.

A call that names no build, or a part of one, gets an `error`. The error
lists each build as the arguments to repeat the call with:

```
This project holds 3 builds, and a query about code answers for one build. This call names no build. Repeat the call with the arguments of one build:
  variant="nrf52840-dev", image="app"
  variant="nrf52840-dev", image="mcuboot"
  variant="nrf54l15-dev", image="app"
Select the build from the task. If the task does not identify one build, ask the user. Do not select a build from its position in this list. To see the state of each build, call get_project_status().
```

The tool gives this text in the `error` field of its answer.

The agent selects the build from the task. When the task does not
identify one build, the agent asks the user. Two more cases give an error
with a command:

- A variant that `[[build.variants]]` declares and the index does not
  hold. The error names `fw-context index --build --variant <name>`.
- A call that names a build while the index holds no completed build,
  for example during the first index run. An empty answer then reads as
  "no such code", thus the tool refuses the call.

A build without a variant name and without an image name can come from
an older index run. On a project of several builds, no call can select
it, and the list in the error says so. The next `fw-context index` over
all builds (without `--variant` and without `--image`) removes it.

Call `get_project_status` to see the builds that fw-context has indexed.
Call `get_build_info` for the detail of one build.

**Paging.** Each tool that can give a long list gives it in pages, and
says how much there is. The answer has one of these forms:

- A list answer starts with a page notice, and the tool takes an
  `offset`. These tools give a list answer: `lookup_symbol`,
  `search_code`, `search_bodies`, `search_content`, `smart_search`,
  `semantic_search`, `find_callers`, `find_references`,
  `find_all_callers_recursive`, `find_callees_recursive`,
  `find_indirect_call_sites`, `find_indirect_targets`, `find_variables`,
  `find_dead_code`, `find_hotspots`, `find_wrapper_callers`,
  `trace_data_flow`, `get_template_instances`, and `get_vector_table`.
- A dict answer holds the page notice under the key `page`. These tools
  give a dict answer: `get_class_members`, `get_file_map` with `kind`, and
  `read_file`. `read_file` pages lines, and names the next page with
  `start_line`, not with `offset`.
- `get_inheritance_chain` with `transitive: true` holds two page notices:
  `all_bases_page` and `all_derived_page`.
- `get_symbol_context` and `get_source` cut each list at a maximum.
  `<list>_total` counts the whole list, and `<list>_hint` names the tool
  that pages a cut list.
- `find_call_path` has no pages, because fw-context cannot count the
  paths. A trailing `info` row says when the answer can leave out paths.

When the answer holds a row, the page notice is there, also when one
page holds the whole answer:

```
{"total": 137, "offset": 0, "shown": 20, "more": true, "hint": "…pass offset=20…"}
```

- `total` counts every row that the query matches, not only the page.
- Find the notice by its keys, not by its position. A stale-index
  `warning` row, or the row that reports a query FTS5 cannot parse, can
  come first.
- When `more` is true, call again with `offset` = `offset` + `shown`. The
  `hint` names that call. It is absent on the last page.
- The `hint` repeats each argument that changes the answer and that is
  not at its default: a filter such as `kind`, `project_only` or `exact`,
  and the selection of the project and the build (`project`, `variant`,
  `image`). A call with `project_root` gets `project=` with the same
  value, because `project` takes a path, a name or a `project_id`.
  Without them, the next page came from the project of the current
  directory.
- The order of each tool is stable, thus two pages never overlap and never
  skip a row.
- An `info` row that names an offset means that the offset is past the
  end. The row also gives the total.
- `smart_search`: an `offset` of 0, or no `offset`, starts a new search.
  A larger `offset` gives a page of the stored answer of the last search
  of the same query.
- `semantic_search`: `total_capped: true` in the notice means that
  `total` is a lower bound. One search reaches 4096 vector rows at most.

**Parameter validation.** The schema refuses a bad value before the tool
runs, with an error that names the parameter:

| Parameter | Valid values |
|---|---|
| `limit`, `max_depth`, `timeout_ms` | 1 or more |
| `offset`, `context_lines`, `max_per_kind`, `start_line`, `end_line` | 0 or more |
| `threshold` | 0.0 to 1.0 |
| A required string (for example `name`, `query`) | not empty |
| `max_depth` of `get_inheritance_chain` | 1 to 50 |

Only a value that is too large is clamped to the maximum of the tool. The
exception is `max_depth` of `get_inheritance_chain`: the schema refuses a
value larger than 50.

### Search & lookup

#### `search_code`

Full-text search with FTS5 syntax.

```
Input:  {"query": "uart init", "project_root?": "/path/to/project", "kind?": "function", "limit?": 20, "offset?": 0, "project_only?": false}
Output: [{"total": 3, "offset": 0, "shown": 3, "more": false},
         {"name": "uart_init", "qualified_name": "drv::uart_init", "kind": "function",
          "file": "/path/src/uart.c", "line": 42, "is_definition": true,
          "signature": "void uart_init(int baudrate)", "docstring": "Initialize UART",
          "is_template": false, "is_virtual": false, "is_pure_virtual": false,
          "llm_analysis": {"summary": "Initialize the UART peripheral…",
                           "inputs": "baudrate…", "outputs": "…"},
          "enum_value": null}, …]
```

Enum constants include `enum_value` (the integer value) when non-None.
Results include `is_template`, `is_virtual`, `is_pure_virtual` flags
(boolean, always present). When the symbol is a template instantiation,
`template_usr` references the template definition. When the symbol is
a member (method/field/nested type), `parent_usr` references the parent class.
Set `project_only=True` to filter to application code only. The default
is `false`, which includes the vendor SDK code.
When fw-context generates LLM analysis (with `fw-context index --analyze`),
a result carries `llm_analysis` — `{summary, inputs, outputs}`, with
plain-English descriptions.

A model wrote that text, and the code did not. It is nested for that
reason: a flat key would sit beside `signature` and `docstring`, which
come from the source, with nothing to separate a description from a
guess. Use `llm_analysis` to find a symbol. Quote `signature`,
`docstring`, or the `source` of `get_source`.
`get_build_info().analysis.model` names the model — one for each build.

**Local variables are out:** FTS5 indexes the qualified name, thus a local
variable matches through the name of its parent. A query for `sensor`
would also return `V`, `ret`, and `tmp_value` from inside
`read_sensor_value`. Thus `search_code` leaves out the `varlocal` kind and
the legacy `variable` kind, in every relaxation step. `varglobal` stays.
To find a local variable, pass `kind="varlocal"`, or use `find_variables`.

**Progressive relaxation:** when the initial FTS5 search returns nothing, the
tool automatically broadens the search in up to six steps:

1. *FTS5 with kind filter* — the original query with the user-provided `kind`
   constraint.
2. *FTS5 without kind filter* — drops the `kind` constraint (users often guess
   the wrong kind for a symbol).
3. *`name_tokens` substring match* — searches the pre-computed CamelCase/
   snake_case token column (for example, fw-context indexes `BuildType` as
   `"build type"`). Requires at least N-1 of N query terms to match.
4. *Single-term docstring LIKE* — when you give only one query term, and the
   token-based steps find nothing, does a raw LIKE search over the
   docstring column, to catch terms that the FTS5 tokenizer did not match.
5. *Individual term FTS5* — searches each query word separately and merges
   the results.
6. *Macro FTS5 fallback* — searches the `macros_fts` table for matching
   `#define` names, parameter lists and values (`kind="macro"`,
   `_fallback="macros_fts"`). A macro result also holds `_macro_value`, and
   `_macro_expanded_value` or `_macro_expanded_values` (see `lookup_symbol`)
   when the index has them.

Steps 3 to 6 ignore `kind`.

Results from fallback steps carry `_fallback` indicating which method
succeeded: `"fts5"` (step 2, the retry without `kind`),
`"name_tokens_like"`, `"docstring_like"`, `"individual_terms"`, or
`"macros_fts"`. Results from the primary FTS5 path (step 1) have no
`_fallback` field. One step owns the whole answer, thus all pages of one
query come from the same step. Steps 3, 4, and 5 read at most 32 terms of
the query.

When FTS5 cannot parse the query and no step finds a row, the result is
one row with `warning` and `hint`. The hint names the repair: an unbalanced
double quote, or a bare operator (`AND`, `OR`, `NOT`, `NEAR`). Search one
word, or write an explicit phrase.

**FTS5 syntax:**
- `uart*` — prefix wildcard
- `"spi transfer"` — exact phrase match
- fw-context treats an underscore as a word separator, so `modem_init`
  asks for the two tokens next to each other and misses
  `modem_parser_oob_init`
- **`search_code` and `search_content`** give every bare term a trailing
  `*` and OR-join them: `modem init` becomes `modem* OR init*`. Prefer
  single-word queries
- **`search_bodies`** sends the query as written: a space is an AND of two
  exact tokens, and no wildcard is added
- Punctuation is not searchable in any of them. FTS5 cannot parse
  `.attach(` as a term, so the query is repaired into the phrase
  `".attach("` — and the tokenizer drops punctuation inside a phrase too,
  so what runs is the word `attach`. In `search_bodies` such a result
  carries `_fallback: "sanitized"` and `_query_used`; a query FTS5 accepts
  (`NEAR(a b)`, `^term`, a column filter) always runs untouched

**Kind filter:** `function`, `method`, `constructor`, `destructor`, `class`, `struct`, `union`, `enum`, `enum_constant`, `typedef`, `varglobal`, `varlocal`, `variable`, `field`, `namespace`, `label` (a local label of assembly, inside the code of a function: its `parent_usr` names the function, or is empty when no single function holds the label), `lambda` (a C++ lambda: code of its own, named `<lambda>` after the code that holds it, which its `parent_usr` names; the calls in its body are its calls)

#### `search_bodies`

Find patterns in the **text of a definition** — the code inside its extent.

Searches the stored text of every definition, and a definition is not only
a callable. Measured on one project of 60,877 symbols, the text covers:

- Callables — `function`, `method`, `constructor`, `destructor`,
  `lambda`.
- Types — `class`, `struct`, `union`, `enum`, `namespace`. An enum
  constant, a bit field, and a member declaration such as
  `InterruptIn _pin;` are inside the body of the type that holds them.
- Definitions of data — `varglobal`, `varlocal`, `typedef`. A table with
  a multi-line initializer is found by its content.

A match on a type reports the type as the result. A query for one enum
constant thus answers with the enum, and `match_lines` gives the line of
the constant itself.

**Only the text matches.** The query is bound to the stored body: a hit
in the name, the signature, the docstring or the `llm_analysis` of a
symbol is not a hit here. Measured on one project, `sensor` used to give
36 results of which 22 matched only through a summary that a model wrote
— untrusted text that cannot be cited, and a `_match_snippet` with no
match in it. Use `search_code` to reach a name or a concept. A column
filter you write yourself (`summary : sensor`) overrides the binding.

Text that belongs to **no** definition is out of reach: `#define`,
`#include`, `#ifdef`, `extern "C"`, and a comment or declaration at file
scope. Use `search_content` for those.

**The stored text is ifdef-filtered.** A line of an inactive `#if` branch
is blank in the stored body, and line numbers do not move. An empty
result can thus mean that the pattern is only in a dead branch: the build
of the query does not compile it.

```
Input:  {"query": "attach", "project_root?": "/path/to/project", "kind?": "function", "limit?": 20, "offset?": 0, "project_only?": true}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"name": "setup", "qualified_name": "setup", "kind": "function",
          "file": "/path/src/main.cpp", "line": 55, "is_definition": true,
          "signature": "void setup()",
          "_match_snippet": "…_timeout.<b>attach</b>(callback(&led_blink, 1000))…",
          "match_lines": [58],
          "source": "… (the text of the definition)",
          "_source_truncated": true}]
```

`line` is the first line of the definition, which in a long function is
far from the match. Cite from `match_lines`, never from `line`. The name
carries no leading underscore for a reason: a field the caller must cite
is an answer, while an `_`-prefixed field (`_match_snippet`, `_fallback`,
`_source_truncated`) says where the answer came from.

`_source_truncated` says that `source` is cut. A callable keeps 2000
characters, any other kind 500 — the body of a type is mostly members
that the match has nothing to do with, and `_match_snippet` already
carries the match in context. `get_source` gives the whole text.

- **When to use `search_bodies` vs. `search_code` vs. `search_content`:**
  - `search_bodies` — which **definition** holds the pattern (what the
    code does or declares): `attach`, `SELF_TEST`, `InterruptIn`
  - `search_content` — which **files** a topic touches, and the
    preprocessor and file scope: `extern "C"`, `#define`, `#include`
  - `search_code` — find symbols by **name**:
    `modem init`, `interrupt handler`

  `search_content` is the complement of `search_bodies`, not its
  fallback: it covers the same definitions plus the text between them,
  and it widens the query. Measured on one project, `SELF_TEST` gave 6
  files there and 5 definitions here — the extra file held the comment
  `Self tester`, which the literal query cannot reach. For the footprint
  of one feature, run both.

**FTS5 query tips for `search_bodies`:** the query goes to FTS5 as
written. A space is an AND of two exact tokens and no wildcard is added,
so `SELF_TEST` misses `Self tester` while `SELF_TEST*` finds it. A single
word is the broadest form: `"attach"` reaches every `.attach(...)`
pattern in the codebase.

A query the engine refuses is repaired and re-run once, and the results
then carry `_fallback: "sanitized"` with `_query_used`. Only what FTS5
rejects is touched, so `NEAR(a b)`, `^term` and a column filter keep
their exact meaning. When the repair cannot help either — an unbalanced
quote, a bare operator — the answer is a `warning` with a `hint`, never
an empty list.

Results include `_match_snippet` — a highlighted excerpt showing each
match in context with `<b>…</b>` tags. Project code sorts before vendor
code. Set `project_only=True` to filter to application code only.

#### `search_content`

Find patterns in **full file content** — the whole file, and not only the
text that belongs to a definition.

Searches **ifdef-filtered** file text: only the code that actually
compiles for the build of the query. fw-context replaces an
inactive `#ifdef` branch with blank lines, and keeps the original line
numbers. Comments and preprocessor directives stay: an include guard, a
`#define`, and a block comment with its closing marker. A blank line is
thus an inactive line, or a line that is blank on disk.

```
Input:  {"query": "InterruptIn", "project_root?": "/path/to/project", "limit?": 20, "offset?": 0, "project_only?": false}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"file": "/path/src/main.cpp", "language": "cpp",
          "mtime": "2026-06-05T09:35:18", "_match_snippet": "…InterruptIn…",
          "match_lines": [29, 105]}]
```

Covers the text that belongs to no definition, which is what
`search_bodies` cannot see: `#define`, `#include`, `#ifdef`, `extern "C"`,
and a comment at file scope. Results are file-level, with one entry for
each matching file. Use `search_bodies` when you want the symbol that
holds the match.

`match_lines` gives the lines of the file that hold a query term, up to
20 of them — the line numbers of the file itself, because an inactive
`#ifdef` branch is a blank line and the count never shifts. The field is
absent when FTS5 matched a variant of the token that the term is not a
substring of: `SELF_TEST` matches a file that writes `Self tester`, and
no line there holds `self_test`. Read `_match_snippet` in that case.

When `files_fts` is missing, in a legacy index, this tool falls back to a
LIKE search on `files.content`. The results include `_fallback: "like"`,
and no snippet highlighting. Run `fw-context index` to upgrade. The LIKE
search splits the query on spaces and underscores, and a file must hold
EVERY word as a substring (AND, not the OR of the FTS5 search). A query
that FTS5 refuses to parse takes the same path and adds a `warning` with
a `hint` at the head of the list.

**FTS5 query tips for `search_content`:** fw-context gives every bare
term a trailing `*` and OR-joins them. Prefer single-word queries.

#### `lookup_symbol`

Find a symbol by name (exact or prefix match). Searches functions, methods,
classes, enums, typedefs, variables, fields, and **macros**.

`name` matches the name or the qualified name. When a name with `::`
matches nothing, the tool tries its last part one more time. It keeps only
the symbols whose qualified name ends with `name`: `Foo::bar` finds
`ns::Foo::bar`. The tool searches the macros only when no symbol matches.

```
Input:  {"name": "uart_init", "project_root?": "/path/to/project", "exact?": true, "limit?": 50, "offset?": 0}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"name": "uart_init", "qualified_name": "drv::uart_init", "kind": "function",
          "file": "/path/src/uart.c", "line": 42, "is_definition": true,
          "signature": "void uart_init(int baudrate)", "docstring": "Initialize UART"}]
```

A member carries `class`: the class, struct, or union that declares it.
A free function has no `class`. This field tells two same-name methods
apart.

When no symbol matches, a trailing dict can hold `_did_you_mean` with
suggested names. The symbols of the first suggestion that matches exactly
then come back, each with `_fallback: true`. Their name is NOT the name
that you asked for. With no match and no suggestion, the list is empty and
has no page notice.

Macro example:
```
Input:  {"name": "CONFIG_UART_BAUDRATE", "project_root?": "/path/to/project", "exact?": true}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"name": "CONFIG_UART_BAUDRATE", "qualified_name": "CONFIG_UART_BAUDRATE",
          "kind": "macro", "file": "/path/include/config.h", "line": 15,
          "signature": "#define CONFIG_UART_BAUDRATE",
          "is_function_like": false,
          "value": "115200", "expanded_value": "115200"}]
```

A macro result has the page notice of a symbol result, and its
`qualified_name` is the name of the macro. The value of the macro comes
from `clang -dM -E` of each C or C++ unit of the build that reads the
file of the `#define`: the definition of the name at the end of the unit
(after `#undef` and a new `#define`, and with the `-D` macros of the
unit). An assembly unit (`.S`) that reads the file gives no value. The
preprocessor does not expand the macros in it: `#define A B` gives `B`.

- `expanded_value`: each of those units has the same definition, with the
  parameters of the `#define`.
- `expanded_values`: the units do not agree. Each item is one state with
  its count of units: `{"state": "defined", "value", "params",
  "is_function_like", "units"}`, `{"state": "undefined", "units"}` (an
  `#undef` at the end of the unit), or `{"state": "no_answer", "units"}`
  (the preprocessor failed for the unit, or the index run does not know
  which files the unit reads; the state of the index and
  `get_project_status` name the unit and the error).
- Neither field: the index has no value for the `#define`. No unit reads
  its file, or `reindex_file` stored the file after the last index run.

The index run writes the values; `reindex_file` does not, because the
value needs each unit of the build.

A function-like macro shows its parameters in `signature`, and `value` holds
the replacement text alone:
```
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"name": "MIN", "qualified_name": "MIN", "kind": "macro", "signature": "#define MIN(a, b)",
          "is_function_like": true, "value": "((a) < (b) ? (a) : (b))", …}]
```

`signature` is `#define NAME` for an object-like macro, `#define NAME()` for
a function-like macro that takes no argument, and `#define NAME(a, b)`
otherwise. `is_function_like` is what separates the first two: both have an
empty parameter list. `get_source`, `explain_symbol` and the macro step of
`search_code` write the same spelling.

The order is stable: definitions before declarations, then by line, then
by file and USR. Thus two pages never overlap. Use `exact: true` for an
exact name match. The default is a prefix match: `uart` matches
`uart_init`, `uart_write`, and other names with that prefix.

fw-context extracts macros with `clang -dM -E`, using the compiler flags
from `compile_commands.json`. So a macro with an `#ifdef` condition
resolves correctly for the indexed build configuration. Enum constants
include `enum_value` when the value is not `None`.

#### `smart_search`

Natural language → FTS5 keywords through the chat model of the LLM
profile of the project (optional).

```
Input:  {"query": "how does the modem connect to the network?", "project_root?": "/path/to/project", "limit?": 20, "offset?": 0}
Output: [
  {"_generated_queries": ["network_reg*", "modem_attach*", "pdp_context*"]},
  {"_rough_queries": ["modem", "connect", "network"]},
  {"total": 64, "offset": 0, "shown": 20, "more": true, "hint": "…offset=20…"},
  …symbol results…
]
```

Multi-phase pipeline: translate → rough search → LLM query generation
→ FTS5 search → refine → vector re-rank → adaptive fusion → deduplicate
→ expand context → format.

Each symbol holds `name`, `qualified_name`, `kind`, `file`, `line`,
`is_definition`, `signature`, and `docstring`. A symbol also holds
`summary`, `inputs`, and `outputs` as flat keys when
`fw-context index --analyze` wrote them (model text, not a fact). There is
no `llm_analysis` dict here.

When no symbol matches, the result holds the metadata entries and a dict
with `info`. One dict with `error` means that the query failed.

The search answers for one build. On a project of several builds, give
the arguments of one build (`variant`, `image`, or the two), as for each
query tool (see [A project of several builds](#mcp-tools)).

**Pages.** `limit` is the size of one page, from 1 to 100. The search
ranks up to 100 symbols, and `total` counts them. An LLM writes the
queries of this tool, thus two runs of one question can find different
symbols. For this reason, all pages of one answer come from one run:

- An `offset` of 0, or no `offset`, starts a new search. Its answer
  replaces the stored answer.
- A larger `offset` gives a page of the stored answer, when that answer
  is of the same query on the same build.
- When the stored answer is of another query, another project or another
  build, or when the server holds no stored answer, the tool runs the
  search first. Then it stores the answer and gives the page.

The server stores one answer only. No other tool changes it, and it has
no time limit. An index run that keeps the build keeps the stored answer.
The metadata entries come with each page. A page after the last symbol
gives one `info` dict that names the total.

The whole pipeline has a time limit: the `timeout` of the LLM profile of
the project (default 600 s). When the pipeline passes it, a leading dict holds
`_partial: true`, a `warning` with the timeout, and a `hint`. The symbols
that follow are the ones that the steps before the timeout found, without
the later re-rank steps; there can be none. This answer has no page
notice, and the server does not store it. Thus a next page runs the
search again. A timeout at `offset` 0 also removes the older stored
answer.

When you disable the LLM (`[llm] enabled = false`), this tool falls back to
a word-split FTS5 search. Phase 0 auto-translates a non-English query.

#### `semantic_search`

Concept search using pre-computed symbol embeddings. Finds symbols that
are conceptually related to a natural-language query, even when the
query words do not appear literally in the code.

```
Input:  {"query": "motor overcurrent protection", "project_root?": "/path/to/project", "threshold?": 0.60, "limit?": 20, "offset?": 0}
Output: [{"total": 175, "offset": 0, "shown": 20, "more": true, "hint": "…offset=20…"},
         {"name": "check_current_limit", "qualified_name": "MotorDriver::check_current_limit",
          "kind": "method", "file": "/path/src/motor.cpp", "line": 118,
          "is_definition": true, "signature": "bool check_current_limit(int milliamps)",
          "docstring": "", "_method": "embedding", "_similarity": 0.8123}, …]
```

Uses cosine similarity over variable-dimension embeddings (generated during
`fw-context index --embeddings`). Models: mxbai-embed-large → 1024-dim,
qwen3-embedding:0.6b → 1024-dim, qwen3-embedding:4b → 2560-dim,
qwen3-embedding:8b → 4096-dim. **When to prefer over `search_code`:**
conceptual queries ("power consumption" → `get_load_power`) where keywords
do not match. **When to prefer `search_code`:** known keywords or symbol
names (`"fram_write"`, `"cbor encode"`).

Each symbol holds `name`, `qualified_name`, `kind`, `file`, `line`,
`is_definition`, `signature`, `docstring`, and `_method` (`"embedding"` or
`"search_code_fallback"`). An `"embedding"` result also holds
`_similarity`, the raw cosine similarity. A symbol also holds `summary`,
`inputs`, and `outputs` when `fw-context index --analyze` wrote them (model
text, not a fact), and `_rerank_score` when `llm.reranker_model` is set.
Source-aware ranking multiplies the similarity of project code by 1.2 and
of all other code by 0.85. The multiplied score sets the order, and
`_similarity` does not show it. `threshold` applies to the raw cosine
similarity.

**Pages.** The tool ranks every symbol above `threshold`, as far as one
KNN query reaches: 4096 vector rows. A symbol of several chunks uses
several rows. A page is a slice of that order: windows of 200 raw ranks,
and inside a window the multiplied score, then the symbol id. Thus the
multiplier moves a symbol only inside its window, and the first page is
the one that the tool gave before it paged. `total` counts the whole set.
When the KNN query stops at
4096 rows and its last row is still above `threshold`, the notice holds
`total_capped: true`, and `total` is a lower bound. `limit` is the size of
one page, from 1 to 100. The hint repeats a `threshold` that is not the
default. The reranker changes the order of the first symbols of a page
only, and it moves no symbol to another page. A page after the last
symbol gives one `info` dict that names the total.

**Relevance floor.** When the best raw cosine similarity of all matches is
below 0.68, the result is the page notice and one dict: a `warning` that
the matches are likely unrelated, `_fallback_suggestion: "search_code"`,
`_best_similarity`, and the matches of the page in `_results`.

When the embedding search finds no match above `threshold`, the tool runs
the lexical fallback below, with a `warning` that suggests a lower
threshold. When a phase of the search failed, that `warning` gives the
error of the phase. One dict with `error` means that the query failed.
When the index of the build is not current, a leading row holds a
`warning` and `index_state` (see
[The state of the index](#the-state-of-the-index)).

**Threshold guidance** (mxbai-embed-large):
- `0.50` — exploratory, more results
- `0.55` — balanced, ~1000 results
- `0.60` — high precision (default)
- `0.65` — strict, may miss relevant symbols

Requires `[llm] enabled = true`, embeddings in the index, and, for an
Ollama embedding model, a running Ollama server. A sentence-transformers or
`ft://` model embeds the query locally and needs no Ollama. With an API
profile of the embeddings (`openrouter` or `openai_compatible`), that API
embeds the query, and Ollama is not necessary. When one of
them is missing, when the embedding model fails, or when no match is above
`threshold`, this tool runs ONE plain FTS5 symbol search (the first step of
`search_code`, with no kind filter and no relaxation). The fallback gives
one page at `offset`, with the page notice of `semantic_search`. A
leading dict holds a `warning` with the reason, the page notice follows,
and each symbol holds `_method: "search_code_fallback"`. When the lexical
search also finds nothing, the result is one `warning`.

The search answers for one build. On a project of several builds, give
the arguments of one build (`variant`, `image`, or the two), as for each
query tool (see [A project of several builds](#mcp-tools)). The
embedding search and the lexical fallback answer for the same build.

#### `find_variables`

Find C/C++ variables by name or part of it, and trace who reads or writes them
through the call graph. Splits variables into global (`varglobal`: file,
namespace, or class scope) and local (`varlocal`: inside a function body).

```
Input:  {"name": "g_", "project_root?": "/path/to/project", "kind?": "varglobal", "limit?": 20, "offset?": 0}
Output: [{"total": 7, "offset": 0, "shown": 7, "more": false},
         {"name": "g_debug_level", "qualified_name": "g_debug_level",
          "kind": "varglobal", "file": "/path/src/logging.c", "line": 15,
          "signature": "int g_debug_level",
          "enclosing_function": "<file scope>", "enclosing_class": "",
          "references": [
            {"function": "log_init", "file": "/path/src/logging.c", "line": 42,
             "col": 5, "ref_kind": "ref", "origins": ["direct"]},
            {"function": "log_write", "file": "/path/src/logging.c", "line": 68,
             "col": 9, "ref_kind": "ref", "origins": ["direct"]}
          ],
          "references_total": 2}, …]
```

Each result includes a type signature, for example `"bool timeSet"` or
`"const IPAddress modbus_ip"`. Each result also includes the enclosing
function for a local variable (`"<file scope>"` for a global variable),
and the enclosing class for a static member. Each result includes a
`references` list, showing the functions that read or write the
variable. This list uses the same `ref_kind` values as `find_references`:
`"call"`, `"ref"`, `"member"`. The list is capped at 30 references per
variable, and holds only the references of the selected build (variant and
image). `references_total` counts every reference of the variable. When
the cap cuts the list, `references_hint` names the `find_references` call
that pages every reference.

`name` is a substring match on the name and on the qualified name: `g_`
finds `g_debug_level` and also `msg_count`. The result holds only
definitions, globals first, then by name. No match gives `[]`.

The page notice comes before the variables, and `total` counts every
variable that matches. `limit` (max 100) is the size of one page. The
hint repeats `kind`. A page after the last variable gives one `info` dict
that names the total.

Use `find_variables` when you need to:
- understand shared state
- find who modifies a global variable
- trace side effects
- distinguish important globals from loop counters

For a general symbol search, use `search_code` or `lookup_symbol`. For all
references to a specific variable, including reads in expressions, use
`find_references`.

The `kind` parameter accepts `"varglobal"`, `"varlocal"`, `"field"`, or
`None` for all of them. It also accepts the legacy `"variable"`, for an
index made before the split. Another value causes an error. Results
include legacy rows that still use `kind="variable"`. Reindex the project
to get the full benefit of the split.

### Understanding

#### `get_file_map`

Structural overview of a file: all symbols grouped by kind. This tool
works like a fast table of contents, before you read the whole file.

```
Input:  {"file_path": "src/net_msg.cpp", "project_root?": "/path/to/project", "signatures?": false, "max_per_kind?": 30, "kind?": null, "offset?": 0}
Output: {"file": "src/net_msg.cpp", "total_symbols": 426,
         "symbols": {
           "method": {"count": 45, "items": [
             {"name": "_is_socket_ok", "qualified_name": "Modem::_is_socket_ok",
              "line": 140, "end_line": 152}, …],
             "hint": "get_file_map('src/net_msg.cpp', kind='method', offset=30) reads the next page."},
           "varglobal": {"count": 3, "items": [
             {"name": "_buffer_msg", "qualified_name": "_buffer_msg", "line": 105}, …]},
           "constructor": {"count": 1, "items": [
             {"name": "Modem", "qualified_name": "Modem::Modem",
              "line": 130, "end_line": 138}]},
           "struct": {"count": 2, "items": [
             {"name": "buffer", "qualified_name": "buffer", "line": 3561, "end_line": 3570}, …]},
           "enum_constant": {
             "count": 8,
             "items": [],
             "subgroups": [
               {"name": "StatusCode", "count": 5,
                "constants": [
                  {"name": "OPERATION_SUCCESSFUL", "enum_value": 1, "line": 21},
                  {"name": "TOKEN_INVALID", "enum_value": -2, "line": 23}, …]},
               {"name": "State", "count": 3,
                "constants": [{"name": "Idle", "enum_value": 0, "line": 10}, …]}
             ]
           }
         }}
```

Each kind maps to `{count, items}`. `count` is the real total of that
kind. `items` holds the first `max_per_kind` symbols (`0` = no limit).
A group that `max_per_kind` cut also holds `hint`: the `get_file_map`
call with `kind` that pages the items of that kind. For `enum_constant`,
the hint starts at the first constant, because fw-context cuts each
subgroup separately.

**One kind.** With `kind`, the answer is one flat page of the items of
that kind, enum constants too:

```
Input:  {"file_path": "src/net_msg.cpp", "kind": "method", "max_per_kind": 30, "offset": 30}
Output: {"file": "src/net_msg.cpp", "kind": "method", "count": 45,
         "items": [{"name": "send", "qualified_name": "Modem::send",
                    "line": 410, "end_line": 432}, …],
         "page": {"total": 45, "offset": 30, "shown": 15, "more": false}}
```

`max_per_kind` is then the size of the page (`0` = every item from
`offset` on), and `offset` skips that many items. `page` holds the page
notice. The hint repeats `signatures: true`. A kind that the file does
not hold gives one `info` dict that names the kinds of the file. A page
after the last item gives one `info` dict that names the total.

fw-context groups enum constants into `subgroups`, by the parent enum.
For `enum_constant`, `items` is empty.
Each subgroup has a `name` (the parent enum), a `count` (the real total,
even when `max_per_kind` limits the `constants` list), and a `constants`
list with `name`, `qualified_name`, `line`, and `enum_value` (the integer
value, when available).

Each item holds `name`, `qualified_name`, and `line`. A definition also
holds `end_line`, thus `file:line-end_line` is the citation. A declaration
has no extent and gets no `end_line`. An item holds `signature` only when
you pass `signatures: true`.

Pass a relative path, such as `src/main.cpp`, or just the filename, such
as `main.cpp`. Use this tool instead of `Read` on large files. fw-context
organizes the symbols by kind, in a single response.

**Path matching.** fw-context tries the exact path first. Then it matches
the path as whole trailing path segments: `config.h` matches
`src/config.h`, but not `hw_config.h`. When more than one file matches,
a project file wins over a vendor file, and then the shorter path wins.
`read_file` uses the same rules.

**The index decides access.** Any file of the indexed build is readable,
also an SDK header outside the project tree. A path that the index does
not hold is refused with an `error`.

#### `get_source`

Read a symbol's definition body — no LLM, fast.

```
Input:  {"name": "adc_read", "project_root?": "/path/to/project"}
Output: {"name": "adc_read", "kind": "function", "file": "/path/src/adc.c",
         "line": 55, "signature": "uint16_t adc_read(uint8_t channel)",
         "source": "  55  uint16_t adc_read(uint8_t channel) {\n  …\n  70  }"}
```

Uses libclang's `end_line` for exact body boundaries. Falls back to
brace-matching for older indexes. The result also carries `end_line`, thus
`file:line-end_line` is the citation — no counting.

Every line of `source` starts with its line number in the file: four
columns, right-aligned, then two spaces. The `source` of `search_bodies`
is bare, and so is the `content` of `read_file` until you ask for
`line_numbers=True`.

The body is **ifdef-filtered**. A line of an inactive `#if` branch comes
back blank, and the line numbers do not move. `source_origin` says where
the text came from:

| `source_origin` | Meaning |
|-----------------|---------|
| `"index"` | The filtered copy that the index holds. |
| `"disk"` | The file on disk. It holds every `#if` branch. |

The body comes from the disk when the file changed after the last index
run and the symbol did not move. The result then also holds `stale: true`
and a `stale_warning`. Read both before you cite such a body. When the
symbol moved, the body comes from the index, with `stale: true` and a
`stale_warning`, and its line numbers can be out of date. A symbol that
the index holds no body for, such as a declaration, also reads from the
disk.

`_source_truncated: true` marks a body that a cap cut. `[index]
max_symbol_body_lines` limits the number of lines, and a second cap limits
the characters (8000). The character cut can stop in the middle of a line.
Read the rest with `read_file` and a line range.

When the name matches more than one symbol, the body belongs to one of
them, and the result adds:

- `ambiguous_warning` — one sentence that names the symbol this answer is
  about.
- `candidates` — up to 20 of the most referenced matches. Each row holds
  `qualified_name`, `class`, `kind`, `file`, `line`, `signature`, and
  `in_project_root`.
- `candidates_total` — how many symbols the name matches.

To get another symbol, ask again with a `qualified_name` from
`candidates`. For the full list, page through
`lookup_symbol(name, exact=True, offset=…)`.

The symbol comes from the index, thus a body in a file outside the project
root, such as an SDK header, is returned and not refused.
`in_project_root` on each candidate tells project code from vendor code.

For enum constants, the result includes `enum_value` (the integer value).
For enums, the result includes a `constants` array that lists the member
constants, with their names and values, in the order of the source:

```
Input:  {"name": "BleCmd::StatusCode", "project_root?": "/path/to/project"}
Output: {"name": "StatusCode", "kind": "enum", "file": "/path/src/radio_cmd.h",
         "line": 20, "signature": "",
         "constants": [
           {"name": "OPERATION_SUCCESSFUL", "enum_value": 1},
           {"name": "TOKEN_INVALID", "enum_value": -2}
         ],
         "constants_total": 2,
         "source": "  20  enum StatusCode {\n  …\n  24  }"}
```

`constants` holds at most 200 constants. `constants_total` counts all of
them. When the list is cut, `constants_hint` names the
`lookup_symbol('<enum>::')` call that pages every constant.

#### `explain_symbol`

Look up a symbol and get a plain-English explanation of its purpose, inputs,
outputs, and side effects. Falls back to a **macro explanation** when the
name matches a macro definition. In that case, this tool returns
`kind: "macro"`, with the value of the macro in the build
(`expanded_value` or `expanded_values`, see `lookup_symbol`).

```
Input:  {"name": "spi_transfer", "project_root?": "/path/to/project", "context_lines?": 40}
Output: {"name": "spi_transfer", "kind": "function", "file": "/path/src/spi.c",
         "line": 120, "signature": "int spi_transfer(const uint8_t* tx, uint8_t* rx, size_t n)",
         "explanation": "This function performs a full-duplex SPI transfer…\n\nInputs: …\nOutputs: …",
         "llm_analysis": {"summary": "…", "inputs": "…", "outputs": "…",
                          "model": "qwen2.5-coder:14b", "analyzed_at": "2026-06-21T17:51:14"}}
```

Macro fallback:
```
Input:  {"name": "CONFIG_UART_BAUDRATE", "project_root?": "/path/to/project"}
Output: {"name": "CONFIG_UART_BAUDRATE", "kind": "macro",
         "file": "/path/include/config.h", "line": 15,
         "signature": "#define CONFIG_UART_BAUDRATE",
         "is_function_like": false,
         "value": "115200", "expanded_value": "115200",
         "source": "#define CONFIG_UART_BAUDRATE 115200"}
```

**Pre-computed (instant):** When you build the index with `--analyze` (the
default), symbols have pre-generated descriptions, stored in the
`llm_analysis` table. `explain_symbol` returns these descriptions
instantly. This tool makes no LLM call, so there is no waiting.

**On-demand fallback (10–30 s):** When no pre-computed analysis exists, for
example when you built the index with `--no-analyze`, or when fw-context
re-indexed the symbol without re-analysis, this tool falls back to calling
the chat model of the LLM profile of the project. The call stops after the
`timeout` of that profile. When the LLM is disabled (`[llm] enabled = false`), this
tool returns `explain_prompt` and no `source`. The source window is part
of the prompt text. When the LLM call fails (timeout, missing model,
or another error), the result holds a `warning`, `source`, and
`explain_prompt`. In both cases, the AI assistant can answer with its own
model.

fw-context generates the analysis during indexing. fw-context uses the
ifdef-filtered body that the index holds and the callee names from the
reference index, as context. Code in an inactive `#if` branch does not
reach the model. When every line of a body is inactive, fw-context skips
the symbol and calls no model, because the build compiles none of its
code. When you re-index a file with `reindex_file` and
`with_analysis=True` (the default), fw-context regenerates the analysis
of the changed symbols.

The on-demand fallback reads a window of `context_lines` around the
symbol from the disk. That window is not ifdef-filtered.

When the name matches more than one symbol, the result adds
`ambiguous_warning`, `candidates`, and `candidates_total`, in the same
shape as `get_source`. When the file changed after the last index run,
the result adds `stale: true` and a `stale_warning`.

#### `get_symbol_context`

Rich LLM context — body, callers, and callees in one response. Returns
the direct callers and callees, including vendor and SDK code. The call
graph naturally spans the project and vendor boundaries. Each list has a
maximum, and a count of the whole list.

```
Input:  {"name": "modem_connect", "project_root?": "/path/to/project"}
Output: {"name": "modem_connect", "kind": "function",
         "file": "/path/src/modem.c", "line": 210,
         "signature": "int modem_connect(const char* apn)",
         "source": " 210  int modem_connect(const char* apn) {\n  …\n 245  }",
         "callers": [
           {"name": "network_init", "qualified_name": "network_init",
            "file": "/path/src/net.c", "line": 80, "col": 9, "kind": "function",
            "ref_kind": "call", "origins": ["direct"]},
           {"name": "on_registration_timeout", "qualified_name": "on_registration_timeout",
            "file": "/path/src/modem.c", "line": 310, "col": 5, "kind": "function",
            "ref_kind": "call", "origins": ["direct"]}
         ],
         "callees": [
           {"name": "send_at_command", "kind": "function", "file": "/path/src/modem.c"},
           {"name": "wait_for_urc", "kind": "function", "file": "/path/src/modem.c"},
           {"name": "pdp_activate", "kind": "function", "file": "/path/src/net.c"}
         ],
         "indirect_call_sites": [],
         "callers_total": 2, "callees_total": 3, "indirect_call_sites_total": 0}
```

For a function pointer field or variable, the output includes the calls
through it and the functions that it can hold:

```
Input:  {"name": "onData", "project_root?": "/path/to/project"}
Output: {"name": "onData", "kind": "field",
         "indirect_call_sites": [
           {"file": "/path/src/main.c", "line": 16, "col": 5,
            "caller": "test_assign", "caller_kind": "function",
            "kind": "pointer", "slot": "Driver::onData",
            "type": "void (unsigned char *, int)",
            "targets_total": 1,
            "targets": [{"name": "on_rx", "origin": "slot"}]}
         ],
         "indirect_call_sites_total": 1,
         "indirect_targets": [
           {"function": "on_rx", "kind": "function",
            "file": "/path/src/main.c", "line": 4, "origin": "slot",
            "stored_file": "/path/src/main.c", "stored_line": 12,
            "stored_places": 1}
         ],
         "indirect_targets_total": 1}
```

This tool is designed as one-shot LLM context. This tool answers "what
does this do, and how does it fit?" in a single call. Each list stops at
a maximum:

| List | Maximum | Tool that pages it |
|------|---------|--------------------|
| `callers` | 50 `call`, `indirect` and `implicit_construct` references, each with its line, column, `origins` and `entry` (as in `find_callers`) | `find_callers` |
| `callees` | 100 rows, one for each callee and kind of reference | `find_callees_recursive` with `max_depth=1` |
| `indirect_call_sites` | 200 rows of `find_indirect_call_sites` | `find_indirect_call_sites` |
| `indirect_targets` | 50 rows of `find_indirect_targets`, for a field or a variable | `find_indirect_targets` |

`callers_total`, `callees_total`, `indirect_call_sites_total` and
`indirect_targets_total` count each whole list. When the maximum cuts a
list, `callers_hint`, `callees_hint`, `indirect_call_sites_hint` or
`indirect_targets_hint` names the tool that pages it. The hint names no
offset: this list and the tool that pages it do not promise one order of
rows, thus a page of the tool can start at a different row of the list.

`indirect_call_sites` holds, for a field or a variable, the calls through
it (also through a copy of its value), and for a function, a method or a
lambda, the indirect calls that it makes. `slot_escapes: true` marks a
field or a variable that code out of view can write: a call through it
also reaches each function of its type.

For enums, the result includes a `constants` array, with the member
constants and their values, in the same shape as `get_source`: at most
200 constants, `constants_total`, and `constants_hint` when the list is
cut. Enum constants include `enum_value`.

The body follows the same rules as in `get_source`: it is ifdef-filtered,
`source_origin` says `"index"` or `"disk"`, `_source_truncated` marks a
cut body, and an ambiguous name adds `ambiguous_warning`, `candidates`,
and `candidates_total`. Every part of the answer — body, callers, and
callees — is about the one symbol that `ambiguous_warning` names. When
the file changed after the last index run, the result adds `stale: true`
and a `stale_warning`. The callers and callees always come from the
index, thus a stale result can hold an incomplete list.

#### `read_file`

Read a source file, one page at a time, with ifdef-filtered content —
only code that actually compiles for the build of the query.
fw-context replaces an inactive `#ifdef` branch with blank lines, and
keeps the original line numbers.

```
Input:  {"file_path": "src/modem.c", "project_root?": "/path/to/project", "start_line?": 0}
Output: {"file": "/path/src/modem.c", "language": "c", "mtime": 1748534400.0,
         "lines": 512, "content": "/* Modem driver */\n\n#include \"modem.h\"\n…",
         "page": {"total": 512, "offset": 0, "shown": 512, "more": false}}
```

Unlike a generic file reader, this tool returns build-accurate content.
Code that is behind `#ifdef BOARD_V2` is visible only when the build
defines `BOARD_V2`.

The path can be relative to the project root, such as `src/main.cpp`, or
just the filename, such as `main.cpp`. The path matching and the access
rules are the same as in `get_file_map`. This tool falls back to the raw
disk content, with a `warning`, when the indexed `files.content` column is
empty. Run `fw-context index` to populate the ifdef-filtered content.

Comments and preprocessor directives stay in the content: an include
guard, a `#define`, and a block comment with its closing marker. Thus a
blank line is an inactive line, or a line that is blank on disk.

When every line of the file is inactive, the result holds
`all_lines_inactive: true` and a `warning`. Such a file holds code, and
the build of the query compiles none of it. It is NOT an empty file.

When the file changed after the last index run, the result holds
`stale: true` and a `stale_warning`: the content comes from the index, not
from the disk.

`line_numbers=True` prefixes every line with its number, in the format
that `get_source` uses. `start_line` and `end_line` cut a window out of
the file — 1-based, both ends inclusive. A `start_line` of 0 starts at
line 1. An `end_line` of 0 gives one page of at most 2000 lines. Reading
around a known line costs a fraction of the whole file.

**Pages.** Without `end_line`, the answer is one page of at most 2000
lines from `start_line` on. `page` holds the page notice, in lines:

- `total` is the number of lines of the file.
- `offset` is the number of lines before the page.
- `shown` is the number of lines on the page.

When `more` is true, the `hint` names the `read_file` call with the next
`start_line`, for example
`read_file('src/stm32f4xx.h', start_line=2001) reads the next page.`
The hint repeats `line_numbers=True`. A page that is not the whole file
also holds `start_line` and `end_line`. An explicit
`end_line` gives the whole range that it names, and the answer then has
no `page`.

```
Input:  {"file_path": "src/command.h", "start_line": 25, "end_line": 31, "line_numbers": true}
Output: {"file": "/path/src/command.h", "language": "c", "mtime": 1748534400.0,
         "lines": 140, "start_line": 25, "end_line": 31,
         "content": "  25      CLEAR_SD     = 11,\n  …"}
```

`lines` stays the length of the whole file. `start_line` and `end_line`
in the result say which lines the `content` really holds, after the end
was clamped to the length of the file. A negative bound, an `end_line`
before `start_line`, or a `start_line` past the end of the file gives an
`error`.

### Call graph

All graph tools use the cross-reference index. fw-context enables this
index by default. Disable this index with `fw-context index --no-refs`,
or with `[index] index_refs = false`, if you do not need these tools.

#### `find_callers`

Who calls this function? This tool finds direct callers, and indirect
calls through function pointers that fw-context detects in call
arguments, assignments, variable initializers, and struct or array
initializer lists. This tool automatically falls back to a **macro
lookup** when fw-context does not find the symbol as a function or method.

```
Input:  {"name": "uart_write", "project_root?": "/path/to/project", "limit?": 50, "offset?": 0}
Output: [{"total": 2, "offset": 0, "shown": 2, "more": false},
         {"file": "/path/src/main.c", "line": 35, "col": 5, "ref_kind": "call",
          "origins": ["direct"], "caller": "main", "caller_kind": "function"},
         {"file": "/path/src/setup.c", "line": 12, "col": 19, "ref_kind": "indirect",
          "origins": ["direct"], "caller": "setup", "caller_kind": "function"}]
```

Each row is one reference site of one caller. `line` and `col` are the
place of the site, thus two calls on one line are two rows. For an
indirect reference, the place is the name of the function (`f` in
`reg(f)`, `tick` in `&WDT::tick`), not the start of the call. `col` is 0
when the index has no column for the site (an assembly vector table). In
a macro expansion, the
place is the place of the expansion.

`origins` lists the analyses that found the site:

- `"direct"` — the AST of the compiler names the target.
- `"asm"` — the assembly reader (a vector table slot, an alias, a call
  or jump instruction, control that falls into another routine).
- `"sdk"` — a rule of the SDK model: a function of an SDK runs the
  function that a registration puts into a slot, and the call graph
  cannot see the call. A FreeRTOS task starts from a stack frame that the
  port writes, a library of the ESP32 Arduino core has no source, and the
  mbed `EventQueue` keeps an event in memory as `void *`. The row is a
  `"call"` from the function of the rule (`xTaskCreate`,
  `EventQueue::function_call`) at its declaration. The row also has
  `entry`: what starts the function, for example `"the FreeRTOS scheduler
  (vTaskStartScheduler)"`. A `"call"` row of an other origin has `entry`
  too when a rule tells what starts its target. This applies to two kinds
  of row:
  - A call from the function of a rule to a function of its slot. A
    lambda that `function_call` calls through the instance of its
    template gets no second row, but it gets the `entry`.
  - A `"slot"` row whose target came to the site through the slot of a
    rule. `z_thread_entry` calls a Zephyr thread in this way. A plain C
    call of `z_thread_entry` gives no `entry`.

  The built-in rules cover FreeRTOS, ESP-IDF, lwIP, POSIX
  `pthread_once`, the NVM of Nanostack, the stdio of picolibc and
  avr-libc, Zephyr threads, CMSIS and the mbed `EventQueue` (`call`,
  `call_in`, `call_every`; a handler of `queue.event()` gets no caller
  from the model).
  `[[call_graph.sdk]]` adds rules (see the configuration).
- `"instantiation"` — the body of a template instance. A call in a
  template body that names a dependent type (`device.sample()` with
  `T& device`) has a target only in an instance. The edge is stored on the
  template (caller and target), at the place of the call in the template.
- `"slot"` — an indirect call (through a function pointer, a
  `std::function` or a converted lambda) reaches a function that the code
  puts into the slot that it calls through: a field, a variable, a
  parameter or a return value, also through other slots and other files.
  The row is a `"call"` at the place of the indirect call.
- `"type_only"` — an indirect call whose slot does not tell its targets
  reaches each function of its type whose address the build takes. That
  is the case when code out of view can write the slot (its address
  escapes), and when the call names no slot. The set can hold functions
  that the call never reaches. A slot into which no code of the build puts
  a function, and which does not escape, gives no edge. A call through a
  `std::function` or another callable object gets no `"type_only"` edge.
  A call of an address that is a number (a bootloader that starts the
  application: `((entry_t)APP_RESET)()`) gets no edge: no code of the
  build is there.

A site that two analyses find is one row with both names.

**Assembly.** In assembly a function has no extent, thus fw-context finds
the routines from the flow of control, as a disassembler does:

- A routine starts at a label that code enters from elsewhere: a label
  that the file exports or types as code (`.global`, `.weak`,
  `.type ...,%function`, `.size`, `.thumb_func`), a label that a construct
  which fw-context cannot read can export, the target of a call, and a
  label whose address the file takes (`ldr r0, =X`, `la t0, X`, `.word X`).
- Its body is the code that its start reaches: by falling through, and by
  a jump to a label that starts no routine. Code that several routines
  reach (a shared tail) belongs to each of them. The code of a call to a
  label with no symbol (`bl .Lsub`, `bl 1f`) is part of the body too. The
  flow goes on after such a call only when that code comes back. A
  `pop {pc}` there without its own `push {lr}` (the far branch of Thumb-1)
  is a return of the routine.
- Its edges: each call, each jump to the start of another routine or to a
  symbol outside the file (a tail call, kind `"call"`), and falling into
  the start of another routine that holds code. A jump inside its body is
  no edge. A fall reaches the label of the same file also when the label
  is weak and a C function of the same name wins the link.
- A register call counts when the register gets the address just before
  (`ldr r0, =SystemInit` then `blx r0`).

The instruction sets that fw-context reads are ARM and Thumb, RISC-V and
Xtensa, from the `--target` of the file. Four limits:

- A call returns, as the instruction set says, unless it calls a routine
  of the same file that never returns. A routine elsewhere that never
  returns (a panic handler, an RTOS exit that replaces the return
  address) can thus give an edge for falling into the routine after the
  call.
- The code of a construct that fw-context cannot read (a macro with a
  condition in its body) gives no edge. The flow passes the construct
  only when a path through its statements reaches its end. The branches
  of its conditionals are alternatives, and a conditional or a repetition
  that fw-context cannot evaluate can also take none of its text. When a
  path can leave it (a return, a jump out of it), the routine can return
  there. A jump out of it to a label of the file ends that path.
- A jump whose target is not known (a table branch) ends the flow, and so
  does a jump to its own place (`b .`).
- Code in a subsection (`.text 1`, `.subsection 1`), a section group or a
  `unique` section gets no fall from code in another piece of it.

**Templates.** A call to an implicit template instance (`read_twice<Sensor>`,
`Box<int>::get`) is an edge to the template, because the template is the
code of the instance and the instance has no symbol of its own. An
explicit specialization is written code, and an edge to it stays on it.

Indirect edges (`ref_kind: "indirect"`) appear when a function pointer
references a function through any of these patterns:
`callback(&Class::method, this)`, `driver.onData = &handleData`,
`void (*fp)(int) = &handler`, or `{.on_data = &handler}`.

A call through a pointer that reaches the function is a `"call"` row at
the place of the call, with origin `"slot"` or `"type_only"`. For the
calls through one pointer, and the functions that each reaches, use
`find_indirect_call_sites`. For the functions that one pointer can hold,
and where the code stores them, use `find_indirect_targets`.

**Ambiguous name.** When the name matches more than one symbol, such as
two classes with a method of the same name, the answer holds the call
sites of all of them. A leading `warning` row names the symbols, and each
row carries `target_qualified_name`, the symbol that the row belongs to.
Give the full qualified name to ask about one symbol only. The same
applies to `find_references`, `find_call_path`,
`find_all_callers_recursive`, `find_callees_recursive`,
`find_indirect_call_sites`, and `find_indirect_targets`.

**Virtual methods.** A virtual method with no call site of its own
answers with the call sites of its base method and of the sibling
overrides of that base. A `warning` row leads such an answer, and each
row carries two more fields:

- `recorded_against` — the symbol that the index records the call
  against: the base method, or a sibling override.
- `reaches_this_symbol` — `true` when the row is recorded against the base
  method. Such a call reaches this override when the object has this
  type. A row with `false` is recorded against a sibling override, and it
  reaches that sibling and not this method.

Read both fields before you report a caller count. `find_references`
behaves in the same way.

#### `find_references`

All uses of a symbol — calls, reads, member access, indirect references.
When fw-context does not find the symbol, this tool automatically falls
back to a **macro lookup**. In that case, this tool returns
`ref_kind: "macro_use"` for a file that uses the macro.

```
Input:  {"name": "g_sensor_data", "project_root?": "/path/to/project", "limit?": 50, "offset?": 0}
Output: [{"total": 74, "offset": 0, "shown": 50, "more": true,
          "hint": "find_references('g_sensor_data', offset=50) reads the next page."},
         {"file": "/path/src/sensor.c", "line": 12, "col": 9, "ref_kind": "ref",
          "origins": ["direct"], "caller": "sensor_task", "caller_kind": "function"}, …]
```

Macro fallback:
```
Input:  {"name": "CONFIG_BUFFER_SIZE", "project_root?": "/path/to/project"}
Output: [{"kind": "macro", "name": "CONFIG_BUFFER_SIZE", "file": "…", "line": 42, …},
         {"file": "…", "ref_kind": "macro_use", "_match_snippet": "…CONFIG_BUFFER_SIZE…"}, …]
```

`ref_kind` values: `"call"` (direct call), `"ref"` (variable read/write),
`"member"` (member access), `"indirect"` (function pointer reference in
arguments, assignments, initializers, or init lists),
`"implicit_construct"` (the constructor that the compiler selects for an
object at namespace or class scope; a local object, a new-expression and a
member initializer give a `"call"`), `"macro_use"` (macro usage
in file), `"vector"` (a slot of an assembly vector table names the
symbol; `file` and `line` are the table entry), `"vector_data"` (a slot
holds an address computed from the symbol, such as the initial stack
pointer), `"runtime_vector"` (a `NVIC_SetVector` call installs the symbol
into a slot at run time), `"alias"` (`.thumb_set`: another assembly name
for the symbol). A row of an edge of the SDK model also has `entry`, as
in `find_callers`.

#### `find_call_path`

Find paths between two functions via BFS in the call graph.

```
Input:  {"from_name": "main", "to_name": "uart_send_byte", "project_root?": "/path/to/project", "max_depth?": 10}
Output: [{"depth": 3, "chain": "main → app_init → uart_write → uart_send_byte",
          "target_usr": "c:@F@uart_send_byte"}]
```

Returns up to 5 distinct paths, in the order that the BFS finds them. The
order is fixed: the same query gives the same paths. The tool does not
check that a path is the shortest. The search runs from both ends, and
each end goes up to `max_depth` hops. Thus a path can hold up to
2 × `max_depth` edges. When the search finds no path within the depth,
the result is one `info` dict. Requires both symbols to be in the index.
Each path carries `target_usr`, the USR of the symbol
that the path ends at. It tells two overloads apart. A chain that the
search finds at several meeting points is reported once.

When `to_name` matches more than one symbol, the search reaches all of
them, and each path also carries `target_qualified_name`. The answer can
then hold two direct paths to two targets of the same name.

**No pages.** This tool takes no `offset` and gives no page notice,
because fw-context cannot count the paths. A trailing `info` row says
when the answer can leave out paths:

- The search found 5 paths and stopped. More paths can exist.
- The search used its budget of node expansions before it reached each
  node within the depth. More paths can exist.
- `from_name` calls `to_name` directly. The search stopped at the direct
  call and did not look for longer paths.

When the search used its budget and found no path, the answer is one
`info` row. That row says that a path can still exist, and NOT "no path".
Then name a start or a target that is nearer, or use `find_callers`.

#### `find_all_callers_recursive`

All transitive callers — who calls this, directly or indirectly?

```
Input:  {"name": "gpio_set", "project_root?": "/path/to/project", "max_depth?": 5, "limit?": 50, "offset?": 0}
Output: [{"total": 12, "offset": 0, "shown": 12, "more": false},
         {"name": "led_toggle", "qualified_name": "led_toggle", "kind": "function",
          "file": "/path/src/led.c", "depth": 1}, … (2 steps away), … (3 steps away)]
```

fw-context deduplicates the results. Each caller appears once, at its
shortest distance.

The page notice comes before the rows, and after the `warning` row of an
ambiguous name. `total` counts every caller within `max_depth`. The hint
repeats `max_depth` when it is not the default. A page after the last row
gives one `info` dict that names the total. `find_callees_recursive` pages
in the same way.

Each row holds `name`, `qualified_name`, `kind`, `signature`, `depth`, and
`file` (absolute). There is no `line`, because one caller can hold several
call sites. For the line of each call, use `find_callers` on the name
that this tool reports. `find_callees_recursive` gives the same fields.

#### `find_callees_recursive`

What does this call, directly or indirectly?

```
Input:  {"name": "main", "project_root?": "/path/to/project", "max_depth?": 5, "limit?": 50, "offset?": 0}
Output: [{"total": 87, "offset": 0, "shown": 50, "more": true, "hint": "…offset=50…"},
         {"name": "spi_init", "kind": "function", "file": "/path/src/spi.c", "depth": 1},
         {"name": "spi_transfer", "kind": "function", "file": "/path/src/spi.c", "depth": 2}, …]
```

#### `find_dead_code`

Finds functions that have a definition, but no caller. Returns two categories:

```
Input:  {"project_root?": "/path/to/project", "limit?": 100, "offset?": 0, "project_only?": true, "exclude_paths?": ["lib/%"]}
Output: [
  {"total": 12, "offset": 0, "shown": 12, "more": false},
  {"name": "orphan_fn", "kind": "function", "file": "/path/src/utils.c",
   "signature": "void orphan_fn()", "line": 200,
   "status": "dead", "reason": "no references found — likely unused"},
  {"name": "handler_timeout", "kind": "function", "file": "/path/src/main.c",
   "signature": "void handler_timeout()", "line": 25,
   "status": "possibly_dead",
   "reason": "its address is taken, but no call of the build reaches it",
   "indirect_refs": "/path/src/main.c:60"},
  …
]
```

**`"dead"`** — no references at all (neither calls nor function pointer
assignments). Likely unused.

**`"possibly_dead"`**: code takes the address of the function
(`ref_kind="indirect"`), but no call of the build reaches it: no indirect
call has it as a target. This means the function **might** run through
unindexed code, or through a type-erased API. Treat this result as
uncertain, not as confirmed dead code. Verify each result with
`find_indirect_targets`, which names each place that stores its address,
before you delete the function. A function that an indirect call reaches
by its type only (origin `"type_only"`) has a call, thus it is not
reported, also when no code really calls it.

Each row also holds `qualified_name`. `file` is absolute, and `line` is
the line of the definition.

Expect additional false positives from entry points (`main`), virtual
method overrides, constructors called via factories, and weak-aliased
symbols. fw-context checks only definitions with
`kind IN ('function', 'method', 'constructor', 'destructor')`.

ISRs: a handler that a readable vector table names carries a reference,
thus it is not reported as `"dead"`. An assembly table of `.word` entries
gives a `"vector"` reference. A table that the build generates in C gives
an `"indirect"` reference, thus such a handler can appear as
`"possibly_dead"`. A handler that a `NVIC_SetVector` call installs gives a
`"runtime_vector"` reference. Expect ISRs as `"dead"` false positives
where the architecture builds its table from branch instructions (arm64,
Xtensa, MIPS), and where a table slot holds an address without a name.
Use `get_vector_table` to see the table.

By default, fw-context excludes SDK and vendor paths automatically, with
the `is_project` column, which respects the project's `vendor_paths` and
`project_paths` configuration. Use `exclude_paths` for additional LIKE
patterns on top of this. A `%` matches any suffix, for example `lib/%`.

#### `find_hotspots`

Most-called functions ranked by caller count.

```
Input:  {"project_root?": "/path/to/project", "limit?": 20, "offset?": 0, "project_only?": true, "exclude_paths?": ["lib/%"]}
Output: [{"total": 212, "offset": 0, "shown": 20, "more": true,
          "hint": "find_hotspots(offset=20) reads the next page."},
         {"name": "log_debug", "kind": "function", "caller_count": 147, …},
         {"name": "millis", "kind": "function", "caller_count": 89, …}, …]
```

Each row holds `name`, `qualified_name`, `kind`, `signature`, `file`
(absolute), `line`, and `caller_count`. For the call sites of one hotspot,
use `find_callers`.

#### `find_wrapper_callers`

Find wrapper classes that call methods of a driver class. This tool is
useful for understanding an adapter or wrapper architecture.

```
Input:  {"class_name": "UART_DRIVER", "project_root?": "/path/to/project", "limit?": 20, "offset?": 0}
Output: [{"total": 3, "offset": 0, "shown": 3, "more": false},
         {"wrapper_class": "UART", "method_count": 2,
          "methods": [
            {"method": "send", "qualified_name": "UART::send", "kind": "method",
             "file": "/path/src/uart.cpp",
             "calls": [{"driver_method": "send", "line": 45}]},
            {"method": "init", "qualified_name": "UART::init", "kind": "method",
             "file": "/path/src/uart.cpp",
             "calls": [{"driver_method": "configure", "line": 30},
                       {"driver_method": "enable", "line": 31}]}]}, …]
```

Pass a fully-qualified class name (`hal::UART_DRIVER`) or just the bare
name (`UART_DRIVER`). The name is case-sensitive. When no top-level class
has a bare name, the name matches the class of that name in each
namespace, but not a class whose name only ends with it: `Gap` does not
match `PalGap`. The methods of a class nested in the driver class count as
driver methods.

fw-context groups the results by wrapper class. A
free function goes into `wrapper_class: "(global)"`. `file` is on each
method, not on the class, because one class can span several files.
`driver_method` is the bare name of the driver method.

A page is a slice of the wrapper classes, in the order of the class name.
`limit` is the number of classes on one page (default 20, max 100). Each
class comes with all of its methods and all of its calls into the driver,
thus a class is never split over two pages. `total` counts every wrapper
class. A page after the last class gives one `info` dict that names the
total. No match gives one `info` dict.

#### `find_indirect_call_sites`

Find the indirect calls through a function pointer field or variable, or
the indirect calls that a function makes, with the functions that each
call reaches.

```
Input:  {"name": "onData", "project_root?": "/path/to/project", "limit?": 50, "offset?": 0}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"file": "/path/src/main.c", "line": 16, "col": 5,
          "caller": "test_assign", "caller_kind": "function",
          "kind": "pointer", "slot": "Driver::onData",
          "type": "void (unsigned char *, int)",
          "targets_total": 1,
          "targets": [{"name": "handler_data", "origin": "slot"}]}]
```

An indirect call goes through a slot: a field, a variable, a parameter or
the return value of a function that holds a function
(`driver.onData(buf, len)`, `g_cb(42)`, `handlers[i](x)`), or the
`operator()` of a `std::function` or of another callable object. For a
field or a variable, the answer holds each call through it, also through a
copy of its value (`cb_t f = drv->onData; f(1);`). For a function, a
method or a lambda, it holds the indirect calls that the code makes. A
parameter is no symbol: ask with its function.

Each row:

- `kind` — `"pointer"` (a call through a function pointer), `"object"`
  (the `operator()` of a callable object), or `"address"`: a call of an
  address that is a number, such as a bootloader that starts the
  application (`((entry_t)APP_RESET)()`). An `"address"` row holds
  `address`, the text of the address, and no target: no code of the build
  is there.
- `slot` — what the call goes through, as a reader names it
  (`Driver::onData`, `parameter 0 of attach`, `return of pick`), or `""`
  when the call names none; `no_slot` then says why.
- `targets` (at most 10) and `targets_total` — the functions that the call
  reaches, the `"call"` edges of `find_callers`. `origin` is `"slot"` (the
  code puts the function into this slot, or into one that flows into it)
  or `"type_only"` (each function of the type of the call whose address
  the build takes: a call with no slot, or through a slot that code out of
  view can write, which `slot_escapes: true` marks).

The name resolves as in every symbol tool. A name of several symbols
answers for each of them: a `warning` row names them, and each row carries
`target_qualified_name`.

`limit` (max 200) is the size of one page. `total` counts every call site
of the answer. A page after the last call site gives one `info` dict that
names the total. `find_indirect_targets` pages in the same way.

#### `find_indirect_targets`

Find the functions that a function pointer field or variable can hold,
and where the code stores each of them; or, for a function, where the code
stores its address and which indirect calls reach it.

```
Input:  {"name": "onData", "project_root?": "/path/to/project", "limit?": 50, "offset?": 0}
Output: [{"total": 1, "offset": 0, "shown": 1, "more": false},
         {"function": "handler_data", "kind": "function",
          "file": "/path/src/handlers.c", "line": 4, "origin": "slot",
          "stored_file": "/path/src/main.c", "stored_line": 14,
          "stored_places": 1, "stored_in": ["parameter 0 of drv_set_rx"]}]
```

The answer comes from the data flow of the build, not from names: a
function reaches a field when the code stores it there, or stores it in a
slot whose value flows there — an argument of `drv_set_rx(handler_data)`
into the parameter, the parameter into the field — in any file of the
build. `stored_file` and `stored_line` are the first place that stores the
function, `stored_places` counts the places of every way to the field
(`set1(ev); set2(ev);` gives two), and `stored_in` lists the slots that
the code stored it in, when one of them is not the queried one.

A place in the build artifact (`zephyr/zephyr_pre0.elf` of the build
tree, at line 0) is an interrupt registration that a Zephyr build
recorded. `IRQ_CONNECT` writes it into the `.intList` section, and the
generated table `_sw_isr_table` holds addresses only. Such a handler is in
the field `_isr_table_entry::isr`, and a function in its argument is in
parameter 0 of the handler. For a function, the `context` of such a place
is `"<interrupt registration of the build>"`. A direct interrupt
(`ISR_FLAG_DIRECT`) and an interrupt connected at run time give no such
place.

A leading `warning` row says when code out of view can write the field or
the variable (its address escapes): a call through it also reaches each
function of its type, which `find_indirect_call_sites` lists with origin
`"type_only"`. The warning comes also when no code of the build stores a
function into it, followed by an `info` row: a callback that a library out
of the build registers (`hal_register(&hal_cb)`). A variable of a struct
type is no slot: ask about its fields.

For a function, each row has `relation`:

- `"stored"` — `file`, `line`, `col`: a place that takes the address of
  the function; `slot`: the slot that receives it (`""` when none is
  known); `context`: the code that stores it.
- `"called"` — `file`, `line`, `col`, `caller`, `caller_kind`, `origin`:
  an indirect call that reaches the function. The origin `"sdk"` is a
  function of an SDK that runs it (see `find_callers`), and `entry` then
  tells what starts it.

For the calls through a pointer, use `find_indirect_call_sites`.

#### `trace_data_flow`

Trace how data of a given type flows to a target function. **Experimental.**

```
Input:  {"type_name": "SensorData", "to_symbol": "uart_send", "project_root?": "/path/to/project", "max_depth?": 8, "limit?": 15, "offset?": 0}
Output: [{"total": 2, "offset": 0, "shown": 2, "more": false},
         {"_summary": "1/2 source functions on this page reach 'uart_send' within depth 8",
          "_type": "SensorData", "_target": "uart_send"},
         {"source_name": "sensor_read", "source_qualified_name": "sensor_read",
          "source_kind": "function", "source_file": "/path/src/sensor.cpp",
          "source_line": 120, "caller_count": 4, "reachable": true,
          "paths": [{"depth": 2, "chain": "sensor_read → pack_payload → uart_send",
                     "target_usr": "c:@F@uart_send"}]},
         {"source_name": "sensor_log", "source_qualified_name": "sensor_log",
          "source_kind": "function", "source_file": "/path/src/log.cpp",
          "source_line": 40, "caller_count": 1, "reachable": false}]
```

Finds the definitions whose signature mentions `type_name` (substring
match, any symbol kind, most-called first), then looks for call paths from
those definitions to `to_symbol`. The page notice comes first, and
`total` counts every source function that matches. A `_summary` row
follows, and it describes the source functions of this page. `limit`
(max 15) is the number of source functions on one page. The hint repeats
`max_depth` when it is not the default.

Each source row holds up to 3 `paths`, in the shape that `find_call_path`
gives. An unreachable source has no `paths` key. When `to_symbol` matches
more than one symbol, a source row also holds the `warning` that names
them, and each path its `target_qualified_name`. `timed_out: true` means
that the time budget (`timeout_ms`) ran out before the search for that
source began: its `reachable: false` means "not checked". Such a source
counts as shown, thus the hint goes past it. To do a check of it, call
again with the same `offset`: each page gets the whole time budget.

A page after the last source function gives one `info` dict that names
the total. When nothing matches, the result is one `info` dict. Does
**not** resolve type transformations, for example CBOR encoding. Use this
tool together with `find_call_path`, to verify specific paths.

#### `get_vector_table`

Read the interrupt vector table, and say what services each interrupt.
Nothing calls a handler — the hardware reads a slot and jumps — thus the
other graph tools show a handler as unreferenced. This tool reads the
table itself.

```
Input:  {"project_root?": "/path/to/project", "unhandled_only?": false, "limit?": 400, "offset?": 0}
Output: [{"total": 98, "offset": 0, "shown": 98, "more": false},
         {"slot": 0, "name": "__StackTop", "file": "/path/.link_script.ld", "line": 148,
          "status": "linker", "source": "assembly",
          "table_file": "/path/startup_stm32f429xx.S", "table_line": 60},
         {"slot": 44, "name": "TIM2_IRQHandler", "file": "/path/src/timer.c", "line": 31,
          "status": "c", "source": "assembly",
          "table_file": "/path/startup_stm32f429xx.S", "table_line": 104,
          "overridden": {"file": "/path/startup_stm32f429xx.S", "line": 412}},
         {"slot": 45, "name": "TIM3_IRQHandler", "file": "/path/startup_stm32f429xx.S", "line": 413,
          "status": "unhandled", "source": "assembly",
          "table_file": "/path/startup_stm32f429xx.S", "table_line": 105,
          "aliases": {"name": "Default_Handler", "file": "/path/startup_stm32f429xx.S", "line": 380}},
         …,
         {"coverage": "…"}, {"interrupts": "…"}]
```

**`slot` is the position inside its own table.** What the position means
belongs to the architecture. On Cortex-M, slots 0 to 15 are the system
exceptions, and slot 16 + n is external interrupt n. fw-context does not
renumber slots across tables: two tables both start at 0. Read `slot`
together with `table_name` and `source`.

**A slot has a position only when fw-context knows it.** This is not so
when the table holds other bytes (`.space`, an instruction), entries of
two sizes, a subsection, or a construct that fw-context cannot read (a
macro it refuses, a condition with no known value). Such a slot is not in
this list. Its edge stays, and `find_references` shows it.

**A slot finds its handler by the link name**, as the linker does. A name
that the assembly unit defines itself (not `.weak`) is that definition. A
label of a file that the unit includes counts too. Else a strong
definition wins over a weak one, and a `PROVIDE` of the linker script
loses to any definition of an object file. The language gives no rank:
a strong definition in C and one in assembly are two equal candidates.
A C definition is weak when a declaration of its translation unit has
`__attribute__((weak))` or `[[gnu::weak]]` (through a macro such as
`__weak` too), as GCC reads it. `#pragma weak` is not seen: a definition
made weak only by it counts as strong. A weak and a strong C definition
of one function are one symbol of the index, and it keeps the strong one:
thus `overridden` never names a C stub that C replaced. When no file defines the name, a C
declaration of it (a function that a library defines) is the handler. A
C++ method or a `static` function with the same name is never the
handler: the linker does not see it under that name. A name with two
equal candidates gives no handler. A slot of a table in C that names a
declaration in a header gets the definition of the same rules, and
`overridden` is the weak definition of the same link name.

**Paths are absolute**, as in the other graph tools. This applies to
`file`, `table_file`, and the paths in `overridden`, `aliases`, and
`installed` (also `at`, a `file:line`). A `"build"` row without a single
definition has an empty `file`.

`status` says what services the interrupt:

| Status | Meaning |
|--------|---------|
| `"c"` | A definition outside assembly, or a C declaration of a function that a library defines (then `file` is the header). Code runs. `overridden` holds the weak definition that it replaced, when the index holds one. |
| `"assembly"` | An assembly definition that is not an alias of another symbol. Assembly services the interrupt. |
| `"unhandled"` | An assembly name that is an alias (`.thumb_set`) of another symbol, and nothing overrode it. fw-context reads this from the alias edge only, not from weakness. `aliases` names the target, usually `Default_Handler`, an infinite loop. |
| `"runtime"` | The image holds that alias, but a `NVIC_SetVector` call installs a real handler at run time (a target with `CMSIS_VECTAB_VIRTUAL`). The interrupt is serviced only after the registering code has run. |
| `"data"` | The slot holds an address built from the symbol, such as `.word sym + CONST`. On Cortex-M this is slot 0, the initial stack pointer. It is not code. |
| `"linker"` | The linker script gives the address, and no compiled file defines the name. Slot 0 of a CMSIS table looks like this. It is not code. |
| `"dispatcher"` | The target holds more than one slot of the table AND calls through a pointer, such as Zephyr's `_isr_wrapper`. It decides at run time where to go. Follow it with `get_symbol_context`: its callees can include the handlers that the build registered. |

`source` says where a row came from:

| Source | Meaning |
|--------|---------|
| `"assembly"` | A table of `.word` or `.long` address words, as a CMSIS startup file writes it. |
| `"c"` | A C array whose elements are function addresses, as a build that generates its table writes it. The row also holds `table_name` and `table_usr`. |
| `"build"` | A registration that the build recorded, for a slot that the other two sources cannot name. The row can hold `argument`, the symbol that the build passes to the handler. It is an argument, not a second handler. |

fw-context recognizes a C table by its shape, not by its name. Thus any
array of function addresses is reported, and `table_name` tells a table
of handlers from, for example, a table of state machine steps.

An assembly row can hold `installed`: one entry per `NVIC_SetVector` call
site, with `name`, `file`, `line`, and `at` (where the registration
happens). A row with a real static definition keeps its own status and
still carries `installed`.

The page notice comes before the slots, and `total` counts every slot of
every table. The slots come in the order of source, then table, then
slot. `limit` (max 1000) is the size of one page. When `unhandled_only`
is true, the hint repeats it. A page after the last slot gives one `info`
dict that names the total, and then the rows that follow. An answer with
no slot row has no page notice.

Rows other than slots follow the slots of each page. The page does not
apply to them, thus they are on every page. They describe the whole
table:

- `coverage` — one row per C table that has slots with no function name.
  Such a slot holds a zero, an address that the linker resolved, or data.
  In a table of handlers that is an unused vector. In Zephyr's
  `_sw_isr_table` it is the opposite: the unnamed slots are the
  interrupts in use.
- `interrupts` — which interrupts the build connected and which it did
  not, where the build recorded its registrations. When the build enables
  `CONFIG_DYNAMIC_INTERRUPTS`, the text says that some interrupts can be
  connected at run time.

`unhandled_only=true` returns only the `"unhandled"` slots, and the
`interrupts` row. A build that generates its table writes no alias, thus
it gives no `"unhandled"` slot. There, the `interrupts` row is the answer.

The answer is never empty. One `info` row says when the build has no
vector table that this tool can read. An architecture that builds its
table from branch instructions (arm64, Xtensa, MIPS) gives this answer.
Use `find_references` on a handler name instead. Requires the reference
index.

### Class analysis

#### `get_inheritance_chain`

Return the C++ inheritance hierarchy for a class or struct — direct bases
(what this inherits from) and direct derived classes (what inherits from
this), with access level and virtual flag.

```
Input:  {"class_name": "UART_DRIVER", "project_root?": "/path/to/project", "transitive?": false, "max_depth?": 10, "limit?": 100, "offset?": 0}
Output: {"name": "UART_DRIVER", "qualified_name": "hal::UART_DRIVER",
         "kind": "class", "file": "/path/src/UART_DRIVER.h", "line": 45,
         "bases": [{"name": "SerialBase", "usr": "c:@...", "access": "public",
                     "is_virtual": false, "file": "/path/src/SerialBase.h"}],
         "derived": [{"name": "UART", "usr": "c:@...", "access": "public",
                       "is_virtual": false, "file": "/path/src/UART.h"}]}
```

When `transitive: true`, adds `all_bases` (ancestors BFS) and `all_derived`
(descendants BFS) with `depth` and cycle detection for diamond inheritance.

Each of the two lists is one page, in the order of depth, then name.
`limit` is the size of the page (default 100, max 500). `offset` skips
that many classes, in the two lists together. `all_bases_page` and
`all_derived_page` hold the page notice of each list. `limit` and
`offset` apply only with `transitive: true`. The hint repeats `max_depth`
when it is not the default. A hierarchy below a root class of a framework
can hold thousands of classes.

The `class_name` can be a bare name (`UART_DRIVER`) or qualified
(`hal::UART_DRIVER`). Only classes and structs are valid targets.

#### `get_class_members`

Return all methods, fields, and nested types of a class/struct grouped by kind.

```
Input:  {"class_name": "ModemManager", "project_root?": "/path/to/project", "limit?": 200, "offset?": 0}
Output: {"name": "ModemManager", "qualified_name": "ns::ModemManager",
         "kind": "class", "file": "/path/src/modem.h", "line": 120,
         "members": {
             "method": [{"name": "send", "qualified_name": "ns::ModemManager::send",
                          "signature": "int send(const uint8_t*,size_t)",
                          "is_virtual": false, "is_pure_virtual": false, "line": 150}, …],
             "field": [{"name": "_baudrate", …}, …],
             "constructor": [{"name": "ModemManager", …}],
             "enum": [{"name": "State", …}]
         },
         "member_count": 12,
         "page": {"total": 12, "offset": 0, "shown": 12, "more": false}}
```

A page holds the members in one order: kind, name, and line. fw-context
groups the members of a page by kind after the cut, thus one kind can
continue on the next page. `limit` is the size of one page (default 200,
max 500), and `offset` skips that many members. `member_count` counts
every member, not only the page. `page` holds the page notice. A page
after the last member gives one `info` dict that names the total.

This tool shows the full API surface, without opening the header file.
This tool also works for C structs, but a struct will not have methods. This tool returns
`member_count: 0` for an index that predates this feature.

#### `get_template_instances`

Find concrete instantiations of a class or function template.

```
Input:  {"template_name": "std::vector", "project_root?": "/path/to/project", "limit?": 50, "offset?": 0}
Output: [{"total": 3, "offset": 0, "shown": 3, "more": false},
         {"name": "vector", "qualified_name": "std::vector", "kind": "class",
          "file": "/usr/include/c++/12/bits/stl_vector.h", "line": 428,
          "is_definition": true, "signature": "",
          "instances": [{"name": "vector", "qualified_name": "std::vector<int>",
                          "kind": "class", "file": "/path/src/main.cpp", "line": 42,
                          "signature": "class vector<int>", "is_definition": true}, …],
          "instance_count": 3}]
```

The result is a list: the page notice, then one dict. That dict describes
the template itself and holds the `instances` list, which is one page of
the instances. `limit` (max 200) is the size of the page, and `offset`
skips that many instances. `instance_count` counts all instances: it is
the same number as `total`. A page after the last instance gives one
`info` dict that names the total. A dict with `error` means
that the name was not found, is not a template, or the query failed. When
a file of the answer changed after the last index run, a `warning` dict
comes first.

Returns an empty `instances` list when the template is declared but
fw-context never finds an instantiation in the project code. Works for
both class templates (`CXCursor_CLASS_TEMPLATE`) and function templates
(`CXCursor_FUNCTION_TEMPLATE`). fw-context resolves the template by name,
exact or qualified, in the same way as `lookup_symbol`.

#### `get_method_overrides`

Show which virtual methods override which base-class methods, and which
derived-class methods override this one.

```
Input:  {"method_name": "UART_DRIVER::send", "project_root?": "/path/to/project"}
Output: {"name": "send", "qualified_name": "hal::UART_DRIVER::send",
         "kind": "method", "file": "/path/src/UART_DRIVER.cpp", "line": 88,
         "signature": "int send(const uint8_t *, size_t)",
         "overrides": [{"usr": "c:@...", "name": "send", "qualified_name": "SerialBase::send",
                         "kind": "method", "file": "/path/src/SerialBase.h", "line": 30}],
         "overridden_by": []}
```

The result has no virtual flags. For `is_virtual` and `is_pure_virtual`,
use `get_class_members` or `lookup_symbol`. A related `file` can be
`null` when the index has no path for it. When a file of the answer
changed after the last index run, the dict adds `stale: true` and a
`stale_warning`. On failure, the dict holds `error`.

Uses the `overrides` table. The compiler records each override when
fw-context parses a translation unit, thus an override that writes a type
through an alias, and an override of a method of a class template
instance, are in it. An overload that is not an override is not. A method
of a class template whose base depends on a template parameter has no
row. For a non-virtual method, or a method
whose class has no ancestors, both `overrides` and `overridden_by` are
empty lists.

### Index maintenance

#### `get_project_status`

Check the health of the index of the project, and list its builds. Call
it first in each session, and call it again while you wait for a reindex.

```
Input:  {"project_root?": "/path/to/project", "fast?": true}
Output: {"project_id": "c3d4…", "project_root": "/path/to/project",
         "build_system": "zephyr", "schema_version": 84935291, "current_schema": 84935291,
         "vendor_paths": [], "project_paths": [],
         "status": "ready", "reindex_needed": false, "reindex_reasons": [], "stale": false,
         "index_message": "Index is fully up to date (2 builds).",
         "builds": [
           {"variant": "nrf52840-dev", "image": "app", "board": "nrf52840dk/nrf52840",
            "symbol_count": 12430, "file_count": 1502, "indexed_at": "2026-06-05 09:35:18",
            "status": "ready", "reindex_state": null, "reindex_needed": false, "stale": false,
            "modified_files_count": 0, "header_affected_tus": 0,
            "parse_errors": {"units": 0, "errors": 0, "fatal_units": 0, "first": []}, "reasons": []},
           {"variant": "nrf52840-dev", "image": "mcuboot", "board": "nrf52840dk/nrf52840",
            "symbol_count": 3120, "file_count": 480, "indexed_at": "2026-06-05 09:31:02",
            "status": "ready", "reindex_state": null, "reindex_needed": false, "stale": false,
            "modified_files_count": 0, "header_affected_tus": 0,
            "parse_errors": {"units": 0, "errors": 0, "fatal_units": 0, "first": []}, "reasons": []}],
         "bg_reindex_running": false, "vec_available": true}
```

**Read-only, with two exceptions.** The tool removes only marker files:

- The last index run can leave a marker that says that the build is not
  there. When the tool finds that build there again, for example after a
  build in the IDE, it removes the marker.
- A `reindex.pid` or a `reindex.pending` that holds the PID of a process
  that no longer runs is not current. The tool removes it.

The tool makes no other change. The tool takes no `variant` and no
`image`, because it reports every build. It creates no `.fw-context` file
in a project that is not initialized. This tool does not spawn background
tasks. The server startup thread and the file watcher manage the
background reindex. `bg_reindex_running` reports whether an index run is
active, or the watcher has work that it did not complete. Only while a
run is active, `reindex_progress` holds the newest
progress or error line that fw-context wrote for that run. fw-context
skips the output of the build tools in the same log.

**`vec_available`** is `true` when the `sqlite-vec` extension loads into
SQLite in this server process. When it is `false`, `vec_error` (a string)
holds the reason. `vec_error` is not there when the extension loads.

**`builds`** lists every build of the index, one entry for each
`(variant, image)` pair: `{variant, image, board, symbol_count,
file_count, indexed_at, status, reindex_state, reindex_needed, stale,
modified_files_count, header_affected_tus, parse_errors, reasons}`. A build whose
manifest is not `"full"` also holds `manifest_verification`. The list shows
what fw-context has indexed, not what the config declares. On a project
of more than one build, fw-context selects no build: each query tool must
get the arguments of one build, as the error lists them (`variant`,
`image`, or the two). Select the build from the task, and ask the user
when the task does not identify one.

**`reindex_state`** of a build has the values of `index_state` (see
[The state of the index](#the-state-of-the-index)), and `null` when the
index of the build is current. Read it for the build that the task needs:
one build can be current while an index run updates another. The state of
a build counts each reason of the build, the modified files, the stale
headers, and an index without full header tracking.

**`declared_not_indexed`** is present when `[[build.variants]]` declares
a variant that the index does not hold. Each entry is `{variant,
command}`, and `command` is `fw-context index --build --variant <name>`.
No query reaches such a variant until you run the command.

**`failed_not_indexed`** is present when the last index run failed for a
build that the index does not hold. Each entry is `{variant, image,
reason}`. `image` is `null` when the build of the variant failed, because
its images are then not known. `index_message` names these builds too.

**One build or several builds.** A project of one build also gets the
fields of that build at the top level: `status`, `reindex_state`,
`reindex_needed`, `reindex_reasons`, `stale`, `indexed_at`,
`first_indexed_at`, `symbol_count`, `file_count`, `reference_count`,
`modified_files_count`, `header_affected_tus`, `parse_errors`,
`manifest_verification`, `analysis`, and `description`. A project of several builds gets
`status`, `reindex_needed`, `reindex_reasons`, and `stale` of the project
at the top level, and no `reindex_state`. It gets no sums, because a file
that two images compile is in the index of each. The counts of each build
are in `builds`. `reference_count`, `analysis`, `description`, and
`first_indexed_at` of one build are in `get_build_info`.

**`status` field (use for decision-making):**

| Status | Meaning | What to do |
|--------|---------|------------|
| ``"ready"`` | Fully up to date, no issues | Continue normally |
| ``"reindexing"`` | Background reindex in progress or scheduled, or the next index run builds a new source file without a command | Queries work — read `reindex_state` of the build before you continue |
| ``"reindex_needed"`` | A structural cause — see `reindex_reasons` below | Queries still work, but read `reindex_reasons` for the command |
| ``"no_index"`` | Initialized, but `index.db` does not exist | Run ``fw-context index`` |
| ``"not_initialized"`` | ``fw-context init`` was not run, or the directory is the home directory, which is no project | Run ``fw-context init`` in the project. For the home directory, name a project (`index_message` tells which case it is) |
| ``"config_error"`` | A config file cannot be read, is not UTF-8 or not valid TOML, a section is not a table, a key that selects the data or where data goes has a value of the wrong type, or a URL is not valid. `config_file` names it | Tell the operator the file and the problem. Do not run ``fw-context init`` or ``fw-context index``: they cannot repair the file. When the message names ``fw-context doctor --fix --only config``, that command removes each value that cannot be used. Run it, or correct the file, only with the approval of the operator |

A project of several builds gets the worst status of its builds:
`"reindex_needed"`, then `"reindexing"`, then `"ready"`.

A failure sets no `status`. On a database that holds no build config,
the result is a dict that holds only `error`. Read that key first. A
database that fw-context cannot read (damage, no access) makes the call
fail with the error of SQLite. The message of the check `db-integrity`
of [`check_dependencies`](#check_dependencies) tells if it is damaged.

`"reindex_needed"` outranks `"reindexing"`: the answers of this moment
come from the last finished run. When the `reindex_state` of a build is
`"reindexing"` or `"pending"`, `index_message` starts with the advice to
wait for the index run that is running or scheduled, instead of naming a
command.

**`reindex_reasons`** names each cause of `"reindex_needed"`:

- The last index run failed. The reason is the text that this run wrote,
  and it names the command that repairs the cause. A build that did not
  fail does not have this reason.
- The build is not there, for example after you removed the build
  output. The reason names the command: `fw-context index --build`, or,
  when fw-context cannot run the build of the project, a build outside of
  fw-context and then `fw-context index`.
- Schema mismatch (`schema_mismatch: <index> != <this version>`): another
  version of fw-context wrote the index. The schema version is a hash
  without a direction, thus the reason does not tell older from newer. The
  reason names the command.
- An index that an older version wrote, and that lacks the columns of this
  version (`schema_mismatch: an older version wrote this index; it lacks
  the columns …`). No tool reads a build of such an index. The status
  tools give this reason with the action: wait for an index run that is
  in progress or scheduled, else run `fw-context index`. When the last
  run failed before it could add the columns, the text of that failure
  comes first, with its repair, and `reindex_state` is `"failed"`.
  `list_projects` gives the fact as the `error` of that database.
  `reindex_file` gives the same text as its `error`. Each query gives the
  fact as its `error`, and names `get_project_status` for the action.
  When the daemon starts, it starts the index run that adds the columns.
- Older row format (`row_format_mismatch: <old> != <new> — <effect>`).
  The stored text has an older meaning. For example, an index written
  before `fw-context-rows/1` keeps every inactive `#if` branch, thus
  answers can hold dead code. The reason names the command.
- compile_commands.json changed after the last index run. Or it does not
  exist, and the check of the build above does not cover it, for example
  the file of a build variant. The reason names the command.
- The post-processing of an index run is not complete (`the
  post-processing of an index run is not complete (macro values)`). An
  index run stopped, its step of the macro values failed, or
  `reindex_file` stored rows. The macro values of those rows are not in
  the index, and an index run writes them. The reason names the command,
  and the daemon starts that run when it starts.
- The preprocessor gave no macro values for some units (`the
  preprocessor gave no macro values for N unit(s) (<unit>: <error>; …)`),
  for example a header that the build did not make, or no clang. The
  macro rows of the files of those units say `no_answer`. An index run
  alone does not repair it: repair the cause, then run `fw-context index`,
  which asks the units again. The daemon does not start a run for this
  reason.
- A source file on disk is missing from compile_commands.json, and
  fw-context will not build it by itself. The reason says why, and it
  names the command.
- The tree has another checkout than the index (`checkout changed:
  indexed at '<old>', now at '<new>'`). A checkout is a branch, or a
  detached HEAD at a commit. The reason names a detached HEAD as
  `commit <sha>`, also when a tag names that commit.

A missing source file, a missing compile_commands.json and a changed
checkout need a build, because only a build regenerates
compile_commands.json. The reason names the build:

- `fw-context index --build` for a build that fw-context can run.
- For a database that `[index] compile_commands` names: make that file
  again, then run `fw-context index`. fw-context does not build it.
- For a build that fw-context cannot run (a build in an IDE, or a build
  system that fw-context does not know): build the project outside of
  fw-context, then run `fw-context index`.

A new source file that fw-context builds in the background needs only
the next index run. A schema mismatch, an older row format, and a
changed compile_commands.json need `fw-context index`. Read the reason
text: it names the command. The `index_state` of a query names the same
action (`autobuild.build_advice`).

When an index run is in progress or scheduled, some reasons tell you to
wait for that run: a missing build, a missing source file that
fw-context does not build by itself, a changed or missing
compile_commands.json, a schema mismatch, an older row format, and a
changed checkout. This is also true for a database that
`[index] compile_commands` names: you can make the file again during the
run, and run `fw-context index` after it. The command of
such a reason is often the command that runs. For example, a run with
`--build` removes the database of the build before the build writes it
again. The reason still names the command, for the case that the reason
stays after the run.

On a project of several builds, a reason that every build gives comes one
time, without a label, for example an old schema or a failed build. Each
other reason starts with the label of its build:

- `build <variant>/<image>: <reason>` for a build with the two names.
- `build <image>: <reason>` for a build without a variant name.
- `build <variant>: <reason>` for a build without an image name.
- `build (no name): <reason>` for a build without the two names.

The `reasons` of each entry in `builds` hold the reasons of that build.
fw-context reads the marker of the last index run and finds the new
source files one time for the project. For the two, it uses the build
that `fw-context index` checks. fw-context reads HEAD of the tree one
time, and compares it with the HEAD that each build recorded:

- fw-context compares the commit of a detached HEAD, not a tag. Two
  tags of one commit are one checkout. A branch and a detached HEAD at
  the commit of that branch are two checkouts.
- A commit on a branch does not change the checkout.
- `git commit`, also with `--amend`, on a detached HEAD does not change
  the checkout when the reflog of HEAD shows only such commits after the
  recorded HEAD. Each other move of a detached HEAD changes the
  checkout, for example `git cherry-pick`, `git merge` or `git revert`.
- During a rebase of a branch, the checkout is the branch that the
  rebase updates. A rebase of a detached HEAD changes the checkout.
- A run that does not build keeps the recorded HEAD of a build that
  fw-context makes. Thus the reason stays until a run builds again.
- An index of an older version recorded no HEAD. Then fw-context
  compares the branch in the description of the build, and does not
  compare a detached HEAD.

One reason does not set `"reindex_needed"`: a new source file that is
missing from compile_commands.json, when fw-context will build it by
itself. That reason is in `reindex_reasons` while `reindex_needed` is
`false` and `status` is `"reindexing"`.

**`client_restart_required`.** This server process does not run the code
that it must run. Two causes set the field:

- The index holds a NEWER row format than this server process reads.
- The operator installed a different fw-context after the LLM client
  started this server process. This cause needs no index, thus it shows
  also with `status` `"not_initialized"`, `"no_index"` and
  `"config_error"`.

The result then holds `client_restart_required: true` and
`client_restart_reason`, which names each cause that applies, and
`index_message` opens with it. `status` does not change, and every query
keeps working. Do NOT reindex: the indexer writes the same new format
again. Tell the user to restart the LLM client (Claude Code, opencode, or
the client in use). The MCP server is a child process of that client.

**`update_notice`.** PyPI has a newer fw-context than the installed one.
The field is not a status. Tell the user one time, and do not upgrade
fw-context yourself: the user knows the tool that installed it. The
server asks PyPI in a background thread at server start. After a request
that succeeded, it asks again only after 24 hours. A request that failed
writes nothing, thus the next server start tries again. The tool reads
only the stored answer, thus it never waits for the network. An editable install gets no `update_notice`. To stop the
check, see [`[updates]`](configuration.md#updates--release-check).

<a id="watch_warning"></a>**`watch_warning`.** A watch of the fw-context daemon does not work: the
watch of the source files, or the watch of the git directory. A change of
the project, or a checkout, then starts no index run, and the index can
become old. The field is not a status. Each answer of a tool carries it
while the problem lasts, and the `index_message` of `get_project_status`
names it too. Give the text to
the user one time: it gives the cause and the repair. Do not run an index
after each answer. On Linux the usual cause is the inotify watch limit of
the user (see [File watcher and processes](platforms.md#file-watcher-and-processes)).
`fw-context watch status` shows the same text in its line `Watch:`.

**`config_warnings`.** A list, one line for each value of a config file
that fw-context did not use: `<file>: <problem>`. The value of a lower
file, or the default of the key, applies, and every tool keeps working.
The field is not a status. Tell the user each line. With the approval of
the user, `fw-context doctor --fix --only config` removes the values. See
[A config file that fw-context cannot use](configuration.md#a-config-file-that-fw-context-cannot-use).

<a id="setup_issues"></a>**`setup_issues`.** A list, one item for each part of the setup of
fw-context that is not complete. The field is not a status, and it can come
with each status, also with `"not_initialized"` and `"config_error"`. The
tools work. Each item has these keys:

| Key | Content |
|---|---|
| `id` | The kind of the item (see the table below). |
| `scope` | `"global"`: the setup of the machine. `"project"`: the files of this project. |
| `message` | The problem, and what the operator must decide. Tell the operator each message. |
| `command` | The command that repairs the item. An item that needs an edit by hand has no command. Run a command only with the approval of the operator. |
| `choices` | Only with `<id>` in the command: the valid IDs, each with its name. Ask the operator which ones apply. |
| `docs` | The link to the procedure in this documentation, for the installed version. |

| `id` | Problem | Command |
|---|---|---|
| `ai-tools-not-selected` | No AI tool is selected for this machine, thus `fw-context init` writes no file of an AI tool. | `fw-context ai-tools enable <id>` |
| `ai-tools-client-not-selected` | The AI tool that asks is not a selected tool. A tool that a config file disables gives no item. | `fw-context ai-tools enable <id of the tool>` |
| `ai-tools-instructions` | An instruction file of a selected tool is not in the project, or it holds the instructions of a different version. | `fw-context init`. No command when the file holds fw-context text without the markers. |
| `config-values` | A config file holds values that fw-context does not use, or cannot use. One item for each file. | `fw-context doctor --fix --only config`, when the fix can remove a value |
| `config-error` | A config file cannot be read, or it is not valid TOML. | None |

The server reads the name of the AI tool from the MCP `initialize` request
(`clientInfo.name`). The names of Claude Code, OpenCode and Codex are known.
For a different client, the command of `ai-tools-not-selected` keeps `<id>`.

The items come from checks that read files only. The checks that ask a
server or read the database are in
[`check_dependencies`](#check_dependencies).

`modified_files_count` counts the files whose content no longer matches
the index. Both modes count it. `fast` controls only the header check:
`fast=true` (the default) reuses the cached manifest hashes, and
`fast=false` recomputes them, which is much slower.
`header_affected_tus` reports how many source files have stale header
dependencies. A file that `compile_commands.json` lists more than once
counts once. This count is non-zero when headers changed since the
last index with `manifest_verification: "full"` or `"partial"`. The count
checks each unit of the manifest. It also holds each unit that the next
index run must parse again (`needs_reparse`). An index run or a
`reindex_file` call marks such a unit: a unit whose parse or store failed
(it keeps the rows of its last parse, thus the index is not current until
a parse succeeds, also when a parse with the same input fails again), a
unit that includes a header that another unit parsed again, and a unit of
a changed place of a C++ type. The count also holds a unit whose last
parse did not find a header, when that header is there now. This count does not hold a change of
`compile_commands.json` or a new source file: `reindex_reasons` names
them.

`parse_errors` counts the translation units whose last parse gave an
error: `units`, `errors` (the sum of the errors), `fatal_units`, and
`first`. `first` lists at most 3 units, the fatal ones first, each as
`{file, error, fatal}`. `error` holds the first error, and also its file
name and line when the diagnostic has a location. After a fatal error the compiler stops, thus symbols and
calls of that unit can be missing. `index_message` then gives a warning.
A reindex gives the same result until the flags or the headers of the
unit are repaired. When a missing header is there again, the next index
run parses the unit. A non-fatal error leaves the parse complete. A unit that libclang did not load is not in the
counts, and the index log names it (`skip TU`). A file that `compile_commands.json` lists more than once
counts once, with the values of the listing that the last run parsed.
`parse_errors` is `null` for an index of an older row format, because its
run did not record the errors.

`manifest_verification` is `"full"` when `manifest.json` is available. In
that case, fw-context tracks header staleness with SHA-256 hashes that
fw-context collects during indexing. The two other values:

- `"partial"`: the last index run wrote `manifest.json`, but its
  embeddings are not complete: the embedding model was not reachable (for
  example Ollama does not run), batches of the model failed, or the write
  of the vectors failed. The
  symbols, the references and the header tracking are complete, thus the
  build is current, and no query answer carries a state for it. Only
  `semantic_search` and `smart_search` can miss symbols. The `_warning`
  of the status tools asks you to tell the user, and names the repair:
  `fw-context doctor --fix`, which does a check of each dependency and
  installs a missing embedding model, and then `fw-context index`.
  `fw-context doctor --fix` also installs the other missing dependencies,
  for example the chat model. `fw-context index` does not install the
  model, because `auto_pull` of an LLM profile is `false` by default. `fw-context index` prints the cause in its log. A failed full-text index is not
  `"partial"`: it stops the run, and the marker of the failed run names
  the error.
- `"none"`: no manifest exists.

For `"none"`, the build is not current: fw-context cannot find a changed
header in the index, and the result holds a `_warning`:

- While an index run is in progress or scheduled, the `_warning` tells
  you to wait for it.
- When no index run is in progress or scheduled, and `reindex_needed`
  is `false`, it tells you to ask the user to run `fw-context index`.
  That run writes the index again with full header tracking.
- When `reindex_needed` is `true`, the `_warning` tells you to give the
  user the command that `reindex_reasons` names. Each reason names its
  command, and some need more than a plain run, for example a build or a
  repair. The run of that command also writes full header tracking.

`analysis` splits LLM-analysis coverage by project vs vendor symbols so
the reader can tell intentionally-skipped vendor symbols apart from
project symbols that still need analysis:

- `model` — the model of the analysis, or `null`. The field names one
  model, also when the index run used more than one.
- `project.analyzed` / `project.total` — project definition symbols.
- `vendor.analyzed` / `vendor.total` — vendor/SDK definition symbols.
- `project.skipped` / `vendor.skipped` — symbols that the pipeline tried
  and did not analyze. fw-context stores a `skip:` sentinel for each of
  these symbols. A later analysis tries the symbol again when the cause
  is gone:
  - `skip:toolarge` — the body is larger than the model context. The
    symbol goes to the model again when the context of the model is
    larger than the context in the sentinel.
  - `skip:unparseable` — the model gave an unparseable answer. Each
    analysis run (`fw-context index`, `fw-context analyze`, and
    `reindex_file`) tries the symbol again.
  - `skip:nobody` — fw-context cannot read the body. The symbol goes to
    the model again when fw-context can read the body.
- `analyze_vendor` — whether vendor analysis was enabled at index time.
- `complete` — `true` when the pipeline has no more work: every project
  symbol is analyzed or skipped (and, when `analyze_vendor` is true, every
  vendor symbol too).

`index_message` also gives the analysis coverage, split into project and
vendor symbols. An unanalyzed symbol is not a reindex reason. When the
config asks for the analysis (`[llm] enabled` and `analyze_symbols`) and
symbols wait for it, `index_message` says how many, and names
`fw-context index`: each index run analyzes the symbols that wait, and
an analyzed symbol does not go to the model again. Run it only with the
approval of the user, because the LLM can need hours. The analysis needs
a running LLM: when the number does not go down after the run, call
`check_ollama`. During an index run, or when another action of the
message needs an index run (a reindex reason, a degraded index), the
message says that the run does the analysis. When the config turns the
analysis off, or a newer row format needs a restart of the client, the
message gives no advice. The vendor symbols count when `[llm]
analyze_vendor` of the config is true, as for the run.

A project of several builds gives no `analysis` field and no coverage in
`index_message`. When symbols wait for the analysis, its `index_message`
names each build with its number, for example `Symbols wait for the LLM
analysis in 2 of 7 builds (board-a/app: 6, board-a/mcuboot: 2)`, and
the same action. The message gives no sum, because a file that two
builds compile is in the index of each build.

`index_message` also names the definitions that have no embedding, when
the config asks for embeddings (`[llm] enabled` and `[index]
index_embeddings`) and an embedding step wrote to the build before. The
search by meaning (`semantic_search`, `smart_search`) does not find these
definitions. A re-parse with `reindex_file(with_analysis=False)`
leaves them, and the stamp of the last index run does not show it. A
definition also counts here when its vector is not in the table of the
search, for example after a different build changed to a model with another
dimension. When the vector is from the model of the config, the next index
run copies it and embeds no text again. The action is `fw-context index`, and the run in progress, or the run of a
reason, does the embeddings too. A project of several builds names each
build with its number, as for the analysis. A build with the stamp
`partial` gets no such text: its `_warning` names the repair.

When `analyze_vendor` is `false`, vendor symbols are skipped by design —
a large unanalyzed vendor count is normal, not a defect.

`indexed_at` and `first_indexed_at` are UTC, in `"YYYY-MM-DD HH:MM:SS"`
format. File modification times are local time. Do not compare the two
directly. In UTC+2, a file that fw-context indexed correctly looks 2 hours
newer than `indexed_at`. To find modified files, use `modified_files_count`.

For a project that is not initialized, the result holds only `status`,
`project_root`, and `index_message`. When no index exists, the result
also holds `project_id`. For `"config_error"`, it also holds
`config_file`. The two version fields (`client_restart_*` for an
upgrade, and `update_notice`) can come with each result.
[`config_warnings`](#get_project_status) can come with each result that
has a status other than `"config_error"`. [`setup_issues`](#setup_issues)
can come with each result that has a status.

#### `get_build_info`

Give the detail of one build: its identity, its health, its memory map,
and its defines.

```
Input:  {"project_root?": "/path/to/project", "variant?": "nrf52840-dev", "image?": "app", "fast?": true}
Output: {"variant": "nrf52840-dev", "image": "app", "board": "nrf52840dk/nrf52840",
         "config_hash": "a1b2…", "project_id": "c3d4…", "project_root": "/path/to/project",
         "build_system": "zephyr", "compile_commands": "/path/.fw-context/build/nrf52840-dev/out/app/compile_commands.json",
         "indexed_at": "2026-06-05 09:35:18", "first_indexed_at": "2026-06-01 11:02:44",
         "symbol_count": 12430, "file_count": 1502,
         "reference_count": 8900, "modified_files_count": 0,
         "header_affected_tus": 0,
         "parse_errors": {"units": 0, "errors": 0, "fatal_units": 0, "first": []},
         "manifest_verification": "full",
         "analysis": {"model": "qwen2.5-coder:14b", "models": {"qwen2.5-coder:14b": 8450},
                      "analyze_vendor": false,
                      "project": {"analyzed": 8450, "skipped": 6, "total": 8570},
                      "vendor": {"analyzed": 0, "skipped": 0, "total": 42330},
                      "complete": false},
         "description": "branch: main",
         "vendor_paths": [], "project_paths": [], "effective_vendor_patterns": ["zephyr/%", …],
         "status": "ready", "reindex_state": null, "reindex_needed": false, "reindex_reasons": [], "stale": false,
         "index_message": "Index is fully up to date (12430 symbols) | LLM analysis: project 8450/8570 (vendor skipped — analyze_vendor=false)",
         "entry_point": "__start",
         "memory": [{"name": "FLASH", "attributes": "rx", "origin": "0x0", "length": "0x100000",
                     "origin_value": 0, "length_value": 1048576,
                     "file_path": "build/zephyr/linker.cmd", "line": 12}, …],
         "defines": {"__ZEPHYR__": "1", …}, "defines_varying": 4,
         "bg_reindex_running": false, "vec_available": true}
```

**Read-only, with the same two exceptions as `get_project_status`.** When
the tool finds a build there again after the last index run said that it
is not there, it removes that marker. It also removes a `reindex.pid` or a
`reindex.pending` of a process that no longer runs. The tool takes the selector of the query
tools. On a project of more than one build, give the arguments of one
build, as the error lists them: `variant`, `image`, or the two.
`get_project_status` lists the names of each build in `builds`. Without
them, the result is an `error` that lists the builds (see
[A project of several builds](#mcp-tools)). A project of one build needs
no selector.

The health fields (`status`, `reindex_state`, `reindex_needed`, `reindex_reasons`,
`index_message`, `modified_files_count`, and the others) have the meaning
that [`get_project_status`](#get_project_status) gives them, for this
build only. When the index of this build holds a NEWER row format than
this server process reads, the result also holds
`client_restart_required` and `client_restart_reason`, as in
`get_project_status`. `update_notice`, and a restart after an upgrade of
fw-context, are only in `get_project_status`. A refusal of the selector, or an
index with no build config, gives a dict that holds only `error`. A
database that fw-context cannot read makes the call fail, as in
`get_project_status`. A project that is not initialized, that has no
index, or whose config file cannot be used gets the answer of
`get_project_status` without the version fields: only `status`,
`project_root`, `index_message`, and, when no index exists,
`project_id`, or for `"config_error"`, `config_file`. `config_warnings`
and `setup_issues` come as in `get_project_status`.

`config_hash` identifies the build in the index. `compile_commands` is
the `compile_commands.json` that the index run read for this build.

`effective_vendor_patterns` holds the SQL LIKE patterns that this build
really used to mark vendor code. `vendor_paths` and `project_paths` hold
what the config asks for. The list is empty when the manifest cannot be
read.

**Build facts.** `entry_point` is the `ENTRY()` of the linker script of
the build. `memory` lists the `MEMORY` regions of that script:
`{name, attributes, origin, length, origin_value, length_value,
file_path, line}`. `origin` and `length` are the expression that the
script writes. `origin_value` and `length_value` are numbers, or `null`
for an expression that names a symbol. A name that the link command
defines with `--defsym` counts as a number. The end of a region is
`origin_value + length_value`. An empty value means "not recorded", never
"no memory". A build system such as Keil or IAR records no linker script.
A PlatformIO project records its link only in `fw-context index --build`,
thus an empty value there means that no build recorded the link yet.
`defines` holds the `-D` flags that every translation unit of the build
carries with one value. `defines_varying` counts the names that are left
out because they are not on every unit or have different values. Thus a
name that is not in `defines` is not defined, or is not defined in every
unit. To get the memory map of each build, call `get_build_info` one time
for each build.

#### `check_dependencies`

Run the dependency audit of the installation. Read-only, and it creates
no file. Returns one entry for each check.

```
Input:  {"project_root?": "/path/to/project"}
Output: [{"name": "libclang-so", "status": "missing", "critical": true,
          "message": "…",
          "action": {"message": "libclang shared library not found.",
                     "command": "pip install --force-reinstall 'libclang-ng==22.1.4.2'"}}, …]
```

Call it when `get_project_status` or another tool reports a problem of
the installation, or before the first `fw-context init`. It is not a call
for each session, because it runs every check of the installation.

Each entry holds `name`, `status`, `critical`, and `message`. An entry
that has a repair also holds `action`: a `message` for a human, and the
shell `command` that repairs it. Give both to the user without
interpretation. A `fw-context doctor` command holds `--project <root>`:
the shell of the user can be in a different directory. A `status` of `"skipped"` means that a prerequisite is
missing. For example, the audit skips `libclang-so` when
`libclang-python` is absent. A skipped check is not a failure.

In a project that is not initialized, only the checks of the installation
run: `pysqlite3`, `sqlite-ext`, `sqlite-vec`, `libclang-python`,
`libclang-so`, `clang-resource`, `clang`, `watchfiles` and `tomli-w`. The checks
`gpu-tools`, `ollama`, `chat-model`, `embed-model`, `llm-recommend`,
`db-integrity`, and `disk-space` read the config. When fw-context cannot
use a config file, the `config` check gives the error, and these checks
give `skipped`. The other checks still run. This tool is the MCP wrapper
for `fw-context doctor` without `--fix`, and it repairs nothing.

#### `reindex_file`

Re-index a single file after editing.

```
Input:  {"file_path": "/abs/path/to/src/main.c", "project_root?": "/path/to/project",
         "variant?": "a", "image?": "app", "with_analysis?": true}
Output (no selector, the builds a, b and c, and c does not compile the file):
        {"file": "/abs/path/to/src/main.c", "translation_units": 2,
         "symbols_updated": 56, "elapsed_s": 5.1,
         "builds": [{"variant": "a", "image": "", "translation_units": 1,
                     "symbols_updated": 28, "elapsed_s": 2.5},
                    {"variant": "b", "image": "", "translation_units": 1,
                     "symbols_updated": 28, "elapsed_s": 2.4}],
         "builds_without_file": ["c"]}
```

Without `variant` and `image`, the tool re-parses the file in each build
of the project that compiles it. An edit changes the file on disk for each
build of the tree, thus each build must read it again. `builds` holds the
result of each build that compiles the file, and `builds_without_file`
names the builds that do not. With the arguments of one build, as
`get_project_status` lists them, the tool re-parses only that build. A
selector that names no build gets the `error` of each query tool: the
list of the builds, or, for a variant that the config declares and the
index does not hold, the command that indexes it.

The tool holds the index lock of the project, as `fw-context index` does.
It stops a background index run, and the daemon runs it again after the
tool. When a manual `fw-context index` run holds the index, the tool does
nothing: `error` names the run, and `index_state: "reindexing"` tells the
LLM to wait for it. When `fw-context analyze` holds the index, the tool
does nothing either, and the LLM does not wait: an analysis does not
change the index of the code. The index of the file stays old until an
index run reads it. When a different holder has the index, the tool does
nothing too. This holder is another tool of this server (`reset_index`,
`reindex_file`), or a command such as `fw-context db delete`,
`fw-context db cleanup`, or `fw-context cleanup`. The `error` then ends
with `Call again`, and the answer holds no `index_state`.

When one build compiles the file, the top level holds the full result of
that build, as before. When several builds do, the top level holds:

- The sums of the builds that did not fail, and `elapsed_s` of the whole
  call.
- `skipped_count`, the sum of the units that did not parse.
- `warning` only when each of those builds has it.
- `failed_builds`, the label of each build whose entry holds `error`.

The top level holds `error` only when no build compiles the file, or the
update failed in each build that it tried. In the second case it also
holds `failed_builds`, and, when each build gives the same `action`, that
`action`.

Optional keys of a result are present only when they apply. They are
absent otherwise, never `null`:

- `skipped_tus` and `skipped_count` — translation units that failed to
  parse.
- `warning` — a header went through one translation unit.
- `analysis_updated` and `embeddings_updated` — counts for the whole
  build, not only for this file.
- `analysis_warning`, `slot_edges_warning`, `pagerank_warning`,
  `embedding_warning` — a phase failed. `analysis_warning` also tells an
  LLM analysis that is not complete: a symbol that the model did not
  answer for, or an API model whose context is not known (see
  [The context of an API model](configuration.md#the-context-of-an-api-model)).

A file that is gone from disk but is still in the index has its records
removed in each build that holds it. The result is then `{"file": …,
"symbols_removed": 28, "action": "deleted", "builds": [{"variant": …,
"image": …, "symbols_removed": 28, "action": "deleted"}]}`. For a deleted
file, `builds_without_file` names the builds that do not hold it. On
failure, the dict holds `error`, and can also hold `skipped_tus` or
`action`.

When reference indexing is on (`[index] index_refs`), the tool resolves
the indirect calls again, and rebuilds the PageRank scores and the hotspot
cache of each build that it re-parses. The re-parse writes the method
override relationships of the file. It does this with and without
`with_analysis`. When `with_analysis=True` (the default) and the LLM is on
(`[llm] enabled`), it also regenerates the LLM symbol analysis and the
embeddings of the symbols that the re-parse inserted, also the symbols of
the headers that the unit includes. The analysis also needs `[llm]
analyze_symbols`. The two need a model, thus this is slower. Set
`with_analysis=False` for a fast update. The symbols then wait for the
analysis and the embeddings, and `get_project_status` names them with
`fw-context index` as the action. The background reindex does not use
this tool: the daemon starts `fw-context index --background`.

The call runs in a thread of the server and sends a notice each 5 s. It
holds the lock of the query tools: another query waits 5 s, then gets
"server busy". After 300 s the call returns an `error`, and a part of the
work can continue or fail. Call `get_project_status` for the state of
each build, and repeat the call for a build that is not current. The
answer holds no `index_state`. This tool requires an existing index.

**Limitation:** A source file must appear in `compile_commands.json`.
compile_commands.json lists no headers, thus fw-context re-parses a header
through ONE translation unit in each build. This unit is the owner of the
header in the index (`header_owners`): the unit that wrote the rows of the
header in the last index run. Only for a header without an owner does
fw-context use the manifest: the unit that includes the header and comes
first in the order of the index run, a C++ unit before a C unit, then the
lowest path in sort order. A re-parse of a header always holds a
`warning` ("Header re-indexed via one TU…"). Other units can include the header
with other `#define` values and still hold stale symbols. Run a full
`fw-context index` for full accuracy. A file that no unit builds or
includes gives an `error`.

Each re-parse writes only the files that the parsed unit owns, as an index
run does. When a header that the unit includes changed on disk and a
different unit owns that header, the tool also re-parses that owner. Thus
the changed header gets its new rows.

#### `reset_index`

Delete the index. Always run a dry run first, then pass `confirm: true`.

The tool holds the index lock of the project, as `fw-context index` does.
It stops a background index run, and the daemon runs it again after the
tool. When a manual `fw-context index` run holds the index, the tool does
nothing: `error` names the run, and `index_state: "reindexing"` tells the
LLM to wait for it. When `fw-context analyze` holds the index, the tool
does nothing either: call it again after the analysis. When a different
holder has the index (another tool of this server, or a command such as
`fw-context db delete`, `fw-context db cleanup`, or `fw-context cleanup`),
the tool does nothing too. The `error` then ends with `Call again`, and
the answer holds no `index_state`.

```
Input:  {"project_root?": "/path/to/project", "confirm": false}     → {"action": "dry_run", "build_count": 2, "symbol_count": 8586, …}
Input:  {"project_root?": "/path/to/project", "confirm": true}      → {"action": "deleted", "message": "…"}
```

The dry run gives the counts of the whole database, because the reset
deletes all of it. `build_count` counts the completed builds of the
project, as `get_project_status` lists them. `symbol_count` counts every
symbol row in the database: also the rows of a build that an index run
writes now, and the rows of an older build that an interrupted run left.
`indexed_at` is the time of the newest build. The three fields are
present only when fw-context can read a build config. A `warning` key
means that the database is corrupt: the integrity check or a read of the
database failed, thus fw-context counts nothing and the three fields are
absent. The reset can delete a corrupt database.

The delete removes the database with its `-wal`, `-shm`, and `-journal`
files. It also removes the automatic-build markers `build_problem.json` and
`excluded_sources.json` next to the database, because they describe the
index that is gone. It also removes the `force_llm.json` marker of an
interrupted `--force-llm` command, because the analyses of that command
were in the deleted index.

#### `list_projects`

List all indexed firmware projects.

```
Input:  {"project_root?": "/path/to/project"}
Output: [{"project_id": "a1b2…", "name": "my-zephyr-app", "root_path": "/path",
          "build_system": "zephyr", "symbol_count": 12430, "file_count": 1502,
          "indexed_at": "2026-06-05 09:35:18", "description": "branch: main",
          "first_indexed_at": "2026-06-01 11:02:44",
          "schema_version": 84935291, "current_schema": 84935291,
          "reindex_needed": false, "status": "ready", "db": "…",
          "build_count": 1,
          "analysis": {"project": {"analyzed": 8450, "skipped": 6, "total": 8570},
                       "vendor": {"analyzed": 0, "skipped": 0, "total": 42330}}}, …]
```

Use this tool to find another project. Call `get_project_status` for the
builds and the health of one project.

`indexed_at` and `first_indexed_at` are UTC, in `"YYYY-MM-DD HH:MM:SS"`
format. `indexed_at` is the time of the newest build. `build_count` counts
the builds of the project, one for each `(variant, image)` pair.

A project of several builds gets no counts here: `symbol_count`,
`file_count`, `description`, and `analysis` are `null`. A file that two
images compile is in the index of each, thus a sum counts shared code one
time for each build. `get_project_status` gives the counts of each build.

`analysis` holds the `project` and `vendor` counts only, and is `null`
when the project has no indexed build. For the `model`, `analyze_vendor`,
and `complete` fields, call `get_build_info` for that build.

`reindex_needed` is `true`, and `status` is `"reindex_needed"`, when one of
these is true:

- The schema of the database is different from the schema of this
  version.
- The `compile_commands.json` of a build changed after the index, or it is
  missing.
- A build of the project holds rows of an older row format.

The two build checks read the newest build of each `(variant, image)`, as
`get_project_status` does, because the builds of one project are not
always indexed together.

A newer row format does not set it. In that case, this process is the old
reader, and `get_project_status` asks for a restart of the LLM client.

When no project has an index, the result is one entry with an `info` key.
When fw-context cannot read a database, the result holds one entry with `db`
and `error` keys for that file.

#### `get_project_info`

Look up project metadata from the global project registry.

```
Input:  {"project_id": "a1b2c3d4…"}
Output: {"project_id": "a1b2c3d4…", "name": "my-zephyr-app",
         "project_type": "zephyr", "root_path": "/path/to/project",
         "created_at": "2026-06-01T12:00:00", "updated_at": "2026-06-05T09:35:18"}
```

Looks up the global project registry at `~/.fw-context/projects.db`. Use
this tool to identify a project from its UUID4: find out which build
system the project uses, the project's name, and when fw-context last
indexed the project. Returns an error when the registry does not have the
`project_id`.

#### `check_ollama`

Verify Ollama availability. Call before `smart_search`, `semantic_search`,
or when `explain_symbol` needs on-demand analysis (no pre-computed analysis
available).

```
Input:  {"project_root?": "/path/to/project"}
Output: {"status": "ok", "ollama_running": true, "ollama_enabled": true,
         "configured_model": "qwen2.5-coder:14b", "num_ctx": 16384,
         "installed_models": ["qwen2.5-coder:14b", "mxbai-embed-large:latest"],
         "chat_api": {"configured": false, "model": "qwen2.5-coder:14b"}, …}
```

Returns `status: "disabled"` when `[llm] enabled = false`. In that case,
this tool needs no Ollama.

`chat_api` says whether the chat goes to a server that is not the Ollama
server of the embeddings, and which model it names. This is true for each
profile that is not an Ollama profile (`openai_compatible`, `openrouter`,
`deepseek`, and `chatgpt`), and for an Ollama profile on a different
server. When it is configured, `chat_api` also holds `endpoint` and
`format`, and a `compliance_warning` for a host that is not local.

`check_ollama` looks for the chat model on the Ollama server of the chat
calls: the `url` of the selected profile, when it is an Ollama profile.
When the selected profile is an `openai_compatible` profile, that API
runs the chat model, and an Ollama server does not have to hold it. When
the Ollama server of the embeddings does not answer, `check_ollama` does
not look for the chat model; `fw-context doctor` does.

`status: "model_missing"` has a `message` that names the command for each
missing model. The command sets `OLLAMA_HOST` to the server of the check,
in the syntax of PowerShell on Windows and of a POSIX shell on other
systems. `status: "error"` also means that the Ollama server of the chat
profile gives no model list.

`version_problem` is there when the Ollama server of `ollama_url` answers
and is older than the oldest version of one of its uses: 0.40.15 when it
runs the embeddings, 0.30.1 when it runs the chat model. An index run does
not do the use that it names until you update Ollama (see
[Install Ollama](installation.md#install-ollama)). When `chat_api_format`
is not valid, the chat use of the server is not known, and
`version_problem` says that the version check did not run.

`embedding_backend` is `"ollama"` for an Ollama embedding model, and
`"local"` for a sentence-transformers or `ft://` model. For an API profile
of the embeddings, it is the provider of that profile: `"openrouter"` or
`"openai_compatible"`. When that API is not on this machine, the result
also holds `embedding_compliance_warning`: the source code and each search
query go to that host. A local model and an API model need
no Ollama: each counts as installed, and with chat on an external API the
status is `"ok"` even when Ollama does not run. `"embedding_unavailable"`
thus means an Ollama embedding model and an Ollama that fw-context cannot
use. `"not_configured"` and `"embedding_unavailable"` come when Ollama does
not run, and also when the `url` of the Ollama profile names a server
that is not Ollama, for example a proxy that gives its own page or an
HTTP error. `message` names the cause and the repair.

Note: `explain_symbol`, with pre-computed analysis (the default), returns
instantly, and does not require Ollama at query time. `num_ctx` is the
value of the selected Ollama profile, 16384 by default, to allow full
function bodies during analysis generation.

#### `configure_llm`

Select the LLM profile and the embedding model of the project. The tool
writes `[llm] profile` and `[llm] embed_model` to `.fw-context/local.toml`
(gitignored). This tool writes nothing else. After writing, it tests the
configuration with a simple API call.

```
Input:  {"project_root?": "/path/to/project", "profile?": "deepseek",
         "embed_model?": "qwen3-embedding:0.6b"}
Output: {"status": "ok", "profile": "deepseek", "provider": "deepseek",
         "model": "deepseek-flash", "context": 131072, "test_latency_s": 1.2, …}
```

`profile` must name a profile of the global config
(`[llm.profiles.<name>]` in `~/.fw-context/config.toml`). An unknown name
returns `status: "error"`, and the message lists the profiles. An Ollama
profile that is not the Ollama profile of this machine also returns
`status: "error"` (see
[One Ollama profile for each machine](configuration.md#one-ollama-profile-for-each-machine)).
The tool takes no URL, no API key and no model. An API key must not pass through
the conversation of the LLM client, and a tool call must not send the
source code to a host that it selects. The operator adds a profile with
`fw-context init` (see [`fw-context init`](#fw-context-init)), with
`fw-context llm setup`, or with a text editor.

When the chat or the embeddings go to a host that is not this machine,
the result holds a `compliance_warning`: the source code goes to that
host. This includes a cloud model of Ollama, which runs on a remote host
behind a local Ollama server. The warning names the chat, the
embeddings, or the two, and each host. Make sure that this agrees with
your data security policy.

For an API profile (`deepseek`, `openrouter`, `chatgpt`, or
`openai_compatible`), the result also holds `context`: the context of the
chat model in tokens. This value comes from the model list of the API,
or else from the `context` of the profile. When neither gives the
context, the analysis cannot operate. The tool then restores the previous
settings, and the result holds `status: "error"` with a message that
starts with `The profile cannot analyse`.

Every parameter you omit keeps its current value. A call that changes
nothing returns `status: "error"` and writes nothing.

When the test call fails, this tool restores the previous
`.fw-context/local.toml` (or removes the file if it did not exist). The
result then holds `status: "error"`, and the message says that nothing
was changed.

### MCP Resources

Resources are read-only, URI-addressable endpoints that return structured
content, in Markdown or JSON. Unlike tools, resources take no parameters.
The resource `fw-context://symbols/{name}` is removed: a resource takes no
build, and a project of several builds answers no query without one. Use
[`get_source`](#get_source) with the `variant` and the `image` of a build.

#### `fw-context://stats`

Markdown summary of all indexed projects — symbol counts, file counts,
freshness, and index timestamps. A project of several builds shows the
number of its builds and no counts: a sum counts the shared code one time
for each build.

```
URI:    fw-context://stats
Output: # fw-context — 3 project(s)

        - **my-zephyr-app** (a1b2…) — 3 builds, indexed 2026-06-05 09:35:18, ✓ ready
        - **my-pio-app** (c3d4…) — 8586 symbols, 952 files, indexed 2026-06-04 16:20:45, ⚠ reindex_needed
```

Aggregates data across all project databases under `~/.fw-context/index/`.
This resource marks a project that has errors with an **ERROR** marker.

#### `fw-context://projects`

Same data as [`list_projects`](#list_projects), serialized as indented JSON.

```
URI:    fw-context://projects
Output: [{"project_id": "a1b2…", "name": "my-zephyr-app", "symbol_count": 12430, …}, …]
```

#### `fw-context://skills/fw-review`

The `SKILL.md` of the `fw-review` skill, as Markdown text. This skill is
the review method for embedded C/C++ firmware. The resource gives it to
each MCP client through one URI.

```
URI:    fw-context://skills/fw-review
Output: the text of SKILL.md
```

When the installed package does not hold the file, this resource returns
the text `Skill not found — reinstall with 'fw-context init --force'.`

---

## How the search pipeline works

### `smart_search` — multi-phase natural-language search

```
Phase 0: Translate (LLM)
┌────────────────────────────────────────────────────┐
│ Non-English queries → English.                     │
│ "SPI komunikace s displayem" → "SPI communication  │
│ with display".  English queries pass through.      │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 1: Rough search (FTS5)
┌────────────────────────────────────────────────────┐
│ Word-pair + single-word FTS5 queries.              │
│ "modem connect network" → samples from the index   │
│ (12–20 symbols with their naming conventions).     │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 2a: LLM query generation
┌────────────────────────────────────────────────────┐
│ The chat model of the LLM profile sees the query   │
│ + sample symbols.                                  │
│ Learns naming style (snake_case vs camelCase).     │
│ UNDERSTANDING: <subsystem, intent>                 │
│ QUERIES: ["network_reg*", "modem_attach*", …]      │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 2b: LLM refinement (feedback loop)
┌────────────────────────────────────────────────────┐
│ First-round queries executed.                      │
│ LLM sees top results → course-corrects if needed.  │
│ Better queries OR [] if already correct.            │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 3: FTS5 search + merge
┌────────────────────────────────────────────────────┐
│ All generated queries run via OR.                  │
│ Deduplicated by (name, file_path).                 │
│ Scored: name match=3, qualified_name=2,            │
│ file_path=1, project-local=+1, kind=+0..2          │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 4: Vector search (sqlite-vec)
┌────────────────────────────────────────────────────┐
│ Separate KNN query with the query embedding        │
│ (embed_model), independent of the FTS5 results.    │
│ Cosine similarity threshold 0.5.                   │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 5: Adaptive fusion
┌────────────────────────────────────────────────────┐
│ Prefer the vector results.  When they are fewer    │
│ than [index] min_dense_count, use the FTS5 results │
│ instead.  No rank fusion of the two lists.         │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 6: Deduplicate
┌────────────────────────────────────────────────────┐
│ Remove duplicates.  Prefer definitions.            │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 7: Expand context (call graph)
┌────────────────────────────────────────────────────┐
│ Walk callers and callees of the top 10 results.    │
│ Insert up to 5 project definitions at positions    │
│ 11-15.                                             │
└────────────────────────────────────────────────────┘
                    │
                    ▼
Phase 8: Format
┌────────────────────────────────────────────────────┐
│ Limit to N.  Add metadata entries                  │
│ (_generated_queries, …).                           │
└────────────────────────────────────────────────────┘
```

### Search quality scoring

| Match location | Points |
|---------------|--------|
| `name` / `name_tokens` (camelCase split) | 3 |
| `qualified_name` | 2 |
| `file_path` (module context) | 1 |
| Project-local code (`src/`, `lib/`, not OS framework) | +1 |
| Kind: function / method / class / struct / enum / typedef | +2 |
| Kind: enum constant / namespace | +1 |
| Kind: variable / field | 0 |

### Staleness recovery on query

The query tools check each file that their result names against the
index. The content decides: fw-context compares the hash of the file on
disk with `files.source_hash`. A `git checkout`, `pull`, or `stash pop`
that only changes the `mtime` thus gives no warning. Only for a row with
no stored hash does the `mtime` decide.

These tools do the check: `search_code`, `search_bodies`,
`search_content`, `lookup_symbol`, `find_variables`, `get_file_map`, the
call-graph tools, and the class-analysis tools. The result shape decides
where the warning goes:

- A list gets a leading `{"warning": …}` record.
- A dict gets `stale_warning` and `stale: true`.

An empty result names no file, thus it gets its own message. It says that
indexed files changed after the last index run, thus the empty result is
not proof that the code does not exist. When source files are not in
`compile_commands.json`, the message says so instead. It names no
command, because the command depends on the build system: `index_state`
and `get_project_status` name it.

`get_source` and `get_symbol_context` add `source_origin`: `"index"` or
`"disk"`. When the file changed and the symbol did not move, the body
comes from the disk, with every `#ifdef` branch. When an edit moved the
symbol, the tool gives the indexed body with `stale: true`, because the
stored line number no longer points at the symbol. `explain_symbol` and
`read_file` also set `stale` and `stale_warning` when the file changed.

The search tools start the watcher daemon in the background when they find
a changed file, or an empty result with a source file that
`compile_commands.json` does not cover, so no query has to wait for a
reindex. The file watcher
independently handles a recently edited file within 500 ms after the
save, so a stale result is rare in practice.

For manual recovery, use `reindex_file` or `fw-context index`.

### Index building (detailed)

```
1. Read compile_commands.json → extract translation units (file + compiler args)

2. For each translation unit, in processes ([index] jobs). The main process
   gives each header to its first unit in the order of the run, and stores
   the units in that order, thus the index does not depend on the count of
   processes:
   Parse with libclang using exact compiler flags (-I, -D, -std, --target)
   Traverse AST → extract all symbols (no source filtering: fw-context
   indexes everything from compile_commands.json and the includes)
   Category: function, method, class, enum, typedef, variable, field, and other kinds
   Compute is_project per-symbol (project code = 1, vendor/SDK = 0)
   Extract cross-references including vendor/SDK (on by default; skip with --no-refs)
   Extract the macro definitions from the AST (macros table)
   Read the preprocessor skipped ranges (clang_getAllSkippedRanges,
   indexer/skipped_ranges.py) → blank each inactive #if line in
   files.content and symbols.source; line numbers do not move;
   comments and preprocessor directives stay
   The main process takes the write lock for the store of one translation
   unit, thus each store is short. The other writers of the project hold
   the index lock too, thus they never interleave with the run. `reindex_file`, `reset_index`,
   `fw-context db delete` and `fw-context db cleanup` stop a background
   run, and refuse to start while a manual run holds the index.
   `fw-context analyze` stops no run: it waits for its end.

3. Write to SQLite (atomic per-TU transaction):
   Delete old symbols for this TU
   Insert new symbols + FTS5 triggers
   Insert references (on by default; skip with --no-refs)
   Insert the macros (the expanded values come in step 7)

4. Places of C++ types (after all C and C++ units, before the linker
   scripts; indexer/_odr.py):
   Merge the definitions of one C++ type in two or more files into one type
   Give the place of a class template to each unit that declares it and
   does not define it
   Parse again each unit whose rows hold a place that the merge changed
   Then give each symbol the row of a full run (indexer/db/_shadows.py): the
   index holds one row for each symbol, and it records each definition and
   declaration that lost its row to another unit. When the winner goes,
   parse again the unit that has the next one

5. Linker scripts (after the C units, before the assembly; indexer/linker_script.py):
   Read the linker scripts that the build names
   Store symbol definitions (NAME = expr; PROVIDE), ENTRY, and MEMORY
   A symbol that a compiled file defines keeps that definition

6. Assembly units (.S, after every other unit; indexer/asm.py):
   Preprocess with clang -E -C (#if resolves, C macros expand, comments stay)
   Remove the comments of the target (ARM @, RISC-V and Xtensa #)
   Expand assembler macros (.macro, .rept, .irp)
   Take only the branch of .if/.ifdef that the assembler takes
   Store the entry labels, .global/.weak symbols, .equ/.set aliases, and
   each local label as a symbol of kind "label"
   Link each alias and vector-table slot to its target by the link name
   (ref_kind "alias", "vector")
   Follow the flow of control of each routine → a call edge for each call,
   jump or fall into another routine (ref_kind "call", origin "asm")

7. Post-process the build (indexer/_postprocess.py):
   Make the full-text index again, when the run stored units or an earlier
   run stopped. A build of several builds is thus searchable when it ends,
   and a run without a change keeps the index
   Store the value of each macro: clang -dM -E of each unit, and for each
   #define the definitions at the end of the units that read its file,
   when the run parsed a unit, when a file left the index, or when an
   earlier run stopped before this step
   Give the internal (static) functions one USR
   Resolve the slot facts and the SDK rules into call edges
   (origin "slot", "type_only", "sdk")
   LLM analysis and embeddings (on by default; skip with --no-analyze,
   --no-embeddings)
   Compute PageRank and the hotspot cache

8. Write build metadata:
   compile_commands.json hash, file mtimes, symbol/file/ref/macro counts
   Stamp the row format at the end of the run (get_project_status compares it)
```

### Vector search

When fw-context generates embeddings during indexing
(`fw-context index --embeddings`), fw-context stores the symbols in two tables:

| Table | Storage | Query method |
|-------|---------|-------------|
| `embeddings` | BLOB (4 bytes × dim floats — 4096 for mxbai 1024-dim, 16384 for qwen3 4096-dim) | Legacy brute-force (Python) |
| `vec_symbols` (vec0) | sqlite-vec virtual table | KNN via `MATCH` (C implementation) |

fw-context asks the embedding model only for a text that has no vector in
the index. A symbol of a new build (a new variant, a new image, or a build
with a changed `-D` option) takes the vector of a symbol with the same text
from another build of the project. fw-context stores the vectors during the
run, thus a run that stops continues from the last stored vectors.
`fw-context index --force` makes new vectors. In one command, the builds
share the new vectors of the same text. The vectors from before the command
stay in the builds that the command did not reach, but no other symbol takes
them.

`vec_symbols` holds the vectors of all builds, and each vector has the same
dimension. When a build changes to a model with another dimension,
fw-context makes the table again, and the other builds have no rows in it.
Each index run with embeddings compares the two tables. It copies the
absent vectors of its model from `embeddings`, for all builds, and embeds
no text again. When the model gives another dimension under the same name,
the run embeds the texts of the build again.

The `EmbeddingPhase` prefers `vec0` when available, in an index built
after fw-context added this feature. The `EmbeddingPhase` falls back to
BLOB brute-force search for an older index. The `EmbeddingPhase` also
operates as a **hybrid re-rank** when FTS5 results already exist. This
avoids duplicate searches and expensive merging.

---

## Auto-detection of build system

When `[build] system` is not set, fw-context counts the markers of each
builder that are in the project root. The builder with the most markers
wins. On a tie, the builder that is first in this table wins. A marker
with `*` is a glob pattern.

Each build writes into `.fw-context/build/<variant>/out`. A project
without variants uses the variant name `default`. In the column of the
location, `out/` is this directory.

| Ecosystem (`[build] system`) | Markers | compile_commands.json location |
|-----------|------------|-------------------------------|
| **Mbed OS** (`mbed-os`) | `.mbed`, `mbed-os`, `mbed_app.json` | `out/compile_commands.json` |
| **PlatformIO** (`platformio`) | `platformio.ini` | `out/<env>/compile_commands.json` |
| **Zephyr** (`zephyr`) | `west.yml`, `zephyr` | `out/compile_commands.json`; with sysbuild, `out/<image>/compile_commands.json` for each image in `domains.yaml` |
| **Arduino** (`arduino`) | `sketch.yaml` | `out/compile_commands.json` |
| **ESP-IDF** (`esp-idf`) | `sdkconfig`, or `include(.../tools/cmake/project.cmake)` in `CMakeLists.txt` | `out/compile_commands.json`; the bootloader in `out/bootloader/compile_commands.json` |
| **CMake** (`cmake`) | `CMakeLists.txt` | `out/compile_commands.json` |
| **STM32CubeIDE** (`stm32cubeide`) | `.cproject`, `.project` | No build: the IDE makes the file, and `[index] compile_commands` names it |
| **TI Code Composer Studio** (`ti-ccs`) | `.projectspec` | No build: the IDE makes the file, and `[index] compile_commands` names it |
| **Manual** (`bare`) | None: set `[build] system = "bare"` | `out/compile_commands.json` |
| **Makefile** (`makefile`) | `Makefile` | `out/compile_commands.json` |
| **Keil MDK** (`keil-mdk`) | `*.uvprojx` | `out/compile_commands.json` |
| **IAR EWARM** (`iar-ewarm`) | `*.ewp`, `*.eww` | `out/compile_commands.json` |

---

## Search tips

- **Use short queries.** A query with 1 to 3 words works best. FTS5 is a
  token-based engine, so a longer phrase narrows the results too
  aggressively.
- **Omit underscores.** FTS5 treats `_` as a word separator. `modem_init`
  asks for the tokens `modem` and `init` next to each other (a phrase), and
  misses `modem_parser_oob_init`. Write `modem init` instead.
- **Trailing `*` for a prefix match.** `uart_*` finds `uart_init`,
  `uart_write`, `uart_read`, and other names with that prefix.
- **Quotes for exact phrases.** `"spi transfer"` matches that exact token sequence,
  not `transfer over spi`.
- **Kind filter for precision.** Narrow `search_code` to `kind=function`
  when you know that you are looking for a function. This filter
  eliminates variables, fields, and enums.
