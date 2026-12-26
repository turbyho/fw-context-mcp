"""AI tool registry — MCP registration, instruction targets, skill and agent directories.

Each supported AI assistant is registered with:
- How to register the MCP server (a CLI command or a config file)
- Where to write the fw-context instructions (target files, methods)
- Where the tool reads its skills and its agents
- Collision detection (marked sections, skillshare, unmarked duplicates)

WHY the registry is a declarative dataclass tree instead of imperative
code: new AI tools appear frequently.  Adding support is a short
``AiTool`` entry with no new logic.

WHY the registry holds no detection: fw-context does not find the tools
of a machine.  The user selects them (``config._ai_tools``), because an
installed tool is not a tool that the user uses.  Before, a config
directory of a tool in the home directory selected the tool, and
``fw-context init`` wrote the files of each such tool into the project.

WHY no tool inherits from an other tool: Kilo Code and OpenCode read the
same ``AGENTS.md`` of a project.  ``fw-context init`` writes each target
file one time for each run, thus two selected tools with one file get one
section.

WHY collision detection exists: when a project already has fw-context
instructions (from a previous ``fw-context init`` or manual copy),
blindly appending would create duplicate blocks.  Collision detection
finds existing marked sections (safe to update), unmarked content
(warn about potential duplicates), and skillshare-managed directories
(warn that injection may be overwritten by the skill manager).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

from fw_context_mcp.utils import SAFE_EXCEPT, is_fatal

# ── Instruction templates ───────────────────────────────────────────────────

BASE_INSTRUCTIONS = """\
## fw-context — Build-aware code intelligence

CRITICAL: C/C++ questions → fw-context ONLY. This is NOT optional.

For C/C++ code, use fw-context instead of ANY external search or
file-reading tool:

| You want to… | Use | Example |
|---|---|---|
| Find symbol by name | `lookup_symbol` | `"uart_"`, `"HardFault_Handler"` |
| Search by concept/topic | `search_code` | `"interrupt handler"` |
| Which definition holds the code | `search_bodies` | `"attach"`, `"SELF_TEST"` |
| Which files a topic touches | `search_content` | `"extern C"`, `"SELF_TEST"` |
| Natural-language query | `smart_search` | `"how does the modem connect?"` |
| Body + callers + callees | `get_symbol_context` | function name — prefer this |
| Body only | `get_source` | function name |
| Read a file, or a range of it | `read_file` | `"main.cpp"`, `start_line=60` |
| File structure overview | `get_file_map` | `"main.cpp"` |
| Interrupt handler of each vector | `get_vector_table` | — ISRs have no caller |
| Check index health | `get_project_status` | — always call first |

SELF-CORRECT: the moment you reach for any tool that is NOT fw-context
for C/C++ code, stop and use the fw-context equivalent instead.

### Every answer is ifdef-filtered

fw-context gives the code that COMPILES for the build of the query. A line
of an inactive `#if` branch is blank in the `content` of `read_file`, in the text
that `search_content` and `search_bodies` search, and in the body that
`get_source` and `get_symbol_context` give. Line numbers never move.

A comment and a preprocessor directive are part of the answer: a block
comment keeps its closing marker, and an include guard shows. A blank line
is thus an inactive line, or a line that is blank on disk, and nothing
else.

This is why a dead `#ifdef` block cannot reach you as live code. Three
limits:

- The filter needs an index. When a file changed after the last index run,
  `get_source` and `get_symbol_context` set a `stale_warning`. When the
  symbol did not move, they give the current text from the DISK, which
  holds every branch, and set `source_origin: "disk"`. Read both before you
  cite such a body.
- An empty result can mean "the pattern is only in a dead branch". That is
  an answer, not a failure — the code does not compile.
- A file can come back with every line blank. `read_file` marks it with
  `all_lines_inactive` and a `warning`. Such a file holds code, and the
  build of the query compiles none of it — it is NOT an empty file.

Never conclude that code is live because you saw it in a file. Cite
fw-context, and check `source_origin` when the answer carries one.

### An index that is not current

When the index of the build of a query is not current, the answer says so:
a dict gets `index_state` and `index_warning`, a list gets a leading row
with `warning` and `index_state`. The answer then comes from the last index
run. Act on `index_state`:

- `"reindexing"` or `"pending"` — an index run updates the index. WAIT:
  repeat the call, or call `get_project_status` after about 30 s. Use the
  old answer only when the user tells you to continue. Do not start a
  second index run.
- `"not_scheduled"` — no index run updates the index. Tell the user the
  command that the warning names. When it names none, call
  `get_project_status`: it names the command.
- `"failed"` — the last index run failed, because the build is not there
  or the run stopped. A dict also gets `build_warning`. Give the text to
  the user: it names the command that repairs it.

No `index_state`: the quick checks of the query found no reason. They can
miss a changed header, a changed file that the answer does not name, or a
new source file when the answer is not empty. `get_project_status` does
the full check of each build.

### Code review — use fw-review skill

For C/C++ code review, invoke the `fw-review` skill via the Skill tool.
It handles git discovery, diff scoping, and all analysis. Do NOT do
manual exploration before calling the skill.

### project_only parameter

Your project has TWO kinds of code:
  • Application code: `src/`, `lib/` — YOUR team's code.
  • Vendor SDK: `mbed-os/`, `.pio/`, `zephyr/` — framework code.
Set `project_only=True` for questions about YOUR code. The parameter is on
`search_code`, `search_bodies`, `search_content`, `find_dead_code` and
`find_hotspots`. The default is not the same on each tool:

- `search_code`, `search_bodies`, `search_content` — default `False`: the
  answer includes vendor code. Leave it when vendor code is relevant.
