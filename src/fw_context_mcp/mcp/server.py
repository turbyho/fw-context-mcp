"""fw-context MCP server — build-aware code intelligence for embedded C/C++ projects.

Serves 37 MCP tools and 3 MCP resources via FastMCP (stdio transport).
The two counts are pinned by a test — a docstring that drifts describes
a server that no longer exists.

**Concurrency model — single-tool execution with busy rejection:**
The server processes at most ONE wrapped tool request at a time.  If a
request arrives while another is already running, the server waits up to
5 s for the running request to finish.  If it does not finish within that
window, the new request is rejected with a ``"server busy"`` error that
names the rejected tool.  The maintenance tools are not wrapped and do not
take the lock (see the registration block below).

**Why single-tool?**  The underlying SQLite database is WAL-mode but not
designed for concurrent writers.  Parallel requests serialize on the
SQLite executor anyway: 40 concurrent requests × 3 s each = 120 s for
request #40 → client timeout → "Connection closed".  Explicit busy
rejection lets the client retry immediately instead of waiting for a
timeout.

**Tool registration pattern:**  Each handler module (search.py,
callgraph.py, etc.) exports plain functions with type-annotated
signatures.  ``server.py`` wraps them with ``_wrap_tool()`` for error
boundaries, async dispatch, and MCP progress notifications, then
registers with ``mcp.tool()``.  This separation keeps handlers testable
as plain functions without MCP dependencies.

**Handler wrap modes:**
- Sync handlers (BFS graph traversals, SQLite queries): dispatched to
  ``asyncio.to_thread()`` to avoid blocking the event loop.
- Async handlers (Ollama HTTP calls, concurrent I/O): run directly
  on the event loop.
Both modes send MCP progress notifications every 5 s to prevent
client-side connection timeouts.

**Lifecycle:**
1. ``main()`` resolves the project root → validates initialization
   state → sets appropriate sentinels for tools to report status.
2. Pre-marks the database as integrity-checked (avoids startup timeout
   on large DBs — integrity was verified during indexing).
3. Spawns a file-watcher daemon for auto-reindex (once per project).
4. Enters the FastMCP stdio event loop and processes tool requests.

**Search & lookup tools** (delegate to ``fw_context_mcp.search`` pipeline):
``search_code`` (FTS5), ``lookup_symbol`` (exact/prefix), ``smart_search``
(Ollama-driven), ``semantic_search`` (embeddings + cosine similarity),
``search_bodies`` (function body text), ``search_content`` (full file content).

**Symbol reading tools:** ``get_source``, ``get_file_map``, ``get_symbol_context``,
``explain_symbol``, ``read_file``.

**Call graph tools** (require ``--refs`` index): ``find_callers``,
``find_references``, ``find_call_path``, ``find_all_callers_recursive``,
``find_callees_recursive``, ``find_hotspots``, ``find_dead_code``,
``get_vector_table``,
``find_wrapper_callers``, ``find_indirect_call_sites``,
``find_indirect_targets``, ``trace_data_flow``.

**Inheritance tools:** ``get_inheritance_chain``, ``get_class_members``,
``get_template_instances``, ``get_method_overrides``.

**Variables:** ``find_variables``.

**Maintenance tools:** ``get_project_status``, ``get_build_info``,
``check_dependencies``, ``list_projects``, ``get_project_info``,
``check_ollama``, ``configure_llm``, ``reindex_file``, ``reset_index``.

**MCP Resources:** ``fw-context://stats``, ``fw-context://projects``,
``fw-context://skills/fw-review``.  The resource ``fw-context://symbols/{name}``
is removed: a resource takes no build, and a project of several builds
answers no query without one.  ``get_source`` gives the same body.
"""

import asyncio
import functools
import inspect
import logging
import os
import re
import sys
import textwrap
import time
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import Context as MCPContext
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..config import ConfigError
from ..utils import AmbiguousProjectError, resolve_project_root
from .background import _ensure_daemon_running
from .handlers import callgraph, inheritance, maintenance, search, source, variables
from .shared.client import set_client_name_reader
from .shared.context import _check_server_ready
from .shared.index_state import annotate_index_state

log = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

#: Ensures at most one tool handler runs at a time.  Without this, parallel
#: requests pile up on the serialized SQLite executor: 40 concurrent requests
#: × 3 s each = 120 s for request #40 → client timeout → "Connection closed".
#: With the lock, excess requests receive an immediate "server busy" error and
#: the client can retry.  Timeout 5 s — long enough for a just-finished
#: handler to release the lock, short enough to avoid client-side timeouts.
#:
#: **Why asyncio.Lock instead of threading.Lock?**  Both async and sync
#: paths are wrapped in ``async def`` wrappers that run on the event loop
#: (sync handlers use ``asyncio.to_thread`` but the wrapper itself is
#: async).  ``threading.Lock`` would block the event loop thread — an
#: ``asyncio.Lock`` integrates with the cooperative scheduler.
_SERVER_LOCK = asyncio.Lock()
_SERVER_LOCK_TIMEOUT = 5.0  # seconds



def _wrap_debug(msg: str) -> None:
    """Write to ``fw-context-debug.log`` in the temp directory when FW_CONTEXT_DEBUG_WRAP=1.

    The temp directory of the platform (``tempfile.gettempdir()``), not a
    fixed ``/tmp``: it honours ``TMPDIR`` and exists on every platform.
    """
    if os.environ.get("FW_CONTEXT_DEBUG_WRAP") != "1":
        return
    import tempfile

    try:
        with open(Path(tempfile.gettempdir()) / "fw-context-debug.log", "a", encoding="utf-8") as f:
            f.write(f"{msg}\n")
    except OSError:
        pass


def _busy_error(tool: str) -> list[dict]:
    """The answer of a tool that did not get the server lock in time.

    One text for the sync and the async path.
    """
    return [{"error": (
        f"The MCP server is currently processing another query ({tool} cannot run right now "
        "because a different tool is already executing). Wait for the active query to complete, "
        "then retry. A query that runs longer than 300 s is cancelled."
    )}]


def _config_error(tool: str, exc: ConfigError) -> list[dict]:
    """The answer of a tool that stopped on a config file it cannot use.

    WHY not "Internal server error" with a traceback: the cause is a file
    of the user, not fw-context.  The message names the file and the
    problem, and the action is to correct the file.
    """
    log.warning("Tool %s: %s", tool, exc)
    return [{"error": str(exc)}]


