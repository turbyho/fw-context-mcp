<!-- mcp-name: io.github.turbyho/fw-context-mcp -->

# fw-context

**Build-aware code intelligence for AI coding agents working on embedded C and C++ firmware.**

fw-context builds a persistent semantic index from `compile_commands.json` and the libclang AST, then exposes it to coding agents through MCP. Instead of reconstructing your firmware through repeated file reads and text searches, the agent can query the program structure that one build produces.

> **New: Linux, macOS and Windows.** fw-context now runs on macOS and Windows, next to Linux.
> The CI runs the tests on the three platforms with Python 3.11 and 3.14. Three firmware
> projects (ESP32 and STM32 with PlatformIO, nRF52 with Mbed OS) gave the same index on each
> platform. See [Platforms](docs/platforms.md) for what was tested and what is different.

It helps agents answer questions such as:

- Which implementation is active in this build?
- Who calls this function, directly or indirectly?
- Where is this callback registered?
- Which function-pointer assignments can reach this call site?
- Which code is excluded by preprocessing?
- What will be affected if this API changes?
- How does execution flow from an ISR to application code?

The goal is not to give the model more source code. It is to give it the **smallest useful, build-aware context** needed for the current task.

## Results from a real firmware review

In the included [firmware review case study](docs/examples/firmware-review/), fw-context was used on an nRF52/Mbed OS project containing approximately 67,000 lines of C and C++:

- 115 changed files reviewed by 8 parallel subagents
- 19 findings across memory safety, concurrency, API use and dead code
- 9 findings that depended on semantic relationships not available from ordinary text search alone
- approximately 54,000 context tokens used by fw-context queries
- an estimated 5.8 million tokens for the equivalent broad `grep` and file-reading workflow

The case study includes the review output, methodology and per-tool token analysis so the claims can be inspected rather than treated as a black-box benchmark.

## Quick start

### Prerequisites