- `find_dead_code`, `find_hotspots` — default `True`: the answer holds only
  project code. Give `project_only=False` to see vendor code there.

### A question about a DIFFERENT project

Each tool answers about ONE project. Without `project` or `project_root`
this is the project of the current directory — NOT the project that the
operator asked about.

1. Call `list_projects`. It gives the `name`, the `project_id`, and the
   `root_path` of each indexed project.
2. Give `project="<name>"` (or `project_root="<root_path>"`) to EVERY
   call that follows, `get_project_status` included. `get_project_info`
   is the exception: it takes no `project`, but the `project_id`.

A name that several projects share gives an error that lists each one
with its `project_id`. Repeat the call with that `project_id`.

Do not invent other parameter names. An unknown argument causes an error
that names it.

### A project that holds several builds

One project can hold several builds on two axes: `variant` is the board,
`image` is the program. A Zephyr project has `app`, `mcuboot` and `stage0`,
an ESP-IDF project has its application and `bootloader` — a bootloader is
NOT the application.

**One query answers for ONE build, and you select it.** A project of
several builds has no active build, and fw-context selects none for you:
no default from the config, no application from the build system, no
completion of a part of a pair. On a project of more than one build, give
the arguments of one build exactly as the error lists them: the `variant`,
the `image`, or the two. A query that names no build, or a part of one,
gets an error that lists each build with the
arguments to repeat the call. An answer that blends a bootloader with an
application serves no question, and two builds of one application repeat
nearly every row.

- Select the build from the task. If the task does not identify one
  build, ask the user. Do not select a build from its position in a list.
- `get_project_status` lists every build in `builds`, with its state and
  counts. `get_build_info(variant, image)` gives the `config_hash`,
  `board`, `entry_point`, memory map and defines of one build. Both read
  the INDEX and not only the config, thus a build indexed with
  `--variant` is listed even when config.toml no longer declares it.
- Pass `variant` and `image` to every tool that answers about code,
  `smart_search` and `semantic_search` included.
- `reindex_file` is not a query: without `variant` and `image` it re-parses
  the file in each build that compiles it. Give the arguments of one build
  to re-parse only that build.
- To learn whether a symbol is in the bootloader TOO, ask twice — once per
  build. Two plain answers beat one blended answer.

### Reading past the first page

Each tool that can give a long list pages it, and says how much there is:

- A list answer leads with a page notice and takes an `offset`:
  `lookup_symbol`, `search_code`, `search_bodies`, `search_content`,
  `smart_search`, `semantic_search`, `find_callers`, `find_references`,
  `find_all_callers_recursive`, `find_callees_recursive`,
  `find_indirect_call_sites`, `find_indirect_targets`, `find_variables`,
  `find_dead_code`, `find_hotspots`, `find_wrapper_callers`,
  `trace_data_flow`, `get_template_instances`, `get_vector_table`.
- A dict answer holds the notice under the key `page`:
  `get_class_members`, `get_file_map` with `kind`, and `read_file`, which
  pages LINES and names the next page with `start_line`, not `offset`.
  `get_inheritance_chain` (transitive) has `all_bases_page` and
  `all_derived_page`.
- `get_symbol_context` and `get_source` cut each list: `<list>_total`
  counts it, and `<list>_hint` names the tool that pages a cut list.
- `smart_search`: no offset, or 0, is a NEW search. A larger offset pages
  the stored answer of the last search of the same query.
- `semantic_search`: `total_capped: true` means that `total` is a lower
  bound — the search reaches 4096 vector rows at most.
- `find_call_path` has no pages: the paths cannot be counted. A trailing
  `info` says when paths can be left out.

    {"total": 137, "offset": 0, "shown": 50, "more": true, "hint": "…"}

The `hint` key is there only when `more` is true. The notice is ALWAYS
there when the answer holds a row, thus a full page never leaves you
guessing whether more exists. `total` counts every row the
query matches; `more` says whether any are left.

Find the notice by its keys, and not by its position. A `warning` row
comes before it when the index is stale, and so does the row that reports
a query FTS5 could not parse.

- When `more` is true, call again with `offset=<offset + shown>`. The
  `hint` spells out that call, with each argument that changes the
  answer: the filters, and the project and the build.
- Do NOT conclude "that is all of them" from a page alone. Read `total` —
  a hot function can have hundreds of call sites, and a common name such
  as `read` can name hundreds of symbols.
- Each order is stable, thus two pages never overlap and never skip a
  row. The tools order by what they answer about: a reference by file and
  line, a symbol by definition first, a search by relevance and then by
  identity.
- An `info` row that names an offset means you walked past the end.

### Parameter names

Every tool rejects an unknown argument, thus a guess costs a whole call.
The schema of each tool is in the tool list — read it there. Three names
cover almost every tool:

- `name` — the symbol. NOT `symbol`, NOT `symbol_name`. (`lookup_symbol`,
  `get_source`, `get_symbol_context`, `explain_symbol`, `find_callers`,
  `find_references`, `find_all_callers_recursive`,
  `find_callees_recursive`, `find_indirect_*`, `find_variables`).
  Exceptions: `find_call_path` (`from_name`, `to_name`), `trace_data_flow`
  (`type_name`, `to_symbol`), `find_wrapper_callers` and the inheritance
  tools (`class_name`, `method_name`, `template_name`).
- `file_path` — the file (`read_file`, `get_file_map`, `reindex_file`).
- `query` — the search terms (`search_code`, `search_bodies`,
  `search_content`, `smart_search`, `semantic_search`).