def _wrap_tool(fn, *, annotate: bool = True):
    """Wrap a tool handler: error boundary + async dispatch + MCP progress.

    Sync handlers are dispatched to a background thread via
    ``asyncio.to_thread``.  The event loop sends MCP progress
    notifications every 5 s to keep the client alive during long-running
    queries (BFS call-graph traversal, etc.).  The 5 s interval is
    deliberate: some clients (e.g. OpenCode) kill the connection after
    ~15 s without progress, so notifications at t=0/5/10 s provide
    coverage — do NOT lengthen the interval.

    All handlers get an error boundary — no unhandled exception can crash
    the server process.  ``BrokenPipeError`` on the async path is treated
    as a clean exit (client disconnected mid-query) — the server exits 0.

    Each answer of the handler gets the state of the index of its build
    when that index is not current (``annotate_index_state``): an index
    run that is active or scheduled, a failed run, or a reason that no run
    repairs.  It goes here, and not into each handler, because every query
    tool passes through this wrapper, and a handler that someone adds
    later gets it too.  ``annotate=False`` leaves it out, for a tool that
    writes the index and does not answer from it: the state of a reindex
    told the caller that its answer came from the last index run, and a
    run that waits told it to repeat the reindex.

    **Why two code paths (sync vs async)?**  Sync handlers execute
    blocking SQLite queries and libclang traversal.  Running them on
    the event loop would freeze all other coroutines (ping thread,
    daemon health checks, progress notifications).  ``asyncio.to_thread``
    moves them to the default thread pool executor, keeping the event
    loop responsive.
    """
    if inspect.iscoroutinefunction(fn):
        # Async path — handler yields to event loop (e.g., Ollama HTTP calls).
        # Manual functools.wraps: copy __name__/__doc__/__module__/__qualname__
        # but NOT __annotations__ — functools.wraps would overwrite the
        # wrapper's annotations (which include ctx) with fn's annotations
        # (which don't), causing find_context_parameter to miss ctx.
        @functools.wraps(fn, assigned=("__module__", "__name__", "__qualname__", "__doc__"))
        async def _wrapper(*a, ctx: MCPContext | None = None, **kw):
            start = time.monotonic()
            _wrap_debug(f"[async] {fn.__name__} ctx={'P' if ctx is not None else 'N'} ann={list(_wrapper.__annotations__.keys())}")
            try:
                await asyncio.wait_for(_SERVER_LOCK.acquire(), timeout=_SERVER_LOCK_TIMEOUT)
            except TimeoutError:
                _wrap_debug(f"[async] {fn.__name__} BUSY — lock timeout")
                return _busy_error(fn.__name__)
            try:
                task = asyncio.ensure_future(fn(*a, **kw))

                # Progress loop: poll every 5 s until the handler completes.
                # Each iteration sends an MCP progress notification to the
                # client via ctx.info() — this keeps the connection alive
                # through client-side idle-timeout gates.  If the handler
                # takes >300 s, it is cancelled and all active SQLite
                # connections are interrupted.
                while not task.done():
                    done, pending = await asyncio.wait([task], timeout=5.0)
                    if task in done:
                        break
                    elapsed = int(time.monotonic() - start)
                    _wrap_debug(f"[async-loop] {fn.__name__} t={elapsed}s task_done={task.done()}")
                    if ctx is not None:
                        try:
                            await ctx.info(f"{fn.__name__}: {elapsed}s")
                            _wrap_debug(f"[async-loop] {fn.__name__} ctx.info() OK at {elapsed}s")
                        except Exception as e:
                            _wrap_debug(f"[async-loop] {fn.__name__} ctx.info() FAIL: {e}")
                    if elapsed > 300:
                        task.cancel()
                        try:
                            from .shared.context import interrupt_all

                            interrupt_all()
                        except Exception:  # nosec B110 — best-effort interrupt on timeout
                            pass
                        return [{"error": f"Tool {fn.__name__} timed out after {elapsed}s"}]

                exception = task.exception()
                if exception is not None:
                    if isinstance(exception, BrokenPipeError):
                        sys.exit(0)
                    if isinstance(exception, ConfigError):
                        return _config_error(fn.__name__, exception)
                    log.exception("Tool %s crashed", fn.__name__)
                    return [{"error": f"Internal server error in {fn.__name__}: {exception}"}]
                if not annotate:
                    return task.result()
                return await asyncio.to_thread(
                    annotate_index_state, task.result(), kw
                )
            finally:
                _SERVER_LOCK.release()
        return _wrapper

    # Sync path — handler blocks (SQLite queries, libclang traversal).
    # Dispatched to ``asyncio.to_thread`` so the event loop stays free
    # for progress notifications and the ping thread.
    @functools.wraps(fn, assigned=("__module__", "__name__", "__qualname__", "__doc__"))
    async def _sync_wrapper(*a, ctx: MCPContext | None = None, **kw):
        start = time.monotonic()
        _wrap_debug(f"[sync] {fn.__name__} ctx={'P' if ctx is not None else 'N'} ann={list(_sync_wrapper.__annotations__.keys())}")
        try:
            await asyncio.wait_for(_SERVER_LOCK.acquire(), timeout=_SERVER_LOCK_TIMEOUT)
        except TimeoutError:
            _wrap_debug(f"[sync] {fn.__name__} BUSY — lock timeout")
            return _busy_error(fn.__name__)
        try:
            # functools.partial captures *a and **kw into a zero-argument
            # callable that asyncio.to_thread can execute on the thread pool.
            task = asyncio.ensure_future(
                asyncio.to_thread(functools.partial(fn, *a, **kw))
            )

            # Same progress loop as async path — the thread pool executor
            # runs the handler while the event loop polls and sends progress
            # notifications every 5 s.
            while not task.done():
                done, pending = await asyncio.wait([task], timeout=5.0)
                if task in done:
                    break
                elapsed = int(time.monotonic() - start)
                _wrap_debug(f"[sync-loop] {fn.__name__} t={elapsed}s task_done={task.done()}")
                if ctx is not None:
                    try:
                        await ctx.info(f"{fn.__name__}: {elapsed}s")
                        _wrap_debug(f"[sync-loop] {fn.__name__} ctx.info() OK at {elapsed}s")
                    except Exception as e:
                        _wrap_debug(f"[sync-loop] {fn.__name__} ctx.info() FAIL: {e}")
                if elapsed > 300:
                    task.cancel()
                    try:
                        from .shared.context import interrupt_all

                        interrupt_all()
                    except Exception:  # nosec B110 — best-effort interrupt on timeout
                        pass
                    return [{"error": f"Tool {fn.__name__} timed out after {elapsed}s"}]

            exception = task.exception()
            if exception is not None:
                if isinstance(exception, BrokenPipeError):
                    sys.exit(0)
                if isinstance(exception, ConfigError):
                    return _config_error(fn.__name__, exception)
                log.exception("Tool %s crashed", fn.__name__)
                return [{"error": f"Internal server error in {fn.__name__}: {exception}"}]
            if not annotate:
                return task.result()
            return await asyncio.to_thread(
                annotate_index_state, task.result(), kw
            )
        finally:
            _SERVER_LOCK.release()
    return _sync_wrapper


# ── Project selector ──────────────────────────────────────────────────

#: Text of the ``project`` parameter.  One constant feeds both the JSON
#: schema and the docstring, because a tool that describes the parameter
#: differently from its neighbour teaches the model a different rule for
#: that tool.
_PROJECT_PARAM_DESCRIPTION = (
    "Project name or project_id — call list_projects to get them. Use it to "
    "ask about a project that is not the project of the current directory. It "
    "is an alternative to project_root, which takes a root path. Give one of "
    "the two, not both."
)

#: Added to the description of ``project_root``, which now also resolves a
#: name and a project_id.  The sentence must stay short and must point at
#: ``project``: two fields that accept the same three things teach the
#: model nothing about which one to write.
_PROJECT_ROOT_DESCRIPTION_SUFFIX = (
    " This field also accepts a project name or a project_id, but project is "
    "the clear field for those."
)

#: Used when a docstring has no ``project_root:`` entry to insert after.
#: Every handler has one today, thus this is the guard for a handler that
#: someone adds later without an Args: section.
_PROJECT_DOC_FALLBACK = (
    "\nProject selection:\n"
    + textwrap.fill(
        f"project: {_PROJECT_PARAM_DESCRIPTION}",
        width=76,
        initial_indent="    ",
        subsequent_indent="        ",
    )
    + "\n"
)


def _document_project_parameter(doc: str) -> str:
    """Write the ``project`` entry into the ``Args:`` section of *doc*.

    FastMCP sends the docstring as the description of the tool.  A
    parameter that the ``Args:`` section does not name reaches the model
    as a bare word in the JSON schema, and the model reads the list of
    parameters in ``Args:``.  The entry therefore goes next to
    ``project_root``, and not at the end of the docstring.

    The indentation comes from the ``project_root:`` line that the entry
    follows.  It is not a constant: some handlers hold a docstring that
    starts at column 0, and others hold one that keeps the indentation of
    the source.

    Args:
        doc: Docstring of the handler.

    Returns:
        The docstring with one more entry in its ``Args:`` section.  When
        the docstring has no ``project_root:`` line, the result holds a
        separate ``Project selection:`` block at the end instead.
    """
    lines = doc.splitlines()
    start = None
    indent = ""
    for index, line in enumerate(lines):
        found = re.match(r"([ \t]*)project_root:", line)
        if found:
            start, indent = index, found.group(1)
            break
    if start is None:
        return doc.rstrip() + "\n" + _PROJECT_DOC_FALLBACK

    # Step over the continuation lines of the project_root entry.  A line
    # that is empty, or that is not deeper than the entry, starts
    # something else.
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if not line.strip() or len(line) - len(line.lstrip()) <= len(indent):
            break
        end += 1

    entry = textwrap.fill(
        f"project: {_PROJECT_PARAM_DESCRIPTION}",
        width=79,
        initial_indent=indent,
        subsequent_indent=indent + "    ",
    ).splitlines()
    # splitlines() drops a final newline; put it back so the docstring
    # keeps the shape that it had.
    tail = "\n" if doc.endswith("\n") else ""
    return "\n".join([*lines[:end], *entry, *lines[end:]]) + tail


def _merge_project_selector(tool_name: str, kwargs: dict) -> dict:
    """Move a ``project`` value into ``project_root``.

    ``resolve_project_root`` accepts a project name, a ``project_id``, or
    a path, thus one handler parameter carries all three and no handler
    signature changes.

    Args:
        tool_name: Name of the tool, for the error message.
        kwargs: Keyword arguments of the call.  Changed in place.

    Returns:
        The same dict, with ``project`` removed and its value written to
        ``project_root``.

    Raises:
        ValueError: The call gives ``project`` and ``project_root``, and
            the two RESOLVE to different projects.  fw-context does not
            choose one of them, because the answer of the losing project
            looks correct but comes from other source code.
    """
    project = kwargs.pop("project", None)
    if isinstance(project, str):
        project = project.strip()
    if not project:
        return kwargs
    project_root = kwargs.get("project_root")
    root_text = str(project_root).strip() if project_root else ""
    if root_text and root_text != project and not _same_project(project, root_text):
        raise ValueError(
            f"{tool_name}: project={project!r} and project_root={project_root!r} "
            "select different projects. Give one of the two, not both."
        )
    kwargs["project_root"] = project
    return kwargs


def _same_project(project: str, project_root: str) -> bool:
    """Say whether two selectors name one project.

    WHY a string comparison is not enough.  One row of ``list_projects``
    carries a ``name`` and a ``root_path``, and a caller that passes both
    is not contradicting itself — it is repeating itself.  The two
    strings differ, thus the comparison above used to refuse the call
    with a sentence that states a fact nobody checked: "select different
    projects".  Both selectors go through ``resolve_project_root``
    anyway, so that is what decides here too, and the message is true
    whenever it appears.

    A name that the registry cannot resolve to one project is not the
    question this function answers: the refusal above stands, and the
    handler reports the ambiguity with the words of the registry.
    """
    try:
        return resolve_project_root(project) == resolve_project_root(project_root)
    except AmbiguousProjectError:
        # The name reaches more than one project.  That is a different
        # refusal, and the handler gives it with the names it found.
        return False


def _describe_project_root(param: inspect.Parameter) -> inspect.Parameter:
    """Say in the schema that ``project_root`` also takes a name or an id.

    ``resolve_project_root`` resolves a project name and a project_id as
    well as a path.  A description that names only the path is not true
    any more, and a model cannot read behaviour that no text states.

    The sentence is appended to the description that the handler wrote,
    and does not replace it: the handlers say different useful things
    there — ``list_projects`` for example explains that the parameter
    picks one of several indexed projects.

    Args:
        param: One parameter of the signature of a handler.

    Returns:
        The parameter with a longer description, or *param* unchanged
        when it is not ``project_root`` or carries no description.
    """
    if param.name != "project_root":
        return param
    metadata = getattr(param.annotation, "__metadata__", ())
    description = next(
        (text for text in (getattr(m, "description", None) for m in metadata) if text),
        None,
    )
    if description is None:
        return param
    base = getattr(param.annotation, "__origin__", param.annotation)
    # A second Field goes at the END of the Annotated metadata, and it
    # holds the description only.  Pydantic merges the Field objects of
    # an Annotated in order and the last value wins, thus every other
    # setting of the original Field stays.  A change in place would not
    # do: pydantic reads FieldInfo._attributes_set, and not the live
    # attribute, thus a written description would never reach the schema.
    return param.replace(
        annotation=Annotated[
            (
                base,
                *metadata,
                Field(description=description + _PROJECT_ROOT_DESCRIPTION_SUFFIX),
            )
        ]
    )