- Linux, macOS or Windows
- Python 3.11 or newer, and [`uv`](https://docs.astral.sh/uv/) (or `pipx`)
- `git`, and `clang` for the macro values and the assembly units. The installation of fw-context installs libclang.
- a project that can produce `compile_commands.json`
- an MCP-capable coding agent such as Claude Code or OpenCode

Ollama is optional for the core index: symbols, full-text search, call graph and source come from libclang and SQLite only. With the default configuration, Ollama also computes the vector embeddings (`semantic_search`, the re-rank step of `smart_search`) and the symbol analysis (`explain_symbol`, symbol descriptions). Without Ollama, these features fall back to full-text search or return raw prompts, and the status tools tell you that the embeddings are not complete. When you use no embedding model and no LLM, set `[llm] enabled = false`. See [Ollama](docs/installation.md#ollama-optional).

Ollama is not the only LLM service. The symbol analysis can also use Ollama Cloud, OpenRouter, DeepSeek, the ChatGPT plan, or another OpenAI-compatible API. The embeddings can also use OpenRouter or another OpenAI-compatible API. A cloud service gets the source code. See [LLM setup](docs/installation.md#llm-setup).

### Install

The same commands work on Linux, macOS and Windows (PowerShell):

```bash
uv tool install fw-context-mcp
uv tool update-shell        # one time: puts ~/.local/bin on PATH, then open a new terminal
fw-context doctor --fix --only clang-resource
```

`pipx install fw-context-mcp` works too. For the steps of each platform (Python, git, clang, the
toolchain) and the install from source, see [Installation](docs/installation.md#install).

Select the coding agents that you use, and register fw-context with them:

```bash
cd /path/to/your/firmware
fw-context ai-tools enable claude-code   # or: opencode, kilocode, codex, cursor
fw-context init
```

fw-context does not detect the coding agents: `fw-context init` writes files only for the ones that you select, and asks for them when you selected none. `fw-context init` also asks which LLM services you use. To change them later, run `fw-context llm setup`.

Build and index the firmware:

```bash
cd /path/to/your/firmware
fw-context index --build
```

Then restart the coding agent and ask it questions about the project. The index is persistent and incremental; after the initial run, changed translation units are reprocessed instead of rebuilding the entire index.

See the [Quick Start](docs/README.md), the [Installation Guide](docs/installation.md) and [Platforms](docs/platforms.md) for the setup of each platform and the supported build systems.

## What fw-context changes

Without a semantic project index, an AI coding agent usually starts by opening files, searching for names, following includes and trying to infer relationships that are implicit in the build. In embedded firmware this reconstruction is often the dominant part of the task.

That approach can fail in predictable ways:

- reviewing source files that are not part of the build that you query
- following the wrong preprocessor branch
- missing callback registrations and indirect calls
- selecting an inactive driver or platform implementation
- treating declarations found by text search as reachable code
- consuming large amounts of context on vendor code and unrelated files

fw-context moves much of that reconstruction into a reusable compiler-derived index. The agent can request exact symbol bodies, callers, callees, references, active macros, callback relationships, inheritance edges and other targeted information without reading whole source trees.

## Why embedded firmware is different

In many application-level projects, the source files visible in the repository are reasonably close to the program being executed. Embedded C and C++ projects often have a much larger gap between the source tree and the resulting program.

The active firmware depends on factors such as:

- compiler flags and preprocessor definitions
- target, board and product configuration
- include paths and generated headers
- Kconfig and Devicetree selections
- selected driver and HAL implementations
- templates, inheritance and virtual dispatch
- callbacks, interrupt handlers and function pointers
- vendor SDK and RTOS configuration

A repository may therefore contain several plausible implementations of the same subsystem while only one is compiled for the selected target. An agent can reason convincingly about the wrong implementation unless it first reconstructs the build context correctly.

## How it works

fw-context indexes the project through the same compilation database used by build tooling and language servers.

```mermaid
flowchart LR
    CCJ[compile_commands.json] & SRC[(source files)] --> LIBCLANG[libclang<br/>AST parser]
    LIBCLANG --> SYMBOLS[symbols<br/>name, kind, USR<br/>signature, ifdef-filtered source body<br/>docstring, tokens] & FILES[files<br/>path, language<br/>ifdef-filtered content<br/>project/SDK sources] & REFS[refs &amp; call graph<br/>indirect calls<br/>through slots] & INHERIT[inheritance<br/>&amp; overrides<br/>virtual dispatch] & MACROS[macros<br/>params, value<br/>&amp; expanded value<br/>FTS5 searchable] & ENRICH[optional enrichment<br/>embeddings &amp; summaries<br/>hotspot cache]
    SYMBOLS & FILES & REFS & INHERIT & MACROS & ENRICH --> MCP[MCP server<br/>37 tools]
    MCP --> LLM[AI coding agent]
```

The index contains:

- symbol definitions, signatures, source extents and documentation
- references, direct call edges and recursive caller paths
- indirect calls (function pointers, callable objects) and the functions
  that each reaches, from the data flow of the build
- callback registrations and invocation relationships
- active, preprocessor-filtered file content
- macro parameter lists, replacement text and expanded values
- inheritance, overrides and virtual-dispatch relationships
- translation-unit and project/vendor metadata
- optional embeddings and LLM-generated summaries

The MCP server exposes this information as compact high-level queries optimized for repeated use by an AI agent.

## Typical use cases

- build-aware review of firmware commits
- tracing execution across ISRs, work queues, tasks and callbacks
- locating all callers and references of an API
- identifying the implementation selected by the current build
- impact analysis before changing a function signature or data type
- navigating unfamiliar firmware without reading complete files
- finding dead-code candidates and unreferenced symbols
- separating project code from SDK and vendor code
- reducing irrelevant source text sent to the model

fw-context supports Zephyr, PlatformIO, Mbed OS, Arduino, ESP-IDF, generic CMake, Makefile-based projects and custom builds that can provide a compilation database. Additional setup paths are documented for Keil, IAR, STM32CubeIDE and TI Code Composer Studio.

## Why not just use clangd or another LSP?

clangd already uses compilation commands and is excellent at editor-oriented tasks such as diagnostics, completion, go-to-definition and reference lookup. fw-context does not replace it.

fw-context targets a different interface and workload:

- persistent project-wide data prepared for repeated agent queries
- MCP tools that return compact, structured semantic context
- recursive caller and impact-analysis queries
- callback and function-pointer relationship modelling
- active source content suitable for targeted retrieval
- project/vendor classification and firmware-specific workflows
- optional cached enrichment shared across repeated analyses

Use clangd for interactive editing. Use fw-context when an AI agent needs structured, reusable context for reviewing, understanding or navigating the built firmware.

## Documentation

- [Quick Start](docs/README.md)
- [Installation](docs/installation.md)
- [Platforms: Linux, macOS, Windows](docs/platforms.md)
- [Configuration](docs/configuration.md)
- [MCP tool reference](docs/tools.md)
- [MCP server notes](README-MCP.md)
- [Firmware review case study](docs/examples/firmware-review/)

## Project maturity

fw-context is functional and is used on real embedded C and C++ projects, but its interfaces and indexing behaviour are still evolving. Bug reports, incorrect results, unsupported build configurations and reproducible edge cases are particularly valuable.

The project is local-first: source code and the compiler-derived index remain on the developer's machine unless optional external services are explicitly configured.

## Background

The project grew from a recurring failure mode in AI-assisted firmware work: coding agents frequently spent more effort reconstructing the active program than reasoning about the engineering question itself.

For the longer explanation, read:
[Why AI Coding Agents Keep Making the Same Mistakes When Analyzing Embedded Firmware](https://medium.com/@turbyho/why-ai-coding-agents-keep-making-the-same-mistakes-when-analyzing-embedded-firmware-6c0d8ff1a636)

---

**The compiler has already reconstructed your program. Let your coding agent use it.**