No tool takes a filler argument. `get_project_status` accepts only
`project`, `project_root` and `fast`. When a call fails on an argument,
drop that argument and REPEAT the call — never continue without the
answer, and never skip `get_project_status`.

### search_bodies reaches more than functions

`search_bodies` searches the text of EVERY definition: a function or
method body, and also the body of a class, struct, union, enum or
namespace, and a global with a multi-line initializer. An enum constant,
a bit field, and a member declaration such as `InterruptIn _pin;` are all
inside it. A match on a type answers with the type, and `match_lines`
gives the line of the match itself.

Only the TEXT matches: a hit in the name, the signature or the
`llm_analysis` of a symbol is not a hit here — that is `search_code`.

Text that belongs to no definition is out of reach — `#define`,
`#include`, `#ifdef`, `extern "C"`, a file-scope comment. Use
`search_content` for those.

### search_content is the complement, not the fallback

The two answer different questions and reach different text:

- `search_bodies` — WHICH DEFINITION holds the pattern. Takes the query
  literally, thus it is the precise one.
- `search_content` — WHICH FILES the topic touches. Widens the query
  (see below), thus it reaches text the literal query misses. Measured:
  `SELF_TEST` gave 6 files here and 5 definitions through `search_bodies`,
  the extra file holding the comment `Self tester`.

For the footprint of one feature, run both.

### How each tool reads your query

- `search_code`, `search_content` — every bare term gets a trailing `*`
  and the terms are OR-joined: `modem init` → `modem* OR init*`, thus a
  symbol with EITHER word matches. Prefer single words.
- `search_bodies` — the query goes to FTS5 as you wrote it. A space is an
  AND of two exact tokens, and NO wildcard is added: `SELF_TEST` misses
  `Self tester`, and `SELF_TEST*` finds it. Add the `*` yourself.
- Every tool: punctuation is not searchable. FTS5 cannot parse `.attach(`,
  thus it is repaired into a phrase and what runs is the word `attach`.
  `search_bodies` marks such an answer (`_fallback: "sanitized"` +
  `_query_used`); the hits whose body really holds the pattern are the
  ones with `match_lines`.
- Every tool: an underscore separates words. `modem_init` asks for the two
  tokens next to each other and misses `modem_parser_oob_init`. Write
  `modem init` to reach it.
- An exact phrase is `'"interrupt handler"'` in every tool.

### Where a line number comes from

- `search_bodies`, `search_content` → `match_lines`, the lines of the
  matches. In `search_bodies`, `line` is the first line of the DEFINITION,
  far from the match in a long function. Never cite `line` for a statement.
- `get_source` / `get_file_map` → `line` and `end_line` are the extent.
  Cite `file:line-end_line`.
- `read_file` → pass `line_numbers=True`, or read a window with
  `start_line` / `end_line`. Never count the lines of a bare `content`.
- `find_callers`, `find_references` → `line` and `col` of each site; two
  calls on one line are two rows.
- A field with NO leading underscore is an answer to cite. An `_`-prefixed
  field (`_match_snippet`, `_fallback`, `_source_truncated`) says where the
  answer came from.

These cover the statement-level anchor. Do not leave fw-context for a
text search to find a line number.

### Read the result you already have

Measured on one session: 4 of 12 calls asked again for something the
payload already carried.

1. Before you call anything for a `path:line`, re-read the last result.
   `match_lines` and `file` are usually already there.
2. Never repeat one query with a filter added. Write `kind` in the first
   call, or read `kind` on each result — the unfiltered answer already
   holds the filtered one.
3. Never invent a symbol name because "it should be called that".
   Take the name from a result. A guess costs a whole call.
4. A caller is `find_callers`, never a comment that reads like one.
5. For ONE symbol whose name you know, use `lookup_symbol(name,
   exact=True)`, not `search_code`. `search_code` splits a name into
   words (`kb_open_disp` → `kb`, `open`, `disp`), thus it also finds
   unrelated symbols that have one of these words.

### llm_analysis is not evidence

`llm_analysis` (`{summary, inputs, outputs}`) is written by a model, not
by the code. Use it to find a symbol. Never quote it as fact. Quote
`source`, `signature`, or `docstring`.

### Empty result playbook
An empty list means "no such code" — a query FTS5 cannot parse comes back
as a `warning` + `hint` instead, thus `[]` is an answer, not a failure.
1. Simplify to a single-word query in the same tool.
2. In `search_bodies`, add the `*` — the tool adds none.
3. Switch tools — search_bodies → search_content (wider query, and it
   covers the preprocessor and extern "C", which belong to no definition).
4. Use `lookup_symbol` for known names.
5. `find_callers` gives only an `info` row → no call of the build reaches
   the function. The answer holds direct calls, assembly calls (origin
   `asm`), calls through a function pointer (origin `slot` or
   `type_only`), calls of an SDK rule (origin `sdk`), and each store of
   its address. For each other use (a `return` of its address), use
   `find_references("function_name")`. A unit with a fatal parse error
   (`parse_errors`) can lose calls, and code out of the build (a library
   without source) can call it. For an interrupt handler, use
   `get_vector_table`. To find the name in the text, use `search_content`.
6. Only AFTER exhausting all fw-context tools — use other tools.

### A name that means several symbols

A common method name lives in many classes. `read`, `write`, `get` and
`size` each match dozens of symbols in a firmware project. A bare `probe`
names both `ClassA::probe` and `ClassB::probe`.

Every tool that takes a symbol name handles this, in one of two shapes.

**Tools that return ONE body** — `get_source`, `get_symbol_context`,
`explain_symbol` — answer for one symbol and add:

- `candidates` — a row per symbol that the name matched, with
  `qualified_name`, **`class`**, `kind`, `file`, `line` and `signature`.
  Pick from it and ask again with that `qualified_name`. Read `class`
  first: it is what tells two same-name methods apart.
- `candidates_total` — how many symbols the name matches ALTOGETHER.
  When it is larger than the list, `candidates` holds the most referenced
  ones; `lookup_symbol(name, exact=True)` lists them ALL and its `offset`
  pages through them. The two orders differ, so start that listing at the
  top — it is not a continuation of `candidates`.
- `ambiguous_warning` — one sentence that names the symbol the answer is
  about.

**Tools that return a LIST** — `find_all_callers_recursive`,
`find_callees_recursive`, `find_call_path`, `find_callers`,
`find_references`, `find_indirect_call_sites`, `find_indirect_targets` —
answer for ALL of the symbols. The answer starts with a `warning` row that
names them, and each result carries `target_qualified_name`, which tells
the symbol it belongs to.

- Read `target_qualified_name` before you say who calls what. Without it
  a caller of one class reads as a caller of the other.
- An exact qualified name (`ClassB::probe`) always wins over a bare
  sibling, thus the answer then holds that symbol only.
- `lookup_symbol` lists every match with its `class`, and its `offset`
  parameter pages through a name that many classes share.

### Agent loop
Check(`get_project_status`) → Find(`search_code`/`lookup_symbol`)
→ Read(`get_symbol_context`) ← preferred. Fallback: `get_source` (body only).
→ Trace(`find_references`/`find_callers`) — skip if context from get_symbol_context.
→ For pattern-in-body searches use `search_bodies`.

get_project_status() — `reindex_state` of each build in `builds` has the
values of `index_state` above. `null`: the index of that build is current,
continue. `"reindexing"` or `"pending"`: wait. `"not_scheduled"` or
`"failed"`: tell the user the command. Read it for the build that the task
needs.