def _with_project_selector(fn):
    """Add a ``project`` parameter that selects a project by name or id.

    Each tool answers about ONE project.  Before this parameter existed,
    the only selector was ``project_root`` — an absolute path.  A model
    that wrote ``project="<name>"`` got no error, because pydantic
    ignores an unknown argument: the tool then answered about the project
    of the current directory, and that answer looked correct but came
    from other source code.

    The parameter is added here, and not in each of the ~30 handler
    signatures, for two reasons.  One handler that keeps the old
    signature causes exactly the failure above again, and the description
    of the parameter must read the same in every tool.

    HOW the parameter reaches the JSON schema: FastMCP builds the schema
    from ``inspect.signature(fn, eval_str=True)``, and ``inspect`` stops
    its walk along ``__wrapped__`` at the first object that has a
    ``__signature__`` attribute.  This wrapper sets ``__signature__``,
    thus the schema comes from here.  Context injection still works,
    because FastMCP finds the ``ctx`` parameter with
    ``typing.get_type_hints()``, which reads ``__annotations__``, and
    ``functools.wraps`` copies those from *fn* unchanged.

    Args:
        fn: A tool handler, or the ``_wrap_tool`` wrapper around one.

    Returns:
        A wrapper that accepts ``project``, or *fn* unchanged when it has
        no ``project_root`` parameter — ``get_project_info`` takes a
        ``project_id`` instead.
    """
    # eval_str=True: the handler modules use PEP 563 string annotations,
    # and a stored __signature__ is given to pydantic as it is — inspect
    # does not evaluate it a second time.
    base_sig = inspect.signature(fn, eval_str=True)
    if "project_root" not in base_sig.parameters:
        return fn

    project_param = inspect.Parameter(
        "project",
        inspect.Parameter.KEYWORD_ONLY,
        default=None,
        annotation=Annotated[str | None, Field(description=_PROJECT_PARAM_DESCRIPTION)],
    )
    # A KEYWORD_ONLY parameter must come before **kwargs and after every
    # other parameter kind.
    head = [p for p in base_sig.parameters.values() if p.kind is not inspect.Parameter.VAR_KEYWORD]
    tail = [p for p in base_sig.parameters.values() if p.kind is inspect.Parameter.VAR_KEYWORD]
    head = [_describe_project_root(p) for p in head]
    new_sig = base_sig.replace(parameters=[*head, project_param, *tail])

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _selector(*a, **kw):
            return await fn(*a, **_merge_project_selector(fn.__name__, kw))
    else:
        @functools.wraps(fn)
        def _selector(*a, **kw):
            return fn(*a, **_merge_project_selector(fn.__name__, kw))

    # inspect.signature() reads __signature__ and stops there, thus this
    # assignment is what puts `project` into the JSON schema of the tool.
    _selector.__signature__ = new_sig
    _selector.__doc__ = _document_project_parameter(fn.__doc__ or "")
    return _selector


def _forbid_unknown_tool_arguments() -> None:
    """Make FastMCP reject an argument that the tool does not declare.

    Pydantic ignores an unknown field by default.  A call that wrote
    ``project="<name>"`` before that parameter existed thus lost the
    argument without a message, and the tool answered about the project
    of the current directory — a wrong answer that looks correct.  A
    misspelled parameter must fail, and the failure must name it.

    Every argument model that FastMCP builds is a subclass of
    ``ArgModelBase``, and pydantic merges the ``model_config`` of the
    parent when it creates the subclass.  This function therefore must
    run BEFORE the first ``mcp.tool()`` registration.

    A future release of ``mcp`` can change the name or the shape of that
    class.  The server must still start in that case, thus the failure is
    a warning in the log and not an exception.
    """
    try:
        from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase

        ArgModelBase.model_config["extra"] = "forbid"
    except (ImportError, AttributeError, TypeError) as e:
        log.warning(
            "Unknown tool arguments stay silent: cannot set extra=forbid on "
            "the FastMCP argument model (%s)", e
        )

# The FastMCP instructions string is embedded here (not loaded from a file)
# because it must be available at import time — FastMCP reads it during
# construction.  Loading from a data file would add an I/O dependency to
# the import path and complicate packaging (MANIFEST.in, wheel data_files).
# The instructions are the "user manual" for LLM agents using fw-context
# tools — they teach tool selection, FTS5 query rules, the agent loop,
# and the LLM setup workflow.
mcp = FastMCP(
    "fw-context",
    instructions=(
        "CRITICAL: C/C++ questions → fw-context ONLY. This is NOT optional.\n\n"
        "For C/C++ code, use fw-context instead of ANY external search or\n"
        "file-reading tool.\n\n"
        "SELF-CORRECT: the moment you reach for a tool that is NOT fw-context\n"
        "for C/C++ code, stop and use the fw-context equivalent instead.\n\n"
        "EVERY ANSWER IS IFDEF-FILTERED.  fw-context gives the code that\n"
        "COMPILES for the build of the query.  A line of an inactive #if\n"
        "branch is blank in the content of read_file, in the text that search_content\n"
        "and search_bodies search, and in the body that get_source and\n"
        "get_symbol_context give.  Line numbers never move.  Thus a dead\n"
        "#ifdef block cannot reach you as live code.\n"
        "A comment and a preprocessor directive are part of the answer: a\n"
        "block comment keeps its closing marker, and an include guard shows.\n"
        "A blank line is thus an inactive line, or a line that is blank on\n"
        "disk, and nothing else.  Three limits:\n"
        "• The filter needs an index.  When a file changed after the last\n"
        "  index run, get_source and get_symbol_context set a stale_warning.\n"
        "  When the symbol did not move, they give the current text from the\n"
        "  DISK, which holds every branch, and set source_origin: \"disk\".\n"
        "  Read both before you cite such a body.\n"
        "• An empty result can mean the pattern is only in a dead branch.\n"
        "  That is an answer, not a failure: the code does not compile.\n"
        "• A file can come back with every line blank.  read_file marks it\n"
        "  with all_lines_inactive and a warning.  Such a file holds code,\n"
        "  and that build compiles none of it — NOT an empty file.\n\n"
        "AN INDEX THAT IS NOT CURRENT.  When the index of the build of a query\n"
        "is not current, the answer says so: a dict gets `index_state` and\n"
        "`index_warning`, a list gets a leading row with `warning` and\n"
        "`index_state`.  The answer then comes from the last index run.  Act\n"
        "on `index_state`:\n"
        '• "reindexing" or "pending" — an index run updates the index.  WAIT:\n'
        "  repeat the call, or call get_project_status after about 30 s.  Use\n"
        "  the old answer only when the user tells you to continue.  Do not\n"
        "  start a second index run.\n"
        '• "not_scheduled" — no index run updates the index.  Tell the user\n'
        "  the command that the warning names.  When it names none, call\n"
        "  get_project_status: it names the command.\n"
        '• "failed" — the last index run failed, because the build is not\n'
        "  there or the run stopped.  A dict also gets `build_warning`.  Give\n"
        "  the text to the user: it names the command that repairs it.\n"
        "No `index_state`: the quick checks of the query found no reason.  They\n"
        "can miss a changed header, a changed file that the answer does not\n"
        "name, or a new source file when the answer is not empty.\n"
        "get_project_status does the full check of each build.\n\n"
        "TOOL SELECTION (pick the right one):\n"
        '• Symbol by exact/prefix name _____ → lookup_symbol (e.g. "uart_", "main")\n'
        '• Symbols by concept/topic _________ → search_code (e.g. "interrupt handler")\n'
        '• WHICH DEFINITION holds the code ___ → search_bodies (e.g. "attach", "SELF_TEST")\n'
        '• WHICH FILES a topic touches ______ → search_content (e.g. "extern C", "SELF_TEST")\n'
        "• Read a file, or a window of it ____ → read_file (line_numbers, start_line, end_line)\n"
        "• Read function body + callers/callees → get_symbol_context (preferred) / get_source\n"
        "• Function pointer calls/targets ____ → find_indirect_call_sites / find_indirect_targets\n"
        "• Interrupt handler of each vector __ → get_vector_table (ISRs have no caller)\n"
        "• Natural-language question ________ → smart_search (slow, thorough)\n\n"
        "IMPORTANT: search_code searches symbol NAMES (what the code IS).\n"
        "search_bodies searches the TEXT OF EVERY DEFINITION — not only\n"
        "functions.  It reaches function and method bodies, AND the body of a\n"
        "class, struct, union, enum or namespace, AND a global with a multi-line\n"
        "initializer.  An enum constant, a bit field, a member declaration such\n"
        "as `InterruptIn _pin;` are all inside search_bodies.\n"
        "A match on a type answers with the type: a query for one enum constant\n"
        "returns the enum, and `match_lines` gives the line of the constant.\n"
        "Only the TEXT matches: a hit in the name, the signature or the\n"
        "`llm_analysis` of a symbol is not a hit here — that is search_code.\n"
        "Text that belongs to NO definition is out of reach — #define,\n"
        '#include, #ifdef, extern "C", and a file-scope comment.  Use\n'
        "search_content for those.\n\n"
        "search_content is the COMPLEMENT of search_bodies, not its fallback.\n"
        "search_bodies answers which definition and takes the query literally;\n"
        "search_content answers which files and widens the query.  Measured:\n"
        "`SELF_TEST` gave 6 files there and 5 definitions here, the extra file\n"
        "holding the comment `Self tester`.  For a feature footprint, run both.\n\n"
        "CITE FROM THE RIGHT FIELD:\n"
        "• search_bodies / search_content → `match_lines` holds the lines of the\n"
        "  matches.  In search_bodies, `line` is where the DEFINITION starts,\n"
        "  which in a long function is hundreds of lines away from the match.\n"
        "  Never cite `line` for a statement.\n"
        "• get_source / get_file_map → `line` and `end_line` are the extent of\n"
        "  the symbol.  Cite `file:line-end_line`.  Do not count lines yourself.\n"
        "• read_file → pass line_numbers=True, or read a window with start_line\n"
        "  and end_line.  Its bare `content` must never be counted.\n"
        "• find_callers / find_references → `line` and `col` of each site; two\n"
        "  calls on one line are two rows.\n"
        "• A field with NO leading underscore is an answer to cite.  An\n"
        "  `_`-prefixed one (`_match_snippet`, `_fallback`) says where it\n"
        "  came from.\n"
        "Do not leave fw-context for a text search to find a line number.\n\n"
        "READ THE RESULT YOU ALREADY HAVE — measured on one session, 4 of 12\n"
        "calls asked again for what the payload already carried.\n"
        "1. Before calling anything for a `path:line`, re-read the last result:\n"
        "   `match_lines` and `file` are usually already there.\n"
        "2. Never repeat one query with a filter added.  Write `kind` in the\n"
        "   first call, or read `kind` on each result.\n"
        '3. Never invent a symbol name because "it should be called that".\n'
        "   Take the name from a result.  A guess costs a whole call.\n"
        "4. A caller is find_callers, never a comment that reads like one.\n\n"
        "UNTRUSTED FIELD — `llm_analysis` ({summary, inputs, outputs}) is written\n"
        "by a model, not by the code.  It is a hint that points you at a symbol.\n"
        "NEVER quote it as fact: one measured summary called an identifier\n"
        '"possibly related to sensor status", which was a guess from its name.\n'
        "Quote `source`, `signature`, or `docstring` instead.\n\n"
        "A NAME THAT MEANS SEVERAL SYMBOLS — a common method name lives in\n"
        "many classes.  `read`, `write`, `get` and `size` each match dozens\n"
        "of symbols in a firmware project.\n"
        "ONE-BODY tools — get_source, get_symbol_context, explain_symbol —\n"
        "answer for one symbol and add:\n"
        "• `candidates` — a row per symbol that the name matched, with\n"
        "  `qualified_name`, `class`, `kind`, `file`, `line` and\n"
        "  `signature`.  Pick from it and ask again with that\n"
        "  `qualified_name`.  Read `class` first: it is what tells two\n"
        "  same-name methods apart.\n"
        "• `candidates_total` — how many symbols the name matches\n"
        "  ALTOGETHER.  When it is larger than the list, `candidates` holds\n"
        "  the most referenced ones; lookup_symbol(name, exact=True) lists\n"
        "  them ALL and its `offset` pages through them.  The two orders\n"
        "  differ, thus start that listing at the top — it is not a\n"
        "  continuation of `candidates`.\n"
        "• `ambiguous_warning` — one sentence naming the symbol answered.\n"
        "LIST tools — find_all_callers_recursive, find_callees_recursive,\n"
        "find_call_path, find_callers, find_references, find_indirect_call_sites,\n"
        "find_indirect_targets — answer for ALL of them.  A `warning` row comes\n"
        "first and names the symbols, and each result carries\n"
        "`target_qualified_name`, which tells the symbol it belongs to.\n"
        "• Read `target_qualified_name` before you say who calls what.\n"
        "  Without it a caller of one class reads as a caller of the other.\n"
        "• Give the full qualified name (`ClassB::probe`) to ask about one\n"
        "  symbol.  An exact qualified name always beats a bare sibling.\n"
        "• lookup_symbol lists every match with its `class`, and its\n"
        "  `offset` parameter pages through a name that many classes\n"
        "  share.\n\n"
        "HOW EACH TOOL READS YOUR QUERY:\n"
        "• search_code, search_content — every bare term gets a trailing `*` and\n"
        '  the terms are OR-joined: "modem init" → modem* OR init*, thus a symbol\n'
        "  with EITHER word matches.  Prefer single words.\n"
        "• search_bodies — the query goes to FTS5 as you wrote it.  A space is an\n"
        "  AND of two exact tokens and NO wildcard is added: `SELF_TEST` misses\n"
        "  `Self tester`, `SELF_TEST*` finds it.  Add the `*` yourself.\n"
        "• Punctuation is not searchable anywhere — FTS5 cannot parse `.attach(`,\n"
        "  thus it is repaired into a phrase and what runs is the word `attach`.\n"
        '  search_bodies marks such an answer (`_fallback: "sanitized"` +\n'
        "  `_query_used`); the hits whose body really holds the pattern are the\n"
        "  ones with `match_lines`.\n"
        '• Underscores are word separators: "modem_init" asks for the two tokens\n'
        '  next to each other and misses modem_parser_oob_init.  Write "modem init".\n'
        "• For exact phrases use double quotes: '\"interrupt handler\"'.\n\n"
        "EMPTY RESULT STRATEGY — an empty list means NO SUCH CODE.  A query FTS5\n"
        "cannot parse comes back as a `warning` + `hint`, never as `[]`.\n"
        "1. Try a simpler/single-word query in the SAME tool first.\n"
        "2. In search_bodies, add the `*` — that tool adds none.\n"
        "3. If search_bodies returns empty, switch to search_content — it widens\n"
        '   the query and covers the preprocessor (#define, #ifdef) and extern "C",\n'
        "   which belong to no definition and thus reach no symbol body.\n"
        "4. Use lookup_symbol for known symbol names.\n"
        "5. find_callers gives only an `info` row → no call of the build reaches\n"
        "   the function. The answer holds direct calls, assembly calls (origin\n"
        "   `asm`), calls through a function pointer (origin `slot` or\n"
        "   `type_only`), calls of an SDK rule (origin `sdk`), and each store of\n"
        "   its address. For each other use (a `return` of its address), use\n"
        '   find_references("function_name"). A unit with a fatal parse error\n'
        "   (`parse_errors`) can lose calls, and code out of the build (a library\n"
        "   without source) can call it. For an interrupt handler, use\n"
        '   get_vector_table. To find the name in the text, use search_content.\n'
        "6. Only AFTER exhausting fw-context — use other available tools.\n\n"
        "project_only=True (on search_code, search_bodies, search_content,\n"
        "find_dead_code, find_hotspots) excludes vendor SDK code — use it when\n"
        "you ask about YOUR code.  The default is not the same on each tool:\n"
        "• search_code, search_bodies, search_content — default False: the\n"
        "  answer includes vendor code.\n"
        "• find_dead_code, find_hotspots — default True: the answer holds only\n"
        "  project code.  Give project_only=False to see vendor code there.\n\n"
        "MULTI-PROJECT — a question about a DIFFERENT project:\n"
        "Each tool answers about ONE project. Without project or project_root\n"
        "this is the project of the current directory — NOT the project that\n"
        "the operator asked about.\n"
        "1. Call list_projects. It gives the name, the project_id, and the\n"
        "   root_path of each indexed project.\n"
        '2. Give project="<name>" (or project_root="<root_path>") to EVERY\n'
        "   call that follows, get_project_status included.  get_project_info\n"
        "   is the exception: it takes no project, but the project_id.\n"
        "A name that several projects share gives an error that lists each one\n"
        "with its project_id. Repeat the call with that project_id.\n"
        "Do not invent other parameter names. An unknown argument causes an\n"
        "error that names it.\n\n"
        "A PROJECT THAT HOLDS SEVERAL BUILDS — one project can hold several\n"
        "builds on two axes: `variant` is the board, `image` is the program.\n"
        "A Zephyr project has `app`, `mcuboot` and `stage0`, an ESP-IDF\n"
        "project has its application and `bootloader`, and a bootloader is\n"
        "NOT the application.\n"
        "ONE QUERY ANSWERS FOR ONE BUILD, AND YOU SELECT IT.  A project of\n"
        "several builds has no active build, and fw-context selects none for\n"
        "you: no default from the config, no application from the build\n"
        "system, no completion of a part of a pair.  On a project of more\n"
        "than one build, give the arguments of one build exactly as the\n"
        "error lists them: the `variant`, the `image`, or the two.  A query\n"
        "that names no build, or a part of one, gets an\n"
        "error that lists each build with the arguments to repeat the call.\n"
        "An answer that blends a bootloader with an application serves no\n"
        "question, and two builds of one application repeat nearly every row.\n"
        "• Select the build from the task.  If the task does not identify one\n"
        "  build, ask the user.  Do not select a build from its position in a\n"
        "  list.\n"
        "• get_project_status lists every build in `builds`, with its state\n"
        "  and counts.  get_build_info(variant, image) gives the config_hash,\n"
        "  board, entry_point, memory map and defines of one build.  Both read\n"
        "  the INDEX and not only the config, thus a build indexed with\n"
        "  --variant is listed even when config.toml no longer declares it.\n"
        "• Pass `variant` and `image` to every tool that answers about code,\n"
        "  smart_search and semantic_search included.\n"
        "• To learn whether a symbol is in the bootloader TOO, ask twice, once\n"
        "  per build.  Two plain answers beat one blended answer.\n"
        "• reindex_file is not a query: without `variant` and `image` it\n"
        "  re-parses the file in each build that compiles it.  Give the\n"
        "  arguments of one build to re-parse only that build.\n\n"
        "READING PAST THE FIRST PAGE — each tool that can give a long list\n"
        "pages it, and says how much there is:\n"
        "• A list answer leads with a page notice and takes an `offset`:\n"
        "  lookup_symbol, search_code, search_bodies, search_content,\n"
        "  smart_search, semantic_search, find_callers, find_references,\n"
        "  find_all_callers_recursive, find_callees_recursive,\n"
        "  find_indirect_call_sites, find_indirect_targets, find_variables,\n"
        "  find_dead_code, find_hotspots, find_wrapper_callers,\n"
        "  trace_data_flow, get_template_instances, get_vector_table.\n"
        "• A dict answer holds the notice under the key `page`:\n"
        "  get_class_members, get_file_map with `kind`, and read_file, which\n"
        "  pages LINES and names the next page with `start_line`, not\n"
        "  `offset`.  get_inheritance_chain (transitive) has `all_bases_page`\n"
        "  and `all_derived_page`.\n"
        "• get_symbol_context and get_source cut each list: `<list>_total`\n"
        "  counts it, and `<list>_hint` names the tool that pages a cut list.\n"
        "• smart_search: no offset, or 0, is a NEW search.  A larger offset\n"
        "  pages the stored answer of the last search of the same query.\n"
        "• semantic_search: `total_capped: true` means that `total` is a\n"
        "  lower bound — the search reaches 4096 vector rows at most.\n"
        "• find_call_path has no pages: the paths cannot be counted.  A\n"
        "  trailing `info` says when paths can be left out.\n"
        "The notice is {total, offset, shown, more}, plus `hint` when `more`\n"
        "is true.  It is ALWAYS\n"
        "there when the answer holds a row, thus a full page never leaves you\n"
        "guessing whether more exists.\n"
        "• Find the notice by its KEYS, not by its position.  A `warning`\n"
        "  row comes before it when the index is stale, and so does the row\n"
        "  that reports a query FTS5 could not parse.\n"
        "• When `more` is true, call again with offset=<offset + shown>.\n"
        "  The `hint` spells out that call, with each argument that changes\n"
        "  the answer: the filters, and the project and the build.\n"
        "• Do NOT conclude \"that is all of them\" from one page.  Read\n"
        "  `total` — a hot function can have hundreds of call sites, and a\n"
        "  common name such as `read` can name hundreds of symbols.\n"
        "• Each order is stable, thus two pages never overlap and never skip\n"
        "  a row.  The tools order by what they answer about: a reference by\n"
        "  file and line, a symbol by definition first, a search by relevance\n"
        "  and then by identity.\n"
        "• An `info` row that names an offset means you walked past the end.\n\n"
        "PARAMETER NAMES — every tool rejects an unknown argument, thus a guess\n"
        "costs a whole call.  The full schema of each tool is in the tool list.\n"
        "Read it there.  Three names cover almost every tool:\n"
        "• `name` — the symbol.  NOT `symbol`, NOT `symbol_name`.\n"
        "  (lookup_symbol, get_source, get_symbol_context, explain_symbol,\n"
        "  find_callers, find_references, find_all_callers_recursive,\n"
        "  find_callees_recursive, find_indirect_*, find_variables).\n"
        "  Exceptions: find_call_path (from_name, to_name), trace_data_flow\n"
        "  (type_name, to_symbol), find_wrapper_callers and the inheritance\n"
        "  tools (class_name, method_name, template_name).\n"
        "• `file_path` — the file.  (read_file, get_file_map, reindex_file)\n"
        "• `query` — the search terms.  (search_code, search_bodies,\n"
        "  search_content, smart_search, semantic_search)\n"
        "No tool takes a filler argument.  Send no argument you did not read in\n"
        "the schema — `get_project_status` accepts only `project`, `project_root`\n"
        "and `fast`.\n"
        "When a call fails on an argument, DROP the bad argument and REPEAT the\n"
        "call.  Do not continue without the answer, and above all do not skip\n"
        "`get_project_status`: it says whether the index can be trusted at all.\n\n"
        "ANTI-PATTERNS — do NOT:\n"
        "• Use external search tools for C/C++ symbols → use lookup_symbol or search_code\n"
        "• Use external search tools for code patterns → use search_bodies (function\n"
        "  bodies) or search_content (full file content)\n"
        "• Use external tools for callbacks, ISRs → use find_references or\n"
        "  search_bodies(project_only=True)\n"
        "• Use file readers for function bodies → use get_source (libclang exact extents)\n"
        "• Use external file readers for C/C++ files → use read_file (returns\n"
        "  ifdef-filtered content)\n"
        "• Call get_source + find_callers separately → use get_symbol_context for body,\n"
        "  callers, and callees in one call (fewer round-trips, richer data)\n"
        "• Run external search tools in parallel with fw-context\n"
        "• Give up on fw-context after one empty result → try simpler query or\n"
        "  different fw-context tool first\n"
        "• search_code for a SINGLE KNOWN symbol → use lookup_symbol(exact=true).\n"
        '  search_code FTS5-tokenizes names: "kb_open_disp" → "kb"+"open"+"disp",\n'
        "  causing false matches on unrelated symbols containing those tokens.\n"
        "  search_code is for concept/keyword DISCOVERY only.\n"
        "• Use generic review agents/skills for C/C++ code → use\n"
        "  fw-review skill (see REVIEW SKILL section below).\n\n"
        "AGENT LOOP: Check(get_project_status) → Find(search_code/lookup_symbol)\n"
        "→ Read(get_symbol_context) ← preferred (body+callers+callees in one call).\n"
        "  Fallback: get_source (body only). For whole-file reads: read_file.\n"
        "→ Trace(find_references/find_callers) — skip if context already from get_symbol_context.\n"
        "→ For body patterns use search_bodies.\n"
        "→ DECISION after get_project_status():\n"
        "  • reindex_state of each build in builds — the values of index_state\n"
        "    above.  null: the index of that build is current.  Continue.\n"
        '    "reindexing" or "pending": wait.  "not_scheduled" or "failed": tell\n'
        "    the user the command.  Read it for the build that the task needs.\n"
        '  • status="ready" or "reindexing" — queries work.  Read reindex_state\n'
        "    of the build before you continue.\n"
        '  • status="reindex_needed" — queries still work, and a reason needs a\n'
        '    command.  It wins over "reindexing".  When bg_reindex_running=True,\n'
        "    an index run is active or scheduled: do not start a second one.\n"
        "  • client_restart_required=True — NOT a status, and NO command repairs\n"
        "    it. This session does not run the code that it must: the index holds a\n"
        "    newer row format than this session reads, or the operator installed\n"
        "    a different fw-context after this session started. Queries keep\n"
        "    working. Do NOT reindex: the indexer writes the same new format again\n"
        "    and the field comes back. Tell the operator to restart the LLM client\n"
        "    (Claude Code, opencode, or the client in use). The MCP server is a\n"
        "    child process of that client, thus nobody can restart it alone.\n"
        "    client_restart_reason holds the wording.\n"
        "  • update_notice — NOT a status. PyPI has a newer fw-context than the\n"
        "    installed one. Tell the operator one time. Do NOT upgrade it\n"
        "    yourself: the operator knows the tool that installed it.\n"
        "  • watch_warning — NOT a status. A watch of the fw-context daemon does\n"
        "    not work, thus a change of the project starts no index run. Each\n"
        "    answer carries it (a dict: the key, a list: a leading row) while the\n"
        "    problem lasts. Give the text to the operator one time: it names the\n"
        "    repair. Do NOT reindex after each answer.\n"
        '  • status="not_initialized" — project not set up. ASK the operator:\n'
        '    "Initialize fw-context? Runs `fw-context init` — creates project ID,\n'
        "    config files (.fw-context/config.toml), and sets up the selected AI tools.\"\n"
        "    Do NOT run without operator confirmation. On approval → run\n"
        "    `fw-context init` via bash, then call get_project_status() again\n"
        "    (returns no_index). init and index are SEPARATE steps — after init,\n"
        "    ask AGAIN before indexing (see no_index below).\n"
        '  • status="no_index" — project initialized but no symbol index. ASK the\n'
        '    operator: "Build the symbol index? Runs `fw-context index --build` which\n'
        "    compiles and parses ALL C/C++ source with libclang — takes several minutes\n"
        "    and uses gigabytes of disk.\" Do NOT run without operator confirmation.\n"
        "    On approval → run `fw-context index --build` via bash (or\n"
        "    `fw-context index <compile_commands.json>` if one exists), then call\n"
        '    get_project_status() again to confirm status="ready".\n'
        "    NOTE: init and index are NEVER combined — each requires its own\n"
        "    operator confirmation before execution.\n"
        '  • status="config_error" — a config file of fw-context cannot be used:\n'
        "    it cannot be read, it is not UTF-8 or not valid TOML, a section is\n"
        "    not a table, a key that selects the data or where data goes has a\n"
        "    value of the wrong type, or a URL is not valid. `config_file` names it,\n"
        "    and `index_message` gives the problem (for TOML also the line). Tell\n"
        "    the operator the file and the problem. Do NOT run `fw-context init`\n"
        "    or `fw-context index`: they cannot repair the file. When\n"
        "    `index_message` names `fw-context doctor --fix --only config`, that\n"
        "    command removes each value that cannot be used. Run it, or correct\n"
        "    the file, only with the approval of the operator, then call\n"
        "    get_project_status() again.\n"
        "  • `config_warnings` (a list, with a status other than config_error) —\n"
        "    values of a config file that fw-context did not use: a lower file\n"
        "    or the default applies, and the tools work. Tell the operator each\n"
        "    line. With the approval of the operator, `fw-context doctor --fix\n"
        "    --only config` removes them.\n"
        "  • `setup_issues` (a list, with each status) — the setup of fw-context\n"
        "    is not complete: `scope` says if the item is of the machine\n"
        "    (`global`) or of this project. The tools work. Tell the operator each\n"
        "    `message`. `command` repairs the item: run it only with the approval\n"
        "    of the operator. For `<id>` in a command, ask the operator, and use\n"
        "    the IDs of `choices`. `docs` links to the procedure.\n"
        "  • `analysis.complete: false` — the LLM analysis of some symbols is\n"
        "    missing. The tools work, and they give no llm_analysis for those\n"
        "    symbols. When `index_message` says that symbols wait for the analysis\n"
        "    and names `fw-context index`, tell the operator, and run it only\n"
        "    with the approval of the operator: the LLM can need hours.\n"
        "  • `index_message` says that definitions have no embedding — the\n"
        "    search by meaning (semantic_search, smart_search) does not find\n"
        "    them. Tell the operator the command that the message names.\n"
        "  • NO status, only `error` — the index holds no build config. There is\n"
        '    no status="error".\n'
        '  • The call fails with an error of SQLite (for example "database disk\n'
        '    image is malformed") — fw-context cannot read the index. Call\n'
        "    check_dependencies: the message of its check db-integrity tells if the\n"
        "    database is damaged. Ask the operator before you delete it with\n"
        "    reset_index.\n\n"
        "REVIEW WORKFLOW — when reviewing C/C++ code changes (per changed symbol):\n"
        "0. find_hotspots(project_only=True) — identify highest-impact functions FIRST.\n"
        "   Prioritize review of hotspots (20+ callers) over leaf functions.\n"
        "1. get_symbol_context(name) — body + direct callers + callees + LLM analysis\n"
        "   in one call. Replaces lookup_symbol + find_callers + a list of direct callees.\n"
        '2. If the callers are empty → find_references("name") for each use that\n'
        "   is not a call, get_vector_table for an interrupt handler, and\n"
        '   search_content("name") for code out of the build.\n'
        "3. find_all_callers_recursive() → transitive upstream impact (full call tree).\n"
        "4. find_callees_recursive() → transitive downstream check.\n"
        "   After a logic change, verify compatibility with everything this function\n"
        "   calls — arguments, init order, error paths may have changed.\n"
        '5. find_references("SymbolName") → all reads/writes/calls of changed types.\n'
        '6. search_content("PATTERN") → confirm removal of #define/#ifdef/board names.\n'
        "7. find_dead_code() → detect newly dead functions after removal.\n"
        "8. trace_data_flow(type_name, to_symbol) → cross-module data dependencies.\n"
        "   Use when a changed function produces or consumes typed data that flows\n"
        '   through other modules: trace_data_flow("SensorData", "uart_send").\n'
        "9. For each search_bodies result set: scan ALL results — the 3rd match\n"
        "   may reveal an implementation the diff didn't touch (e.g. duplicate CRC\n"
        "   in a private method).\n"
        "10. When analyzing BOTH a diff AND fw-context results: diff shows SCOPE\n"
        "   (what changed), fw-context verifies CORRECTNESS in full project context.\n"
        "   ALWAYS verify diff discoveries recursively with fw-context.\n\n"
        "DIFF → FW-CONTEXT VERIFICATION RULE:\n"
        "→ When you analyze code via diff (git diff, file diff, patch review),\n"
        "  diff shows ONLY what changed — it cannot reveal the impact across\n"
        "  the full codebase.\n"
        "→ After inspecting a diff: verify your findings with fw-context:\n"
        '  • find_references("<symbol>") — all callers/readers, not just diff context\n'
        '  • search_bodies("<pattern>") — pattern consistency across entire codebase\n'
        "  • find_call_path / find_all_callers_recursive — cross-module impact\n"
        '  • trace_data_flow("<type>", "<target>") — cross-module data dependencies\n'
        "  • find_dead_code / find_hotspots — structural effects of changes\n"
        "→ Do NOT draw conclusions from diff results alone — diff is for SCOPE\n"
        "  discovery, fw-context is for IMPACT verification. They complement each\n"
        "  other; neither replaces the other.\n\n"
        "Search: lookup_symbol, search_code, search_bodies (body text),\n"
        "search_content (full file content), smart_search, semantic_search,\n"
        "find_variables.\n"
        "Call graph: find_callers, find_references, find_call_path,\n"
        "find_all_callers_recursive, find_callees_recursive, find_hotspots,\n"
        "find_dead_code, find_wrapper_callers, trace_data_flow,\n"
        "get_vector_table,\n"
        "find_indirect_call_sites, find_indirect_targets.\n"
        "Inheritance: get_inheritance_chain, get_class_members,\n"
        "get_template_instances, get_method_overrides.\n"
        "Source: get_source, get_symbol_context, get_file_map, explain_symbol, read_file.\n"
         "Maintenance: get_project_status, get_build_info,\n"
         "check_dependencies, list_projects, get_project_info,\n"
         "check_ollama, configure_llm, reindex_file,\n"
         "reset_index.\n\n"
        "REVIEW SKILL — MANDATORY (not optional): When reviewing C/C++ firmware\n"
        "code (diffs, commits, PRs, changed files), your FIRST action MUST be:\n"
        "  skill(name=\"fw-review\")\n"
        "Do NOT use generic review agents (code-explorer, general, etc.) for\n"
        "C/C++ firmware reviews — they do not know fw-context tool selection rules.\n"
        "Do NOT start inline review without the skill. The skill provides:\n"
        "  • Phase 0: mandatory review plan creation from diff stat\n"
        "  • Phase 1: structural verification (callers, callees, types, inheritance)\n"
        "  • Phase 2: logic & memory review (deep code reading — ODR, null deref,\n"
        "    call ordering, truncation, state reset, watchdog, edge cases)\n"
        "  • Anti-pattern checklist (the common mistakes with fw-context tools)\n"
        "  • Tool selection decision tree (search_code vs lookup_symbol, etc.)\n"
        "Trigger phrases — this skill applies to ALL review types regardless\n"
        "of what the user calls it: review, code review, PR review, diff\n"
        "review, deep review, recursive review, exhaustive review,\n"
        "comprehensive review, safety review, audit, change analysis, commit\n"
        "analysis, impact analysis, examine changes, inspect this code, look\n"
        "at this diff, check this PR, check these changes, analyze this\n"
        "commit, verify this change.\n"
        "If the project has a LOCAL fw-review skill, that overrides\n"
        "the global default — the user has intentionally customized it.\n\n"
        "Start every session with get_project_status(), and repeat it when the\n"
        "first attempt fails on an argument.  An answer built on an index of\n"
        "unknown health is worth nothing.\n"
        "For non-C/C++ files, general-purpose tools are preferred.\n\n"
        "LLM SETUP — after get_project_status returns status='ready', call\n"
        "check_ollama to verify the LLM backend:\n"
        "  • status='ok' — LLM ready. Continue.\n"
        "  • status='not_configured' — Ollama cannot be used, no chat API.\n"
        "    Read `message`: when the url of the Ollama profile names a\n"
        "    server that is not Ollama, tell the operator to correct that\n"
        "    profile ([llm.profiles.<name>] of ~/.fw-context/config.toml).\n"
        "    Else ASK:\n"
        "    'Use local Ollama or a cloud API?'\n"
        "    - Local: guide operator to install from https://ollama.com.\n"
        "      For intranet: download installer on an internet machine,\n"
        "      copy to local. Do NOT install Ollama yourself.\n"
        "      After operator confirms Ollama is running, call check_ollama.\n"
        "    - Cloud: the operator adds a profile with `fw-context llm setup`\n"
        "      or `fw-context init` (URL, model, API key), and stores a key\n"
        "      with `fw-context llm key set <name>` in a terminal. Then call\n"
        "      configure_llm(profile=<name>). NEVER ask for an API key, and\n"
        "      never run `fw-context llm key set`: the key must not pass\n"
        "      through this conversation.\n"
        "      If URL is external, ALWAYS warn: source code will be sent\n"
        "      to that endpoint — ensure compliance with data security.\n"
        "  • status='disabled' — [llm] enabled = false. Continue; no LLM calls.\n"
        "  • status='error' — report `message` to the operator.\n"
        "  • status='model_missing' — Chat or embedding model not installed;\n"
        "    `message` names each missing model and the command that pulls\n"
        "    it. Each command sets OLLAMA_HOST to the server that must hold\n"
        "    the model, in the syntax of PowerShell on Windows and of a\n"
        "    POSIX shell on other systems. In a different shell (for\n"
        "    example bash on Windows), set OLLAMA_HOST to the same server in\n"
        "    the syntax of that shell, then run `ollama pull <model>`.\n"
        "    Without OLLAMA_HOST, the model can go to a different server.\n"
        "    YOU estimate download size from model name (your knowledge).\n"
        "    Report to operator with caveat: size may be inaccurate.\n"
        "    ALWAYS ASK: 'Download this model, or configure a separate\n"
        "    cloud chat API (no download needed)?'\n"
        "    - Download by me: run each command of `message` in your shell.\n"
        "      On failure, check stderr for network errors (timeout,\n"
        "      unreachable, no such host). If network issue: suggest\n"
        "      offline install — pull on internet machine, copy\n"
        "      ~/.ollama/models/, or download GGUF + ollama create.\n"
        "    - Download manually: tell operator to run each command of\n"
        "      `message` (NOTE: outside normal flow). Include offline\n"
        "      instructions for intranet.\n"
        "    - Cloud API: the operator adds a profile with `fw-context llm\n"
        "      setup` or `fw-context init`, then call\n"
        "      configure_llm(profile=<name>).\n"
        "  • status='model_missing' + suggest_cloud=true — No model\n"
        "    ≥7B parameters installed (too small for code tasks).\n"
        "    Check model_details for installed models. Emphasize cloud\n"
        "    API option.\n"
        "  • status='embedding_unavailable' — Chat works (cloud) but\n"
        "    embedding needs Ollama, and Ollama cannot be used. Warn:\n"
        "    semantic search disabled. `message` names the cause: offer\n"
        "    to guide Ollama setup, or to correct the url of the Ollama\n"
        "    profile of the embeddings ([llm] embed_profile).\n"
        "  • compliance_warning present (check_ollama: in chat_api, and\n"
        "    embedding_compliance_warning for embeddings of an API;\n"
        "    configure_llm: at the top level) — ALWAYS show to operator.\n"
        "    Recommend local or internal API first.\n"
        "Model downloads are LARGE (multi-GB). ALWAYS ask before pulling.\n"
        "auto_pull defaults to false — no automatic downloads on 404.\n"
        "Model size estimates are YOUR judgment — always caveat to operator.\n"
        "configure_llm writes ONLY to <project>/.fw-context/local.toml\n"
        "(gitignored). It does NOT modify global or shared config files.\n"
        "configure_llm returns status='error' — report the error message\n"
        "to the operator. If the test call failed, the operator can do a test\n"
        "of the profile with `fw-context llm test <name>` (a request without\n"
        "code), and see which place gives its API key with `fw-context llm key\n"
        "status <name>` (never the key).\n"
        "A failed call restores the previous local.toml, thus nothing changed —\n"
        "fix the issue and call configure_llm again.\n"
        "configure_llm returns status='error' with 'not initialized' —\n"
        "tell operator to run 'fw-context init' in the project root first.\n"
        "Stream option: when the chat API is behind a reverse proxy (nginx,\n"
        "Cloudflare, corporate proxy) that kills idle connections, the operator\n"
        "sets `stream = true` in the profile ([llm.profiles.<name>] of\n"
        "~/.fw-context/config.toml). configure_llm has no stream parameter.\n"
        "With stream, the client sends stream:true and reads SSE chunks, which\n"
        "keep the connection alive. Default false — non-streaming\n"
        "is sufficient for local Ollama. When false, SSE responses are still\n"
        "auto-detected and parsed as a fallback."
    ),
)