get_project_status() status:
  • "ready" / "reindexing" — queries work. Read `reindex_state` of the
    build before you continue.
  • "reindex_needed" — queries work, and a reason needs a command. It wins
    over "reindexing". When `bg_reindex_running` is true, an index run is
    active or scheduled: do not start a second one.
  • "not_initialized" — ask operator, then run `fw-context init` via bash.
  • "no_index" — ask operator, then run `fw-context index --build` via bash.
  • "config_error" — a config file cannot be used. `config_file` names it,
    and `index_message` gives the problem. Tell the operator. Do NOT run
    `fw-context init` or `fw-context index`: they cannot repair the file.
    When `index_message` names `fw-context doctor --fix --only config`,
    that command removes each value that cannot be used. Run it, or
    correct the file, only with the approval of the operator, then call
    get_project_status() again.
  • `config_warnings` (a list, with a status other than config_error) —
    values of a config file
    that fw-context did not use: a lower file or the default applies, and
    the tools work. Tell the operator each line. With the approval of the
    operator, `fw-context doctor --fix --only config` removes them.
  • `setup_issues` (a list, with each status) — the setup of fw-context
    is not complete: `scope` says if the item is of the machine
    (`global`) or of this project. The tools work. Tell the operator each
    `message`. `command` repairs the item: run it only with the approval
    of the operator. For `<id>` in a command, ask the operator, and use
    the IDs of `choices`. `docs` links to the procedure.
  • `analysis.complete: false` — the LLM analysis of some symbols is
    missing. The tools work, and they give no llm_analysis for those
    symbols. When `index_message` says that symbols wait for the analysis
    and names `fw-context index`, tell the operator, and run it only
    with the approval of the operator: the LLM can need hours.
  • `index_message` says that definitions have no embedding — the
    search by meaning (semantic_search, smart_search) does not find
    them. Tell the operator the command that the message names.
  • NO status, only `error` — the index holds no build config. There is
    no status "error".
  • The call fails with an error of SQLite (for example "database disk
    image is malformed") — fw-context cannot read the index. Call
    check_dependencies: the message of its check db-integrity tells if the
    database is damaged. Ask the operator before you delete it with
    reset_index.

`client_restart_required: True` is not a status, and NO command repairs it.
This session does not run the code that it must: the index holds a newer row
format than this session reads, or the operator installed a different
fw-context after this session started. Queries keep working. Do NOT
reindex — the indexer writes the same new format again and the field comes
back. Tell the operator to restart the LLM client (Claude Code, opencode,
or the client in use). The MCP server is a child process of that client,
thus nobody can restart the server alone. `client_restart_reason` holds the
wording.

`update_notice` is not a status either. PyPI has a newer fw-context than
the installed one. Tell the operator one time. Do NOT upgrade fw-context
yourself: the operator knows the tool that installed it.

`watch_warning` is not a status either. A watch of the fw-context daemon
does not work, thus a change of the project starts no index run. Each
answer carries it (a dict: the key, a list: a leading row) while the
problem lasts. Give the text to the operator one time: it names the
repair. Do NOT reindex after each answer.

### LLM setup

`check_ollama` tells if the LLM works; give its `message` to the operator.

- NEVER ask for an API key, and never run `fw-context llm key set`. The
  operator sets up a service with `fw-context llm setup` in a terminal.
- Do NOT install Ollama, and ALWAYS ask before you pull a model (some GB).
- ALWAYS show a `compliance_warning` or `embedding_compliance_warning`:
  source code goes to another host.

### Diff verification

Diff shows only what changed — it cannot reveal impact across the full
codebase. After inspecting a diff, verify with fw-context:
  • `find_references("<symbol>")` — all callers/readers
  • `search_bodies("<pattern>")` — pattern consistency across codebase
  • `find_call_path` / `find_all_callers_recursive` — cross-module impact
  • `trace_data_flow("<type>", "<target>")` — cross-module data dependencies
  • `find_dead_code` / `find_hotspots` — structural effects

Do NOT use fw-context in Python, JS, Go, or other non-C/C++ projects.

### Tool categories

Search: lookup_symbol, search_code, search_bodies, search_content,
smart_search, semantic_search, find_variables.
Source: get_symbol_context, get_source, get_file_map, explain_symbol, read_file.
Call graph: find_callers, find_references, find_call_path,
find_all_callers_recursive, find_callees_recursive, find_hotspots,
find_dead_code, find_wrapper_callers, trace_data_flow, get_vector_table,
find_indirect_call_sites, find_indirect_targets.
Inheritance: get_inheritance_chain, get_class_members,
get_template_instances, get_method_overrides.
Maintenance: get_project_status, get_build_info, check_dependencies,
list_projects, get_project_info, check_ollama, configure_llm, reindex_file,
reset_index.

Individual tool descriptions are in the MCP tool listings —
discover them at runtime.

"""

AGENT_CRITICAL_BLOCK = """\
## CRITICAL — C/C++ source access (fw-context)

ALL C/C++ source code access MUST go through fw-context MCP tools.
Raw source files contain unprocessed #ifdef noise; fw-context shows only
what actually compiles for the build of the query.

PROHIBITED for .c/.cpp/.h/.hpp/.s/.inc files:
- Read, cat — raw preprocessor noise, not compiled code
- Grep, git grep — cannot resolve build-conditional code
- Bash find/ls for discovering source files

REQUIRED for ALL C/C++ code access:
- lookup_symbol → find symbol by exact or prefix name
- search_code → find symbols by concept/topic
- search_bodies → search the text of any definition (a function body, and
  also a class, struct, union, enum or namespace body)
- search_content → search full file content (the preprocessor, extern "C")
- get_source → read function body (libclang exact extents)
- get_symbol_context → body + callers + callees in one call
- find_callers / find_references → impact analysis
- find_all_callers_recursive → full transitive call tree

SELF-CORRECT: the moment you reach for Read/grep on C/C++ → STOP → use fw-context.
"""

SUBAGENT_INSTRUCTIONS = """
## SUBAGENT INSTRUCTIONS (applies to ALL subagents)

When you are launched as a subagent in a C/C++ project, the fw-context rules
above are MANDATORY for you — no exceptions, no excuses:

- NEVER read C/C++ source files (.c, .cpp, .h, .hpp, .s, .inc) with
  Read, cat, grep, or any non-fw-context tool.
- Raw source files contain unprocessed #ifdef noise — only fw-context shows
  what actually compiles for the build of the query.
- If fw-context MCP tools are available, they are the ONLY allowed way to
  access C/C++ source code. No fallback to raw file reads.
- If you don't have fw-context tools available, state that limitation and
  stop — do NOT fall back to raw file reads.

The rules in the fw-context section above apply to you exactly as they apply
to the main session. There is no exemption for subagents.
"""

# Marker tags for marked-section injection
MARKER_START = "<!-- fw-context -->"
MARKER_END = "<!-- /fw-context -->"


@dataclass(frozen=True)
class MarkerScan:
    """The marked blocks of a text, and its marker lines that have no pair.

    Each item is a character span ``(start, end)``; *end* includes the line
    end of the last line.
    """

    blocks: tuple[tuple[int, int], ...]
    orphans: tuple[tuple[int, int], ...]


def _is_marker(line: str, tag: str) -> bool:
    """Say whether *line* is the marker *tag*: the tag from the first column, and nothing else but trailing space.

    WHY the first column: a file of the user can show the format of the
    block in an indented example, and an indented line is that example.
    """
    return line.rstrip() == tag


def scan_markers(text: str, start_tag: str = MARKER_START, end_tag: str = MARKER_END) -> MarkerScan:
    """Find the marked blocks of *text*, and the marker lines without a pair.

    A block runs from a start marker line to the next end marker line (see
    :func:`_is_marker`).

    WHY a marker counts only on a line of its own: a file of the user can
    NAME the markers in its text, for example "fw-context writes the text
    between `<!-- fw-context -->` and `<!-- /fw-context -->`".  A search for
    the substring took that sentence for a block: the new block went into
    the middle of the sentence, and the real block stayed with the old text.

    A start marker that a second start marker follows before an end
    marker, an end marker without a start marker, and a start marker
    without an end are orphans: an edit by hand or a merge left them.  WHY
    the later start wins: the span from the first start would take the
    text of the user between the two starts for the block, and an update
    would delete that text.
    """
    blocks: list[tuple[int, int]] = []
    orphans: list[tuple[int, int]] = []
    open_line: tuple[int, int] | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        span = (offset, offset + len(line))
        offset += len(line)
        if _is_marker(line, start_tag):
            if open_line is not None:
                orphans.append(open_line)
            open_line = span
        elif _is_marker(line, end_tag):
            if open_line is None:
                orphans.append(span)
            else:
                blocks.append((open_line[0], span[1]))
                open_line = None
    if open_line is not None:
        orphans.append(open_line)
    return MarkerScan(tuple(blocks), tuple(orphans))


def marked_blocks(text: str, start_tag: str = MARKER_START, end_tag: str = MARKER_END) -> list[tuple[int, int]]:
    """Return the character spans of the marked blocks of *text*, see :func:`scan_markers`."""
    return list(scan_markers(text, start_tag, end_tag).blocks)


@dataclass(frozen=True)
class MarkerUpdate:
    """The text after :func:`replace_marked_blocks`, and what the update did."""

    text: str
    # True when the first block got the new text.  False when the text held
    # no block: the caller then decides where the new block goes.
    replaced: bool
    blocks_removed: int
    orphans_removed: int


def _join(parts: list[str], gap: str) -> str:
    """Join *parts* with *gap* between each two parts that hold text.

    One rule for the whole text, thus each update gives the same text for
    the same blocks, and a second update changes nothing.
    """
    stripped = [part.strip("\n") for part in parts]
    joined = gap.join(part for part in stripped if part.strip())
    return joined + "\n" if joined else ""


def replace_marked_blocks(
    text: str, block: str, start_tag: str = MARKER_START, end_tag: str = MARKER_END, gap: str = "\n\n",
) -> MarkerUpdate:
    """Put *block* in place of the first marked block of *text*, and remove each other block and each orphan.

    *block* is the whole block, with its markers.  *gap* is the space
    between a block and the text around it.  Without a marked block in
    *text*, only the orphans go and ``replaced`` is False (see
    :func:`scan_markers`).

    Two passes, and each has one rule.  The first removes the orphan lines,
    and the text of the user around each one stays as it is.  The second
    finds the blocks again: the first gets *block*, and each other block
    goes, with *gap* between the parts that stay.

    WHY the other blocks go: one file needs the instructions one time.  A
    second block, from a merge of two branches or an edit by hand, kept its
    old text, and an update of the first block alone left the reader with
    two versions of the rules that contradict each other.

    WHY an orphan goes: a marker without its pair is a rest of an edit, and
    the next update would take it for a part of a block.

    The text must have LF line ends: ``Path.read_text`` gives that for a
    file with CRLF line ends, and the new text then has LF line ends.
    """
    orphans = scan_markers(text, start_tag, end_tag).orphans
    for start, end in sorted(orphans, reverse=True):
        text = text[:start] + text[end:]
    blocks = scan_markers(text, start_tag, end_tag).blocks
    if not blocks:
        return MarkerUpdate(text, False, 0, len(orphans))
    # One join of the parts of THIS text.  WHY not one edit for each block:
    # an edit that strips the blank lines at the start of the file moves the
    # text, and the next edit then cut the text of the user at the old offsets.
    between = [text[end:next_start] for (_, end), (next_start, _) in pairwise(blocks)]
    parts = [text[:blocks[0][0]], block, *between, text[blocks[-1][1]:]]
    return MarkerUpdate(_join(parts, gap), True, len(blocks) - 1, len(orphans))


def normalize_marked_block(text: str, block: str, start_tag: str = MARKER_START,
                           end_tag: str = MARKER_END, gap: str = "\n\n") -> str:
    """Return *text*, which holds *block* at its new place, in the form that an update gives.

    A caller that inserts a new block (after the frontmatter of an agent,
    at the end of a file) passes the result here, thus the first run and
    each later run give the same text.
    """
    return replace_marked_blocks(text, block, start_tag, end_tag, gap).text


# ── Instruction target ──────────────────────────────────────────────────────


@dataclass
class InstructionTarget:
    """Where and how to inject fw-context instructions for one tool.

    Attributes:
        path: File path. Supports ``~`` (home) and ``{project}`` (project root).
        method: ``"marked_section"`` wraps content in ``<!-- fw-context -->`` markers;
                ``"separate_file"`` writes the entire file.
        scope: ``"global"`` writes to home dir; ``"project"`` writes relative to
               the project root.
    """
    path: str
    method: str = "marked_section"
    scope: str = "global"

    def resolve(self, project_root: Path | None = None) -> Path:
        """Return the absolute path for this target."""
        p = self.path
        if p.startswith("~"):
            p = os.path.expanduser(p)
        if "{project}" in p:
            if project_root is None:
                raise ValueError(
                    f"InstructionTarget path '{self.path}' contains '{{project}}' "
                    "but no project_root was provided"
                )
            p = p.replace("{project}", str(project_root))
        return Path(p)

    def render_instructions(self) -> str:
        """Build the instruction content for this target.

        For ``marked_section`` method, returns content WITHOUT markers —
        the caller (``_update_marked_section``) adds them.
        For ``separate_file`` method, returns the full file content
        BETWEEN the markers.

        WHY the markers go into a separate file as well, although
        fw-context owns the whole file: ``check_target`` reads a file
        that holds three or more fw-context keywords and no markers as
        content of the user, and ``fw-context init`` then skips it.  A
        separate file that fw-context wrote itself holds every one of
        those keywords, thus each later run of ``init`` skipped the file
        and the instructions in it stayed at the version of the first
        run.  With the markers, ``check_target`` reports
        ``has_marked_section`` and the file gets the new text.

        A file that an earlier version wrote holds no markers.  That one
        run of ``init`` still skips it, and ``--force`` writes it once;
        every run after that finds the markers.
        """
        body = BASE_INSTRUCTIONS + SUBAGENT_INSTRUCTIONS
        if self.method == "separate_file":
            return f"{MARKER_START}\n{body}\n{MARKER_END}\n"
        return body


# ── AI tool definition ──────────────────────────────────────────────────────


@dataclass
class AiTool:
    """A supported AI assistant that can receive fw-context instructions.

    The registry tells where a tool reads its files.  It does not tell if
    the tool is on the machine: the user selects the tools
    (``config._ai_tools``).

    Attributes:
        id: Short machine-friendly name (``"claude-code"``).  It is also
            the key of the tool in the config table ``[ai_tools]``.
        name: Human-readable display name (``"Claude Code"``).
        mcp_registration: CLI command for MCP registration (e.g. ``claude mcp add``).
                         ``{bin}`` is replaced with the fw-context-mcp binary path.
                         Mutually exclusive with ``mcp_config_file``.
        mcp_config_file: Path to an MCP client config file for file-based
                         registration (e.g. ``~/.config/opencode/opencode.json``).
                         Mutually exclusive with ``mcp_registration``.
        mcp_config_key: JSON key in the ``mcp`` servers map for file-based
                        registration (e.g. ``"fw-context"``).
        targets: Where to inject fw-context instructions.
        mcp_client_names: Each name that the tool sends as
            ``clientInfo.name`` in the MCP ``initialize`` request.  The MCP
            server reads it to name the tool that asks (``tool_of_client``).
            Empty: the name was not measured.  WHY no guess: a wrong name
            makes the server tell the operator to enable a tool that the
            operator does not use.
    """
    id: str
    name: str
    mcp_client_names: tuple[str, ...] = ()
    mcp_registration: str | None = None
    mcp_config_file: str | None = None
    mcp_config_key: str | None = None
    targets: list[InstructionTarget] = field(default_factory=list)
    agent_dirs_global: list[str] = field(default_factory=list)
    """Global agent directories for this tool. Supports ``~`` home expansion."""
    agent_dirs_project: list[str] = field(default_factory=list)
    """Project agent directories for this tool. Supports ``{project}`` substitution."""
    agent_file_patterns: list[str] = field(default_factory=lambda: ["*.md"])
    """Glob patterns for agent files in the agent directories."""
    agent_strip_name: bool = False
    """Strip ``name:`` from YAML frontmatter when creating template agents."""
    skill_dirs_global: list[str] = field(default_factory=list)
    """Global skill directories for this tool. Supports ``~`` home expansion."""
    skill_dirs_project: list[str] = field(default_factory=list)
    """Project skill directories for this tool. Supports ``{project}`` substitution."""


# ── Tool registry ───────────────────────────────────────────────────────────


TOOLS: dict[str, AiTool] = {
    "claude-code": AiTool(
        id="claude-code",
        name="Claude Code",
        # Measured 2026-12-12 with Claude Code 2.1.332.
        mcp_client_names=("claude-code",),
        mcp_registration="claude mcp add --scope user fw-context {bin}",
        agent_dirs_global=["~/.claude/agents"],
        agent_dirs_project=["{project}/.claude/agents"],
        agent_file_patterns=["*.md"],
        skill_dirs_global=["~/.claude/skills"],
        skill_dirs_project=["{project}/.claude/skills"],
        targets=[
            InstructionTarget(
                path="~/.claude/CLAUDE.md",
                method="marked_section",
                scope="global",
            ),
            InstructionTarget(
                path="{project}/CLAUDE.md",
                method="marked_section",
                scope="project",
            ),
        ],
    ),
    "opencode": AiTool(
        id="opencode",
        name="OpenCode",
        # Measured 2026-12-12 with OpenCode 2.4.2.
        mcp_client_names=("opencode",),
        mcp_config_file="~/.config/opencode/opencode.json",
        mcp_config_key="fw-context",
        agent_dirs_global=["~/.config/opencode/agents"],
        agent_dirs_project=["{project}/.opencode/agents"],
        agent_file_patterns=["*.md"],
        agent_strip_name=True,
        skill_dirs_global=["~/.config/opencode/skills"],
        skill_dirs_project=["{project}/.opencode/skills"],
        targets=[
            InstructionTarget(
                path="~/.config/opencode/rules/fw-context.md",
                method="separate_file",
                scope="global",
            ),
            InstructionTarget(
                path="{project}/AGENTS.md",
                method="marked_section",
                scope="project",
            ),
        ],
    ),
    "kilocode": AiTool(
        id="kilocode",
        name="Kilo Code",
        # ~/.config/kilo: the global config of the Kilo CLI on each host
        # (kilo.ai/docs/getting-started/settings: ~/.config/kilo/kilo.jsonc,
        # on Windows C:\Users\<user>\.config\kilo; kilo.ai/docs/cli lists
        # kilo.json[c] there, thus mcp_config_file kilo.json is read).
        mcp_config_file="~/.config/kilo/kilo.json",
        mcp_config_key="fw-context",
        agent_dirs_global=["~/.kilo/agents"],
        agent_dirs_project=["{project}/.kilo/agents"],
        agent_file_patterns=["*.md"],
        agent_strip_name=True,
        skill_dirs_global=["~/.kilo/skills"],
        skill_dirs_project=["{project}/.kilo/skills"],
        targets=[
            InstructionTarget(
                path="~/.kilo/rules/fw-context.md",
                method="separate_file",
                scope="global",
            ),
            InstructionTarget(
                path="{project}/AGENTS.md",
                method="marked_section",
                scope="project",
            ),
        ],
    ),
    "codex": AiTool(
        id="codex",
        name="Codex",
        # Measured 2026-12-12 with Codex 0.172.0.
        mcp_client_names=("codex-mcp-client",),
        mcp_registration="codex mcp add fw-context -- {bin}",
        agent_dirs_global=["~/.codex/agents"],
        agent_dirs_project=["{project}/.codex/agents"],
        agent_file_patterns=["*.toml"],
        # Codex requires `name` in an agent file.
        agent_strip_name=False,
        # Codex reads its skills from .agents/skills only: $CWD and each
        # directory up to the repository root, and $HOME (the Codex text
        # "Build skills", read 2026-12-12).  It does not read .codex/skills.
        skill_dirs_global=["~/.agents/skills"],
        skill_dirs_project=["{project}/.agents/skills"],
        targets=[
            InstructionTarget(
                path="~/.codex/rules/fw-context.md",
                method="separate_file",
                scope="global",
            ),
            InstructionTarget(
                path="{project}/.codex/rules/fw-context.md",
                method="separate_file",
                scope="project",
            ),
        ],
    ),
    "cursor": AiTool(
        id="cursor",
        name="Cursor",
        mcp_config_file="~/.cursor/mcp.json",
        mcp_config_key="fw-context",
        agent_dirs_global=["~/.cursor/agents"],
        agent_dirs_project=["{project}/.cursor/agents"],
        agent_file_patterns=["*.mdc"],
        skill_dirs_global=["~/.cursor/skills"],
        skill_dirs_project=["{project}/.cursor/skills"],
        targets=[
            InstructionTarget(
                path="~/.cursor/rules/fw-context.mdc",
                method="separate_file",
                scope="global",
            ),
            InstructionTarget(
                path="{project}/.cursor/rules/fw-context.mdc",
                method="separate_file",
                scope="project",
            ),
        ],
    ),
}


def tool_of_client(client_name: str | None) -> str | None:
    """Return the ID of the tool that sends *client_name* in the MCP ``initialize`` request, or None.

    The match is exact (``AiTool.mcp_client_names``).  None also for a tool
    whose name was not measured: the caller then names no tool.
    """
    if not client_name:
        return None
    for tool_id, tool in TOOLS.items():
        if client_name in tool.mcp_client_names:
            return tool_id
    return None


# ── Collision detection ─────────────────────────────────────────────────────


class Collision:
    """Result of checking a target for existing fw-context content."""

    def __init__(self, target: InstructionTarget, resolved_path: Path) -> None:
        self.target = target
        self.path = resolved_path
        self.has_marked_section = False
        self.has_unmarked_content = False
        self.is_skillshare_managed = False

    @property
    def is_clean(self) -> bool:
        """True when the file has no fw-context content at all — safe for fresh injection."""
        return not self.has_marked_section and not self.has_unmarked_content



def check_target(target: InstructionTarget, project_root: Path | None = None) -> Collision:
    """Check a target file for existing fw-context content.

    Detects:
    - Existing ``<!-- fw-context -->`` marked sections (safe to update)
    - Unmarked fw-context content (potential duplicate — warn)
    - skillshare-managed directories (injection may be overwritten)
    """
    resolved = target.resolve(project_root)
    collision = Collision(target, resolved)

    # Check for skillshare management
    parent = resolved.parent
    for _ in range(3):  # Check up to 3 levels up
        manifest = parent / ".skillshare-manifest.json"
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                managed = data.get("managed", {})
                if managed:  # Non-empty managed dict = skillshare active here
                    collision.is_skillshare_managed = True
            except SAFE_EXCEPT as e:
                if is_fatal(e):
                    raise
                pass
            break
        parent = parent.parent

    if not resolved.exists():
        return collision

    try:
        content = resolved.read_text(encoding="utf-8")
    except PermissionError:
        # File exists but is not readable (e.g. root-owned)
        return collision
    except (UnicodeDecodeError, OSError):
        return collision

    # Check for marked section: markers on lines of their own, see
    # marked_blocks.
    if marked_blocks(content):
        collision.has_marked_section = True
        return collision

    # Check for unmarked fw-context content (keyword density)
    fw_keywords = ["fw-context", "lookup_symbol", "search_code", "smart_search",
                   "explain_symbol", "get_active_build", "get_project_status"]
    keyword_count = sum(1 for kw in fw_keywords if kw in content)
    if keyword_count >= 3:
        collision.has_unmarked_content = True

    return collision


#: The states of ``instruction_state``.
INSTRUCTIONS_CURRENT = "current"
INSTRUCTIONS_OUTDATED = "outdated"
INSTRUCTIONS_MISSING = "missing"
INSTRUCTIONS_UNMARKED = "unmarked"
INSTRUCTIONS_MANAGED = "managed"


def instruction_state(target: InstructionTarget, project_root: Path | None = None) -> str:
    """Tell if the file of *target* holds the instructions of this fw-context version.

    Returns one of:

    - ``INSTRUCTIONS_CURRENT``: ``fw-context init`` would not change the file.
    - ``INSTRUCTIONS_OUTDATED``: the file holds a marked block, and ``init``
      would change it: the text of an older version, a second block, or a
      marker without a pair.
    - ``INSTRUCTIONS_MISSING``: no file, or no fw-context text in it.
    - ``INSTRUCTIONS_UNMARKED``: fw-context text without the markers.
      ``init`` skips such a file without ``--force``.
    - ``INSTRUCTIONS_MANAGED``: skillshare manages the directory.  ``init``
      skips such a file without ``--force``.

    WHY the comparison is "would an update change the file": this is the
    rule of ``init`` itself (``replace_marked_blocks``), thus the two cannot
    disagree.  The function reads the file, and writes nothing.
    """
    collision = check_target(target, project_root)
    if collision.is_skillshare_managed:
        return INSTRUCTIONS_MANAGED
    if collision.has_unmarked_content:
        return INSTRUCTIONS_UNMARKED
    if not collision.has_marked_section:
        return INSTRUCTIONS_MISSING
    try:
        text = collision.path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # The file changed after check_target read it.
        return INSTRUCTIONS_MISSING
    body = target.render_instructions()
    if target.method == "separate_file":
        return INSTRUCTIONS_CURRENT if text == body else INSTRUCTIONS_OUTDATED
    block = f"{MARKER_START}\n{body}\n{MARKER_END}\n"
    return INSTRUCTIONS_CURRENT if replace_marked_blocks(text, block).text == text else INSTRUCTIONS_OUTDATED