# ── Shared helpers ──────────────────────────────────────────────────────────


# ── Re-exported from .shared.context ──────────────────────────────────────────
# _db_path, _resolve_context, _quick_open_readonly, _is_stale, get_executor,
# invalidate_executor, interrupt_all — see mcp/shared/context.py


# _stale_files, _count_modified_files — re-exported from .shared.stale

# ── Background reindex ──────────────────────────────────────────────────────

# ── File-watch daemon ───────────────────────────────────────────────────────



# ── Tools (non-search) ──────────────────────────────────────────────────────


# ── Graph analytics tools ─────────────────────────────────────────────────────


# ── Shared helpers for SDK path filtering ──────────────────────────────────


# _path_matches, _build_sdk_excludes, _normalize_path_pattern — re-exported from .shared.filtering


# ── Inheritance tool ──────────────────────────────────────────────────────


# ── Pipeline-based search tools ─────────────────────────────────────────────


# _fallback_to_search_code, _fallback_to_search_code_inner — re-exported from .shared.fallback


# ── MCP tool registration (implementations in handlers/) ──────────────

# Maintenance tools are NOT wrapped with _wrap_tool — they are lightweight
# (config reads, file stats, SQLite pragma checks) and complete in <1 s.
# Wrapping them would add asyncio overhead for no benefit, and the lock
# would serialize fast queries behind slow ones (e.g., a 30 s search_bodies
# query blocking a 10 ms get_project_status check).
#
# The exception: reindex_file.  A re-parse runs libclang for each build
# that compiles the file, tens of seconds each on a large project.  Without
# the wrapper the call ran on the event loop: no notice reached the client,
# which can close the connection after about 15 s without one, and no
# other coroutine ran.  It gets no index state (annotate=False): it writes
# the index and does not answer from it.
#
# All search, call graph, symbol source, inheritance, and variable tools
# ARE wrapped — they may run for seconds to minutes (BFS traversal,
# Ollama HTTP calls, libclang re-parsing) and need progress notifications
# and the 5 s busy-rejection guard.
#
# _with_project_selector adds the `project` parameter to every tool that
# takes a project_root.  It must stay the OUTERMOST wrapper: it is the one
# that FastMCP inspects, and it reads the signature of what it wraps.
#
# _forbid_unknown_tool_arguments must run BEFORE the first registration —
# it changes the base model from which FastMCP builds each argument model.
_forbid_unknown_tool_arguments()


def _client_name_of_request() -> str | None:
    """Return ``clientInfo.name`` of the MCP client of the current request, or None.

    The name comes from the ``initialize`` request of the session.  The
    SDK keeps the request in a context variable, thus a handler on the
    event loop and a handler in a worker thread (``asyncio.to_thread``
    copies the context) read the same session.

    A call that is no MCP request (``mcp.call_tool`` of a test or of a
    script) has no session: the SDK then raises ``ValueError``, and the
    call has no client.
    """
    try:
        params = mcp.get_context().session.client_params
    except ValueError:
        return None
    return params.clientInfo.name if params is not None else None


set_client_name_reader(_client_name_of_request)

# maintenance.py
mcp.tool()(_with_project_selector(maintenance.check_dependencies))
mcp.tool()(_with_project_selector(maintenance.check_ollama))
mcp.tool()(_with_project_selector(maintenance.configure_llm))
mcp.tool()(_with_project_selector(maintenance.get_build_info))
mcp.tool()(_with_project_selector(maintenance.get_project_info))
mcp.tool()(_with_project_selector(maintenance.get_project_status))
mcp.tool()(_with_project_selector(maintenance.list_projects))
mcp.tool()(_with_project_selector(_wrap_tool(maintenance.reindex_file, annotate=False)))
mcp.tool()(_with_project_selector(maintenance.reset_index))

# search.py
mcp.tool()(_with_project_selector(_wrap_tool(search.lookup_symbol)))
mcp.tool()(_with_project_selector(_wrap_tool(search.search_code)))
mcp.tool()(_with_project_selector(_wrap_tool(search.search_bodies)))
mcp.tool()(_with_project_selector(_wrap_tool(search.search_content)))
mcp.tool()(_with_project_selector(_wrap_tool(search.semantic_search)))
mcp.tool()(_with_project_selector(_wrap_tool(search.smart_search)))

# callgraph.py
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_all_callers_recursive)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_call_path)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.get_vector_table)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_callees_recursive)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_callers)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_dead_code)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_hotspots)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_indirect_call_sites)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_indirect_targets)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_references)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.find_wrapper_callers)))
mcp.tool()(_with_project_selector(_wrap_tool(callgraph.trace_data_flow)))

# source.py
mcp.tool()(_with_project_selector(_wrap_tool(source.explain_symbol)))
mcp.tool()(_with_project_selector(_wrap_tool(source.get_file_map)))
mcp.tool()(_with_project_selector(_wrap_tool(source.get_source)))
mcp.tool()(_with_project_selector(_wrap_tool(source.get_symbol_context)))
mcp.tool()(_with_project_selector(_wrap_tool(source.read_file)))

# inheritance.py
mcp.tool()(_with_project_selector(_wrap_tool(inheritance.get_class_members)))
mcp.tool()(_with_project_selector(_wrap_tool(inheritance.get_inheritance_chain)))
mcp.tool()(_with_project_selector(_wrap_tool(inheritance.get_method_overrides)))
mcp.tool()(_with_project_selector(_wrap_tool(inheritance.get_template_instances)))

# variables.py
mcp.tool()(_with_project_selector(_wrap_tool(variables.find_variables)))

# ── MCP Resources ──────────────────────────────────────────────────────────


@mcp.resource("fw-context://stats")
def resource_stats() -> str:
    """Return a human-readable markdown summary of all indexed projects.

    Read-only. Aggregates stats from every project database found under the
    configured index directory.
    """

    projects = maintenance.list_projects()
    if not projects:
        return "No indexed projects found."
    lines = [f"# fw-context — {len(projects)} project(s)", ""]
    for p in projects:
        if "info" in p:
            lines.append(p["info"])
            continue
        if "error" in p:
            lines.append(f"- **{p.get('db', '?')}**: ERROR — {p['error']}")
            continue
        stale = "⚠ reindex_needed" if p.get("reindex_needed") else "✓ ready"
        # A project of several builds has no counts (see list_projects): a
        # sum counts shared code once for each build.
        size = (
            f"{p['symbol_count']} symbols, {p['file_count']} files"
            if p["symbol_count"] is not None else f"{p['build_count']} builds"
        )
        lines.append(
            f"- **{p['name']}** ({p['project_id']}) — {size}, "
            f"indexed {p['indexed_at']}, {stale}"
        )
    return "\n".join(lines)


@mcp.resource("fw-context://projects")
def resource_projects() -> str:
    """Return project list as a JSON string.

    Read-only. Uses the same data as ``list_projects``, serialized as
    indented JSON.
    """
    import json

    return json.dumps(maintenance.list_projects(), indent=2, ensure_ascii=False, default=str)


# ── Embedded review skill ───────────────────────────────────────────────────


def _load_skill_md() -> str | None:
    """Return the fw-review SKILL.md content, or None."""
    skill_path = _DATA_DIR / "skills" / "fw-review" / "SKILL.md"
    try:
        return skill_path.read_text(encoding="utf-8")
    except OSError:
        return None


@mcp.resource("fw-context://skills/fw-review")
def resource_embedded_review_skill() -> str:
    """Return the fw-review SKILL.md as an MCP resource.

    Read-only. Makes the embedded firmware review methodology available
    to any MCP client via a well-known resource URI."""
    content = _load_skill_md()
    if content is None:
        return "Skill not found — reinstall with 'fw-context init --force'."
    return content


# @mcp.tool()
# def fw_embedded_review() -> str:
#     """Embedded C/C++ firmware review methodology.
#
#     Read-only. Three-phase review workflow: plan → structural verification
#     (callers/callees/types) → logic review across 9 embedded-specific
#     domains (memory, concurrency, RTOS, peripherals, etc.). Call when the
#     user asks to review embedded firmware changes."""
#     return resource_embedded_review_skill()


# ── main ────────────────────────────────────────────────────────────────────


def main() -> None:
    """Start the FastMCP stdio server — entry point for the ``fw-context-mcp`` command.

    On startup:
    1. Resolves the project root and validates initialization state.
       - If project root cannot be resolved: sets a sentinel so all tools
         return a clear error (fatal — server cannot operate).
       - If project is not initialized (``fw-context init`` not run): server
         starts normally — ``get_project_status()`` returns ``not_initialized``
         so the agent can ask the operator and run init via bash.  Other
         tools raise ``ProjectNotInitializedError`` (fail-fast).
       - If project is initialized but no index exists: server starts
         normally — ``get_project_status()`` returns ``no_index`` so the
         agent can ask the operator and run index via bash.  The ping
         thread starts, thus the watcher daemon starts as soon as the
         operator creates the index.
       - If a config file cannot be used (``ConfigError``): server starts
         normally — ``get_project_status()`` returns ``config_error``, and
         the other tools give the error.  The ping thread starts, thus the
         watcher daemon starts when the operator corrects the file.
    2. When ready, pre-marks the database as integrity-checked.
    3. Ensures the persistent watcher daemon is running for the project
       (spawns it if this is the first MCP server).
    4. Starts a ping thread that keeps the daemon alive, and that
       spawns the daemon again when a ping gets no answer.

    Before step 1, it starts the background check for a newer release
    (:mod:`fw_context_mcp.version_check`).  The check needs no project,
    thus it starts before the first path that goes to ``mcp.run()``.

    **Why progressive startup?**  The server must NOT exit when the
    project is not initialized or has no index.  The whole point of
    ``get_project_status()`` returning ``not_initialized`` / ``no_index``
    is so the agent can ask the operator and run the corresponding
    command via bash.  An early exit would make the tools disappear from
    the agent's context, breaking the guided setup flow.
    """
    from ..utils import use_utf8_stdio

    # The log on stderr only: the stdio transport writes the binary stdout.
    use_utf8_stdio(stdout=False)
    log.info("fw-context MCP server starting")

    # Phase 0: ask PyPI for a newer release in a daemon thread.  The thread
    # writes a state file that get_project_status reads, thus no tool waits
    # for the network.  load_update_settings reads one file of the global
    # config, and not the full config: see its docstring.
    try:
        from ..config.settings import load_update_settings
        from ..version_check import start_update_check
        start_update_check(load_update_settings().check)
    except RuntimeError:
        # Thread.start() raises RuntimeError when the interpreter cannot
        # start a thread.  The server must start without the check.
        log.exception("Update check startup failed — get_project_status reports no newer release")

    # Phase 1: pre-populate the project-ready cache with a one-shot check.
    # _check_server_ready() raises RuntimeError when the project isn't
    # ready — we catch it here so the server can still start (tools will
    try:
        _check_server_ready()
    except RuntimeError as exc:
        log.info("Project not ready at startup: %s", exc)
    except ConfigError as exc:
        # The server must start: each tool then gives this error.
        log.error("A config file cannot be used: %s", exc)

    # Phase 2: fast dependency pre-flight — warn on degraded deps, never exit.
    # Missing optional dependencies (e.g., nvidia-smi for GPU detection) are
    # non-fatal.  The server starts with reduced functionality.
    try:
        from ..deps import run_preflight
        for r in run_preflight():
            if r.status != "ok":
                log.warning("[%s] %s: %s", r.status.upper(), r.name, r.message)
                if r.fix_cmd:
                    log.warning("  fix: %s", r.fix_cmd)
    except Exception:
        log.debug("Dependency pre-flight skipped", exc_info=True)

    # Phase 3: if the project IS ready, pre-mark integrity check and ensure
    # daemon.  If not ready, skip to mcp.run() — tools will report status
    # via get_project_status().
    try:
        root = resolve_project_root(None)
    except OSError:
        log.exception("Failed to resolve project root for daemon setup")
        mcp.run()
        return

    try:
        from ..config import derive_project_id
        from ..config import load as load_config
        from ..config.settings import ProjectNotInitializedError
        project_id = derive_project_id(root)
        cfg = load_config(project_root=root)
    except ProjectNotInitializedError:
        log.info("Project not initialized at %s — get_project_status() will report not_initialized", root)
        # The ping thread, as for a project without an index: the operator
        # runs `fw-context init` and `fw-context index` while this server
        # runs, and only the thread then starts the watcher daemon.  The
        # thread survives the error of a project that is not initialized
        # (ProjectNotInitializedError is a RuntimeError).
        try:
            _start_ping_thread(root)
        except (RuntimeError, OSError):
            log.exception("Ping thread startup failed — no automatic reindex until the server restarts")
        mcp.run()
        return
    except ConfigError as exc:
        # NOT the path of a project that is not initialized: that one tells
        # the caller to run `fw-context init`, which wrote a new project ID
        # over the file.  get_project_status() gives "config_error", and the
        # other tools give the error.  The ping thread starts the watcher
        # when the operator corrects the file.
        log.error("A config file cannot be used: %s — each tool gives this error", exc)
        try:
            _start_ping_thread(root)
        except (RuntimeError, OSError):
            log.exception("Ping thread startup failed — no automatic reindex until the server restarts")
        mcp.run()
        return

    # Check 2: does the index database exist?
    # If not, we DON'T set the sentinel — the server starts normally so
    # that get_project_status() can return status="no_index", allowing the
    # agent to ask the operator and run `fw-context index` via bash.
    db_path = cfg.index.db_dir / project_id / "index.db"
    if not db_path.exists():
        log.info("No index found at %s — get_project_status() will report no_index", db_path)
        # The ping thread starts even when no index exists.  The thread
        # calls _ensure_daemon_running every PING_INTERVAL seconds, thus
        # the watcher starts when the operator runs `fw-context index`.
        # WHY this is necessary: this function is the only place that
        # spawns the daemon at server startup.  A server that starts
        # BEFORE the first index gets no watcher, and no background
        # reindex runs for the full life of that server.
        try:
            _start_ping_thread(root)
        except (RuntimeError, OSError):
            log.exception("Ping thread startup failed — no automatic reindex until the server restarts")
        mcp.run()
        return

    # Project is ready.  No step of the startup and no query tool does an
    # integrity check of the database: the check reads the full database
    # file, and on a large database the MCP client then times out during
    # tool discovery, so the fw-context tools never appear.  `open_db` of
    # the index run checks the database, and so does `reset_index`.  A
    # query that reads a damaged page gets the error of SQLite.

    try:
        _ensure_daemon_running(root)
        _start_ping_thread(root)
    except (RuntimeError, OSError):
        log.exception("Background service startup failed — auto-reindex and file watching unavailable")

    mcp.run()


def _start_ping_thread(root: Path) -> None:
    """Start a daemon thread that pings the watcher daemon every 15 s.

    **Why a separate thread?**  The ping loop is a blocking infinite loop
    with ``time.sleep``.  Running it on the event loop (``asyncio.sleep``)
    would add one more coroutine competing for the same executor.  A
    daemon thread is simpler — it runs independently and dies with the
    process.

    **Why ping?**  The watcher daemon is a separate process that the
    first MCP server spawns.  If the daemon stops (OOM, segfault,
    manual kill), file watching stops without a message.  A failed ping
    is the only signal that an MCP server gets, thus the loop calls
    ``_ensure_daemon_running`` to start the daemon again.

    **Two failure modes, one recovery.**  A ping fails when the daemon
    stopped, and also when no daemon was ever spawned.  The second case
    occurs when the server starts before the project has an index.
    ``_ensure_daemon_running`` corrects the two cases.  Its only
    precondition is an ``index.db`` file that exists.  It spawns a
    daemon only when no daemon holds ``watcher.lock``.  Two MCP servers
    can spawn a daemon at the same time: each daemon tries the lock with
    no wait, the first one runs, and the other one exits before it
    writes a file.  Thus one daemon runs.
    """
    import threading
    import time

    from .daemon import PING_INTERVAL, ping_daemon

    def _ping_loop() -> None:
        while True:
            time.sleep(PING_INTERVAL)
            try:
                if ping_daemon(root):
                    continue
                log.debug("Daemon ping failed — the ping thread spawns a new watcher daemon")
                _ensure_daemon_running(root)
            except (RuntimeError, OSError, ConfigError):
                # RuntimeError — the project is not initialized, or it
                # has no index yet.  _db_path() raises it through
                # _check_server_ready().  ConfigError — a config file is
                # not valid, also for one tick while the user edits it.
                # The states are temporary, because the operator can
                # still run init or index, or correct the file.  The loop
                # must stay alive and try again on the next tick.
                log.debug("Could not start the watcher daemon", exc_info=True)

    # daemon=True: killed on process exit — no explicit stop mechanism needed
    t = threading.Thread(target=_ping_loop, daemon=True, name="fw-context-ping")
    t.start()
    log.debug("Daemon ping thread started for %s", root)

