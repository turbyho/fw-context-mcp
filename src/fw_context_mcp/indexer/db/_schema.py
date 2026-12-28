"""Database schema definitions, migrations, and data backfills for fw-context-mcp.

This module defines the complete SQLite schema for the project index.
It handles three concerns that are usually split across separate modules:

1. **DDL**: CREATE TABLE/INDEX/TRIGGER statements in ``_SCHEMA``.
2. **Migration**: Column additions in ``_MIGRATION_ADD_COLUMNS`` and
   complex backfills in ``_run_data_migrations()``.
3. **Self-healing**: Critical-table re-creation and migration re-application
   on every connection open — the database must survive interrupted builds
   and partial schema upgrades.

── Schema versioning strategy ──

The schema version (``CURRENT_SCHEMA_VERSION``) is NOT a hand-maintained
integer.  It is a SHA-256 fingerprint of every CREATE TABLE column name
and every ALTER TABLE ADD COLUMN statement.  When a developer adds a new
column to ``_MIGRATION_ADD_COLUMNS``, the fingerprint changes automatically.
This eliminates the "forgot to bump the version constant" defect class.

── Table design rationale ──

Each table and index exists for a specific purpose.  The comments below
each CREATE statement explain:

- **Why the table exists** — the problem it solves for callers.
- **Why these column types** — TEXT over BLOB, INTEGER booleans, etc.
- **Why these indexes** — the query patterns each index accelerates.
- **UNIQUE constraints** — what constitutes a duplicate row and why.

── Migration strategy ──

Column additions are idempotent ALTER TABLE ADD COLUMN statements, and
``open_db()`` runs them on each open.  The complex data backfills (FTS5
rebuild, deduplication, composite PK upgrade) run when the schema version
of the database differs from ``CURRENT_SCHEMA_VERSION`` (a hash without a
direction, thus any difference).  Each step is idempotent, thus a database
that another fw-context version last opened is brought to the current
schema on first use.

Note: SQL DEFAULT (datetime('now')) captures per-row INSERT timestamps.
Rows inserted in the same transaction may share identical timestamps —
this is expected and harmless.  Use first_indexed_at for the earliest event.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3

log = logging.getLogger(__name__)

__all__ = [
    "CURRENT_ROW_FORMAT",
    "CURRENT_SCHEMA_VERSION",
    "ROW_FORMAT_PAIRED_WITH",
    "_ensure_column",
    "missing_columns",
    "row_format_effect",
    "row_format_is_newer",
    "row_format_is_older",
]

# Which MEANING the stored text of a build carries.  Bump it when the same
# columns start to hold different text, and the staleness check then asks
# every index for one reindex.
#
# CURRENT_SCHEMA_VERSION cannot serve this purpose: it is a hash of the
# column set, thus it moves only when a column appears or goes.
#
# /1 — files.content and symbols.source hold only the lines that the
#      preprocessor took.  Before it, both held every #ifdef branch, thus
#      dead code reached every tool as live code.
# /2 — files.content holds the comments and the preprocessor directives of
#      every file.  Before it, one line was kept for each token — the line
#      the token starts on — and a header carried no token at all.  A block
#      comment thus lost its closing marker, and a reader took the live code
#      below it as commented out.
# /3 — three columns that carried a constant now carry an answer, and a
#      fourth column no longer carries two things at once.
#      `symbols.source` holds a definition that begins and ends on ONE line:
#      before it, every inline accessor of a header had an empty body and
#      search_bodies could not reach it (1102 such definitions in one index).
#      `macros.is_function_like` says whether a macro takes arguments:
#      before it, 0 of 734 386 macros over six indexes were marked, although
#      453 256 of them opened with a parameter list.  `symbols.template_usr`
#      links an instance to its template: before it, 11 934 templates had 0
#      instances, thus get_template_instances could never answer.
#      Those three came from a libclang call that the pinned binding does
#      not have, and a broad `except` made each absence a silent default.
#      `macros.value` now holds the replacement text ALONE; the parameter
#      list moved to `macros.params`.  Before it the two were one string —
#      one macro of an SDK read `( expr ) do { … }` — and neither could be
#      read out of it.
# /4 — a build with a GCC compiler is parsed with the system headers and
#      the predefined macros that its own driver gives.  Before it, a target
#      that libclang has no backend for (xtensa) was parsed as the HOST: 252
#      of 757 files of an ESP32 index came from /usr/include, and
#      `#if __XTENSA__` read as false.  An AVR build had the same fault, and
#      an ARM build saw `__GNUC__` 4, thus a header that requires GCC 6.3
#      stopped with `#error`.  `macros.expanded_value` comes from the same
#      flags, and it was empty for every ESP32 macro.
# /5 — `files.content` of each file that only assembly units read holds the
#      directives, and no line of a skipped branch: it comes from the
#      preprocessor record of libclang.  A file that a C unit also reads
#      keeps the text of the C path.  Before it, the assembly pass wrote the
#      `clang -E` view over the C text.  In one Zephyr image, 11 587 `#define` lines of
#      the devicetree header were blank, thus `search_content` could not
#      find a devicetree macro, and a header of the architecture read as
#      blank lines.
# /6 — `refs` holds no call edge that a name gave: no call edge from the
#      text of a comment, an inactive line or a definition line, none to a
#      method of the class of the caller instead of the receiver, and none
#      to every constructor of a type.  Each constructor edge goes to the
#      constructor that the compiler selected.  Before it, on a real index,
#      50 of 51 callers of one driver method were calls of an AT parser
#      method of the same name.  The row of the main file of each unit
#      also holds the error diagnostics of its parse (`files.parse_*`).
#      Before it, those columns did not exist, and their default 0 is not
#      "no error".
# /7 — the rows come from libclang 22 (libclang-ng) with the compiler headers
#      of clang 22.  Before it, libclang 18 parsed: its binding raised
#      ValueError for the C++20 cursor kinds that it did not know (155, a
#      parenthesized aggregate initialization), and each
#      ``__malloc__(dealloc)`` attribute of a Zephyr header was an error
#      (5715 errors in 7 images of one project, measured 2026-10-24).
# /8 — a row of `refs` is one reference site of one caller: the column
#      (`from_col`) separates two calls on one line, the slot is in the key,
#      and `origins` records each analysis that found the site.  Before it,
#      two calls on one line were one row, two slots of one function inside
#      a body were one row, and nothing said which edges came from a name.
# /9 — the edges of templates: an edge to an implicit template instance goes
#      to the template (the instance is no symbol), and a call in the body of
#      an instance that a dependent type resolves is an edge of the template
#      (origins INSTANTIATION, the units that found it in ref_producers).
#      Before it, 14 to 19 % of the call edges of a C++ project went to a USR
#      that is no symbol, and a dependent call had no edge.
# /10 — each symbol that a linker can resolve has its link name
#      (`symbols.link_name`), and a name that an assembly unit writes (a
#      vector slot, an alias) is resolved by it.  Before it, a C++ method or
#      a `static` function with the same name could be the target, and `main`
#      of C++ (USR `c:@F@main#`) was found only by its plain name.
# /11 — no reference comes from a name: the scan of the tokens and of the
#      source text is gone, with the origin `text` (bit 2).  The slot facts
#      also come from the bodies of the template instances (column `unit`
#      of the slot tables).  Before it, 47 of 67 references that only the
#      text gave were false (a return type on a definition line, commented
#      code), and an address in a template body had no slot fact.
# /12 — the table `overrides` comes from the compiler, and the parse of a
#      unit writes the rows of its methods.  A slot fact follows a function
#      that the code stores as an integer or a `void *` (the place is the
#      slot), and a slot that code out of the build writes escapes
#      (OUTSIDE).  Before it, a match of names and of signature text gave
#      `overrides`: an override through a type alias, or of a member of a
#      class template instance, had no row.  A cast to an integer or to
#      `void *` was an escape, thus each call of the read value got every
#      function of its type.
# /13 — a reference to a `static` function names the USR of its symbol, also
#      from a unit of the other language: clang gives such a function of a
#      header one USR in C and an other in C++ (`internal_decls`).  Before
#      it, 1195 calls of an Mbed project and 305 of an STM32 project named a
#      USR that is no symbol.
# /14 — the USR of a symbol with no external name (a `static` function or
#      variable, a local, a macro) names its file by a key of the path
#      (`c:drv.c~3fa9c2e1@F@isr`, `_usr.file_key`).  Before it, the USR held
#      the base name of the file, thus two files of one base name in two
#      directories gave one symbol for two (the two `fatal.c` of Zephyr).
# /15 — the USR of an anonymous type, and of each member and constant of it,
#      holds the place of its declaration (`c:@Ea@ST_IDLE~sm.c~<hash>:12:1`).
#      Before it, two anonymous enums of two files with one first constant,
#      two structs that two typedefs of one name name, and two anonymous
#      unions of one struct were one symbol, and two lambdas of the scope of
#      one file gave one `operator()`.
# /16 — the USR of a named type with a definition, and of each member, method
#      and constant of it, holds the place of the definition
#      (`c:@S@config~drv.c~<hash>:3:8`), and a typedef at the scope of a file
#      or namespace has no file and a key of its target
#      (`c:@T@word_t~<hash>`).  Before it, two types of one name in two
#      files were one symbol, and the order of the includes decided the
#      file in the USR of a typedef.  A C++ type with two places in files
#      that C++ units read (a copy of a header) stays one type: the ODR
#      makes it one, and its USR leaves out the marks (`_odr.py`).
# /17 — the key of a file (`files.path`, the manifest, `header_owners`, and
#      the file key in the USR of a symbol with no external name) is the
#      key of `path_key`: "/" on each system and the case of the disk.
#      Before it, a key on Windows held a backslash, and a key on macOS held
#      the case that the build or an `#include` wrote, thus one file could have
#      two rows and a static symbol two USRs.  `files.is_project` follows
#      `sdk_detect.classify_key`: a relative project pattern (`src/%`)
#      marked a vendor file outside the root (`.../framework-x/src/foo.h`)
#      as a file of the project, and no run lowers that mark.
#      `macros.expanded_values` holds the definition of the name at the end
#      of each unit that reads the file of the row.  Before it, the last
#      unit of the run wrote its definition into each row of the name, also
#      of a header that it does not read.
# /18 — the slot facts hold the initializer that a macro argument gives
#      (`REGISTER(m, { id, run })`), and `refs` holds a call by a name in
#      parentheses (`(fn)(x)`) as a call.  Before it, the callback of such a
#      declaration had no slot, an indirect call in such an argument was
#      missing, and `(fn)(x)` was an address that the code takes: a function
#      that the build calls was "possibly dead".
CURRENT_ROW_FORMAT = "fw-context-rows/18"

# The config-hash format that was current when CURRENT_ROW_FORMAT last moved.
#
# WHY this constant exists: a bump of CURRENT_ROW_FORMAT alone does not
# rewrite one row.  The staleness check asks for a reindex, but that run
# mints no new build config, and the content pass skips every file that
# already holds text.  `_step_finalize_manifest` then stamps the NEW format
# over rows that still hold the OLD text, and the check goes quiet for good
# over an index that answers with dead code.
#
# A new config hash is what really rewrites the rows: it leaves no row for
# the build, thus a plain `fw-context index` writes every file and every
# body again.  The two must therefore move together, and
# `test_row_format_invalidation.py` fails when only one of them does.
ROW_FORMAT_PAIRED_WITH = "fw-context-cc/20"


def _row_format_number(value: str) -> int | None:
    """Give the ordinal of a row format, or None when it has no readable one."""
    prefix, _, number = value.rpartition("/")
    if prefix != "fw-context-rows" or not number.isdigit():
        return None
    return int(number)


def row_format_is_older(stored: str) -> bool:
    """Say whether *stored* text carries an OLDER meaning than this version reads.

    Only this direction asks for a reindex, and the index run repairs it: the
    indexer writes the current format over the old rows.

    An absent format and a format this version cannot read both answer True.
    That is the safe direction — a reindex costs one run, and text of an
    unknown meaning costs every answer that quotes it.
    """
    stored_number = _row_format_number(stored)
    current_number = _row_format_number(CURRENT_ROW_FORMAT)
    if stored_number is None or current_number is None:
        return stored != CURRENT_ROW_FORMAT
    return stored_number < current_number


#: What an index of each row format gets wrong, keyed by the LAST ordinal
#: that still has the fault.  The reader of a stale index has to know what
#: its answers are worth, and a version string alone does not say.
#:
#: WHY this is a table and not one sentence: the faults are OPPOSITE.  The
#: oldest text HOLDS code that never compiles, while the text one generation
#: below this one ANSWERS LESS than it should.  A single fixed sentence
#: described the first alone, thus every bump after it made the reason lie.
_ROW_FORMAT_FAULTS: tuple[tuple[int, str], ...] = (
    (0, "the stored text keeps inactive #ifdef branches, thus a body or a "
        "file can show code that does not compile"),
    (1, "a block comment in the stored text of a file lost its closing "
        "marker, thus live code below it reads as commented out"),
    (2, "the stored rows answer less than they should: a definition that "
        "begins and ends on one line has no body, no macro is marked "
        "function-like, no instance links to its template, and the value "
        "of a macro holds its parameter list glued to its replacement text"),
    (3, "a build with a GCC compiler was parsed with guessed toolchain "
        "headers and the macros of clang: an ESP32 or AVR index holds host "
        "headers from /usr/include and takes the #if branches of the host, "
        "an ARM index saw __GNUC__ 4, and the expanded value of a macro can "
        "be empty"),
    (4, "the stored text of each file that an assembly unit reads has blank "
        "directive lines, a short skipped block reads as live code, and a "
        "header that C code also reads lost its C-only lines: search_content "
        "and read_file can miss a #define or #include there"),
    (5, "the call graph holds edges that came from names in the text: calls "
        "in comments and on inactive lines, a method of the class of the "
        "caller instead of the method of the receiver, and an edge to every "
        "constructor of a type, thus find_callers and the call paths can "
        "name callers that do not call; and the index did not record the "
        "parse errors of its units"),
    (6, "libclang 18 parsed the index: its binding did not know the "
        "C++20 cursor kind of a parenthesized aggregate initialization, and each "
        "__malloc__(dealloc) attribute of a Zephyr header was a parse error"),
    (7, "two calls of one function on one line are one row of the call "
        "graph, two slots of one function inside a body are one row, and no "
        "row says which analysis found the edge (origins), thus an edge from "
        "a name in the text reads as a fact of the compiler"),
    (8, "an edge to a template instance goes to the instance, which is no "
        "symbol, thus find_callers of the template misses it, and a call in "
        "a template body that a dependent type resolves has no edge"),
    (9, "a symbol has no link name, thus a vector slot or an alias of "
        "assembly can reach a C++ method or a static function with the same "
        "name, get_vector_table can say unhandled for an interrupt that C "
        "services, a slot of a table in C stays on the declaration in a "
        "header, and no slot names the weak stub that its handler replaced"),
    (10, "some references came from a name in the source text (a return "
         "type on a definition line, commented code), and an address that "
         "a template body takes has no slot fact, thus its indirect calls "
         "have no edge"),
    (11, "the method overrides came from a match of names and signature "
         "text, thus an override through a type alias or of a template "
         "instance member is missing, and a function pointer cast to an "
         "integer or void * gave each indirect call of its type an edge to it"),
    (12, "a call from a C unit to a static function of a header that a C++ "
         "unit indexed (or back) names a USR that is no symbol, thus "
         "find_callers and the call paths miss it"),
    (13, "two static functions or variables of one name in two files of one "
         "base name (two fatal.c in two directories) are one symbol, with one "
         "body and the references of the two"),
    (14, "two anonymous enums of two files with one first constant, two "
         "structs that two typedefs of one name name, and two anonymous unions "
         "of one struct are one symbol, with the constants or the fields of "
         "the two; two lambdas of the scope of one file give one operator()"),
    (15, "two types of one name in two files (two drivers that each define "
         "struct config) are one symbol, with the members of the two, and the "
         "order of the includes decides which symbol a typedef that two "
         "headers declare is"),
    (16, "a key of a file can hold the case that the build wrote (macOS) or "
         "a backslash (Windows), thus one file can have two rows and a static "
         "symbol two USRs, and a vendor file outside the root can be marked as "
         "a file of the project, thus project_only answers can hold vendor code; "
         "and the expanded value of a macro is the definition at the end of the "
         "last unit of the run, also of a unit that does not read its file"),
    (17, "a function that a macro argument stores (a callback of a plug-in, "
         "a Zephyr device or shell command) has no slot, an indirect call in "
         "such an argument is missing, and a call by a name in parentheses is "
         "an address, thus find_dead_code can give a live function as "
         "possibly dead"),
)


def row_format_effect(stored: str) -> str:
    """Say what an index whose text carries *stored* gets wrong.

    The answer names the OLDEST fault the text still has, because that is
    the one that misleads the reader most.  Text of an unreadable or absent
    format gets the oldest answer for the same reason: nothing says it is
    free of any fault.
    """
    number = _row_format_number(stored)
    for last_faulty, effect in _ROW_FORMAT_FAULTS:
        if number is None or number <= last_faulty:
            return effect
    return "the stored rows carry a meaning this version does not describe"


def row_format_is_newer(stored: str) -> bool:
    """Say whether *stored* text carries a NEWER meaning than this version reads.

    WHY this direction needs an answer of its own: a reindex cannot repair
    it.  The index is the correct one and the READER is the old one, thus the
    indexer writes the same new format again and the mismatch stays.  A
    staleness check that asked for a reindex here put a daemon into a loop:
    reindex, mismatch, reindex.

    The repair is to restart the LLM client — Claude Code, opencode, and
    every other one.  The MCP server is a child process of that client, thus
    it cannot restart alone.
    """
    stored_number = _row_format_number(stored)
    current_number = _row_format_number(CURRENT_ROW_FORMAT)
    if stored_number is None or current_number is None:
        return False
    return stored_number > current_number


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, type_def: str) -> None:
    """Add a column to a table if it does not exist (idempotent).

    Used as a guard in functions that write to migrated columns.  SQLite
    runs ALTER TABLE in the transaction that is open, thus the column
    becomes durable with the COMMIT of the caller, and a ROLLBACK removes
    it again.  Without an open transaction the statement commits at once.

    Why this exists: a migration may have run for project A's database
    but not project B's.  Rather than track per-project migration state,
    each write-path checks whether the column exists and adds it if not.
    This is cheaper than a full schema-version check on every write.
    """
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {type_def}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise


def _ensure_migrated_columns(conn: sqlite3.Connection) -> None:
    """Apply all ALTER TABLE ADD COLUMN migrations (idempotent).

    Runs on every ``open_db()`` call, not only when the schema version is
    out of date.  This handles cases where the version was stamped but
    individual migrations were skipped or interrupted (power loss, killed
    process, partial upgrade).

    Why a fast path: on a fully migrated database this returns in
    sub-milliseconds because PRAGMA table_info is read-only and cached
    by SQLite.  The write transaction is only entered when columns are
    actually missing — avoiding contention on the write lock.
    """
    # Fast path — read-only, no write lock.
    for table, expected in _MIGRATED_COLUMNS.items():
        actual = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not expected.issubset(actual):
            break
    else:
        return  # all columns present

    # Slow path — some columns missing, apply migrations.
    for stmt in _MIGRATION_ADD_COLUMNS:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e) and "no such table" not in str(e):
                raise

def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """Check whether a table exists in the database.

    Why a separate function: several migration paths need to check for
    optional tables (embeddings, llm_analysis) that may not exist in
    indexes built before those features were added.  Using sqlite_master
    directly each time would duplicate the query pattern.
    """
    result = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return result is not None


def _parse_expected_columns(schema_sql: str, migration_statements: list[str]) -> dict[str, set[str]]:
    """Extract table→column mapping from CREATE and ALTER TABLE statements.

    Parses ``_SCHEMA`` for ``CREATE TABLE ... (col1, col2, ...)`` and the
    migration list for ``ALTER TABLE t ADD COLUMN c``.

    Why regex-based parsing instead of SQLite introspection: the function
    must derive the schema fingerprint BEFORE the database exists — it runs
    against the source strings themselves.  SQLite introspection would
    require an actual database file to query.

    Why virtual tables are excluded: they are rebuilt on every connection
    open, so their columns are not part of the structural fingerprint.
    """
    tables: dict[str, set[str]] = {}

    # Parse CREATE TABLE statements from _SCHEMA
    for match in re.finditer(
        r"CREATE TABLE.*?(\w+)\s*\((.*?)\);",
        schema_sql,
        re.DOTALL | re.IGNORECASE,
    ):
        table = match.group(1)
        if table.startswith("idx_"):
            continue
        body = match.group(2)
        cols: set[str] = set()
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("--"):
                continue
            col_name = line.split()[0].strip()
            if not col_name:
                continue
            if col_name.upper() in (
                "PRIMARY",
                "UNIQUE",
                "FOREIGN",
                "CHECK",
                "CONSTRAINT",
            ):
                continue
            if col_name.upper().startswith("UNIQUE"):
                continue  # UNIQUE(col, ...) constraint, not a column
            cols.add(col_name)
        tables[table] = cols

    # Parse ALTER TABLE ADD COLUMN from migration statements
    for stmt in migration_statements:
        alt_match = re.match(
            r"ALTER TABLE (\w+) ADD COLUMN (\w+)",
            stmt.strip(),
            re.IGNORECASE,
        )
        if alt_match:
            table, col = alt_match.group(1), alt_match.group(2)
            tables.setdefault(table, set()).add(col)

    return tables


def _derive_schema_version(
    schema_sql: str,
    migration_statements: list[str],
) -> int:
    """Compute a stable fingerprint of the full database schema.

    Derived from the actual ``_SCHEMA`` and ALTER TABLE migrations
    — NOT a hand-maintained integer.  When a developer adds an
    ALTER TABLE to ``_MIGRATION_ADD_COLUMNS``, the fingerprint
    changes automatically.

    Why SHA-256 instead of a sequential integer: eliminates the human
    error of forgetting to bump the version.  Two developers adding
    migrations to different branches will produce different fingerprints,
    which triggers a full reindex instead of silent schema drift.

    The result lies above ``_RELEASED_SCHEMA_VERSION_MAX`` and at most
    ``0x7FFFFFFF``, to fit in a signed 32-bit SQLite INTEGER.  WHY above:
    a release from v0.8.2 to v0.35.0 migrates an index only when the
    version of the index is smaller than its own (``<``).  An older
    fw-context that opens an index of this version (an MCP server that the
    client did not restart) then only stamps it, or leaves the stamp
    (v0.8.2 to v0.24 add only empty tables of their own).  Its migration
    made the old key of ``refs`` again, and its deduplication deleted the
    rows of two calls on one line, which this version keeps.
    """

    tables = _parse_expected_columns(schema_sql, migration_statements)
    canonical = "".join(f"{table}:{','.join(sorted(cols))};" for table, cols in sorted(tables.items()))
    digest = int.from_bytes(hashlib.sha256(canonical.encode()).digest()[:4], "big")
    return _RELEASED_SCHEMA_VERSION_MAX + 1 + digest % (0x7FFFFFFF - _RELEASED_SCHEMA_VERSION_MAX)


#: The highest schema version of a release that compares the version of an
#: index with ``<`` (v0.12.0).  Measured over each tag from v0.1.1 to
#: v0.35.0: each tag extracted with `git archive`, and its
#: ``CURRENT_SCHEMA_VERSION`` and the comparison of ``open_db`` read.
#: v0.4.0 to v0.8.1 migrate at each open, whatever the version, and do not
#: change ``refs``.  A new release keeps this value: its versions lie above
#: it already.
_RELEASED_SCHEMA_VERSION_MAX = 2016954547


# Simple add-column migrations — run idempotently and feed into the schema
# fingerprint.  Add new ALTER TABLE statements here and CURRENT_SCHEMA_VERSION
# changes automatically.  (Complex migrations with backfill logic live inline in
# open_db() — their ALTER TABLE must also be listed here so the fingerprint
# stays accurate.)
_MIGRATION_ADD_COLUMNS = [
    "ALTER TABLE files ADD COLUMN mtime REAL NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN end_line INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN file_path TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN name_tokens TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN enum_value INTEGER",
    "ALTER TABLE symbols ADD COLUMN summary TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN inputs TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN outputs TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN is_virtual INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN is_pure_virtual INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN parent_usr TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN is_template INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN template_usr TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE symbols ADD COLUMN is_project INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE symbols ADD COLUMN pagerank REAL NOT NULL DEFAULT 0.0",
    "ALTER TABLE symbols ADD COLUMN source TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE llm_analysis ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN embedding_dim INTEGER",
    "ALTER TABLE files ADD COLUMN content TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE files ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE files ADD COLUMN source_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE files ADD COLUMN flags_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN manifest_verification TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE build_configs ADD COLUMN description TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN first_indexed_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN analyze_vendor INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE files ADD COLUMN is_project INTEGER NOT NULL DEFAULT 0",
    # Multi-variant / multi-image build identity.  variant='' image='' board=''
    # for single-project builds (backward-compatible defaults).
    "ALTER TABLE build_configs ADD COLUMN variant TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN image TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE build_configs ADD COLUMN board TEXT NOT NULL DEFAULT ''",
    # Incremental re-embedding: content-addressable hash of the fields that
    # feed an embedding description.  Lets _build_embeddings skip unchanged
    # symbols instead of re-embedding the whole index on every `fw-context index`.
    "ALTER TABLE embeddings ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''",
    # Weakness of a definition.  A `.weak` symbol is one the linker drops
    # as soon as a strong definition of the same name exists, and the
    # vector table cannot be resolved without knowing which is which:
    # measured, ten slots across two projects reached no handler because
    # a CMSIS startup and an RTOS both defined the core exceptions and
    # the index saw no difference between them.
    "ALTER TABLE symbols ADD COLUMN is_weak INTEGER NOT NULL DEFAULT 0",
    # Position of a vector table slot, counting from zero and counting
    # the reserved entries.  Meaningful for ref_kind='vector' and
    # 'vector_data'; NULL everywhere else except 'runtime_vector', where
    # it is the IRQ NUMBER rather than a position — see the column
    # comment on refs.slot_index below.  What a position MEANS is
    # architecture knowledge the index deliberately does not decide: on
    # Cortex-M slot 15 is SysTick and 16+n is external IRQ n, on arm64 it
    # selects an exception class.  The position is a fact of the file.
    "ALTER TABLE refs ADD COLUMN slot_index INTEGER",
    # The column of a reference site and the analyses that found it (see
    # the table comment of refs).
    "ALTER TABLE refs ADD COLUMN from_col INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE refs ADD COLUMN origins INTEGER NOT NULL DEFAULT 0",
    # The entry point the linker script names with `ENTRY()`.  It belongs to
    # the build and not to a file, thus a column here rather than a symbol
    # row: a Cortex-M build says `ENTRY(Reset_Handler)` and a Zephyr build
    # says `ENTRY("__start")`, and neither fact is a property of any one
    # translation unit.  Empty when no script of the build names one.
    "ALTER TABLE build_configs ADD COLUMN entry_point TEXT NOT NULL DEFAULT ''",
    # Records CURRENT_ROW_FORMAT — which meaning the stored text carries.
    # See the comment on the column in _SCHEMA.  This column needs no
    # _schema_bump_ marker of its own: it is a real column, thus it moves
    # CURRENT_SCHEMA_VERSION by itself, and every existing index therefore
    # asks for the one reindex that fills it.
    "ALTER TABLE build_configs ADD COLUMN row_format TEXT NOT NULL DEFAULT ''",
    # The parameter list of a function-like macro, separated from its
    # replacement text.  Both used to live in `macros.value`, glued into one
    # string, thus neither could be read out of it.  A real column moves
    # CURRENT_SCHEMA_VERSION by itself and needs no _schema_bump_ marker.
    "ALTER TABLE macros ADD COLUMN params TEXT NOT NULL DEFAULT ''",
    # The error diagnostics of the parse of the unit whose main file the row
    # is: count, fatal (0/1), and the first error.  A header row keeps 0.
    "ALTER TABLE files ADD COLUMN parse_errors INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE files ADD COLUMN parse_fatal INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE files ADD COLUMN parse_first_error TEXT NOT NULL DEFAULT ''",
    # The name the linker resolves to the symbol (see the column in _SCHEMA).
    "ALTER TABLE symbols ADD COLUMN link_name TEXT NOT NULL DEFAULT ''",
    # The operator() of an "object" site (see the table in _SCHEMA).
    "ALTER TABLE slot_sites ADD COLUMN callee TEXT NOT NULL DEFAULT ''",
    # A C tentative definition (see the column in _SCHEMA).
    "ALTER TABLE symbols ADD COLUMN is_tentative INTEGER NOT NULL DEFAULT 0",
    # The listing that gave a slot fact of a template instance (see the
    # tables in _SCHEMA).
    "ALTER TABLE slot_sources ADD COLUMN unit TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE slot_flows ADD COLUMN unit TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE slot_sites ADD COLUMN unit TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE slot_arguments ADD COLUMN unit TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE slot_escapes ADD COLUMN unit TEXT NOT NULL DEFAULT ''",
    # The definition of the name of a macro row at the end of each unit that
    # reads its file (see the column in _SCHEMA).  A real column moves
    # CURRENT_SCHEMA_VERSION by itself.
    "ALTER TABLE macros ADD COLUMN expanded_values TEXT NOT NULL DEFAULT ''",
    # Schema version bump — DO NOT REMOVE. When adding new migration steps after this
    # column, also add a NEW ALTER TABLE … ADD COLUMN _schema_bump_… line. The hash
    # of _MIGRATION_ADD_COLUMNS drives CURRENT_SCHEMA_VERSION.
    "ALTER TABLE build_configs ADD COLUMN _schema_bump_emb_chunk_idx INTEGER NOT NULL DEFAULT 0"  # schema version bump marker,
]

# Pre-computed {table: {columns}} from _MIGRATION_ADD_COLUMNS.
# Used by _ensure_migrated_columns() for a fast read-only check that
# skips the write transaction when all columns already exist.
_MIGRATED_COLUMNS: dict[str, set[str]] = {}
for _stmt in _MIGRATION_ADD_COLUMNS:
    _m = re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", _stmt, re.IGNORECASE)
    if _m:
        _MIGRATED_COLUMNS.setdefault(_m.group(1), set()).add(_m.group(2))

_SCHEMA = """
-- ── projects: multi-project registry ────────────────────────────────────
-- Each row is one indexed project.  Separate from build_configs so a single
-- project root can be re-indexed under different configs without duplicating
-- the project identity.  TEXT PRIMARY KEY (UUID4) avoids autoincrement
-- conflicts when merging databases.
CREATE TABLE IF NOT EXISTS projects (
    project_id   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    root_path    TEXT NOT NULL
);

-- ── build_configs: one row per indexing run ─────────────────────────────
-- config_hash is a content-addressable fingerprint of the build configuration
-- (compile_commands.json path + compiler flags).  This lets the indexer
-- detect when the build config changed without comparing every file.
-- embedding_dim stores the dimension of the embedding model used during
-- indexing — needed to validate embeddings at query time.
-- manifest_verification tracks whether manifest.json exists (for header-
-- change detection).  first_indexed_at records the earliest index date
-- for staleness warnings.
CREATE TABLE IF NOT EXISTS build_configs (
    config_hash             TEXT PRIMARY KEY,
    project_id              TEXT NOT NULL REFERENCES projects(project_id),
    created_at              TEXT NOT NULL DEFAULT (datetime('now')),
    compile_commands_path   TEXT NOT NULL,
    embedding_dim           INTEGER,
    manifest_verification   TEXT NOT NULL DEFAULT 'none',
    description             TEXT NOT NULL DEFAULT '',
    first_indexed_at        TEXT NOT NULL DEFAULT '',
    analyze_vendor          INTEGER NOT NULL DEFAULT 0,
    -- The `ENTRY()` of the linker script of this build, or '' when no
    -- script names one.  A property of the build, not of a file.
    entry_point             TEXT NOT NULL DEFAULT '',
    -- Which MEANING the stored text of this build carries, as
    -- CURRENT_ROW_FORMAT wrote it.  CURRENT_SCHEMA_VERSION cannot answer
    -- that question: it is a hash of the COLUMN SET, thus it moves only
    -- when a column appears or goes, and the meaning of a column can
    -- change while every name stays.  That happened once already — the
    -- text of files.content and symbols.source became ifdef-filtered —
    -- and no check noticed, thus every index went on serving dead code as
    -- live code until something else forced a reindex.  An empty string
    -- means a build indexed before this column existed.
    row_format              TEXT NOT NULL DEFAULT ''
);

-- ── files: source files tracked during indexing ─────────────────────────
-- UNIQUE(config_hash, path) means a file can appear in exactly one config.
-- mtime is a REAL (Julian day fraction) so file-change detection uses
-- sub-second precision and supports comparison across OS boundaries.
-- language stores 'c' or 'cpp' — needed for libclang TU creation and
-- syntax-aware search filtering.
-- generated = 1 marks auto-generated files (e.g., protobuf output) that
-- should be excluded from dead-code analysis.
CREATE TABLE IF NOT EXISTS files (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT NOT NULL REFERENCES build_configs(config_hash),
    path         TEXT NOT NULL,
    language     TEXT NOT NULL,     -- 'c' | 'cpp'
    generated    INTEGER NOT NULL DEFAULT 0,
    is_project   INTEGER NOT NULL DEFAULT 0,
    mtime        REAL    NOT NULL DEFAULT 0,
    UNIQUE(config_hash, path)
);

-- ── symbols: the core table — one row per clang Cursor ─────────────────
-- USR (Unified Symbol Resolution) is clang's stable identifier.  The
-- UNIQUE(config_hash, usr) constraint prevents the same symbol from
-- being inserted twice across different TUs.
-- TEXT columns over BLOB: SQLite TEXT is natively searchable via LIKE
-- and FTS5, while BLOB requires deserialization for every query.
-- INTEGER booleans (is_definition, is_virtual, is_template): SQLite has
-- no native BOOLEAN type; INTEGER NOT NULL DEFAULT 0 is idiomatic and
-- allows efficient WHERE clause filtering.
-- parent_usr links methods/fields to their containing class, enabling
-- class-member queries and inheritance traversal.
-- template_usr links specializations to the primary template, enabling
-- template instantiation discovery.
-- is_project distinguishes application code from vendor SDK — a per-symbol
-- flag rather than per-file because files may mix project and vendor symbols
-- (e.g., headers included by both).
-- pagerank is pre-computed call-graph centrality — stored on the symbol
-- so ranking queries do not need runtime graph traversal.
-- source contains the ifdef-filtered function body text — stored eagerly so
-- search_bodies queries hit the FTS5 index, not files on disk.  "Filtered"
-- means that a line of an inactive #if branch is a bare newline: the text
-- holds only the code that compiles for this build_config, and every line
-- that stays keeps its number.  The lines come from the record the
-- preprocessor made of the branches it skipped (indexer/skipped_ranges.py).
-- Rows written before fw-context-cc/3 hold the unfiltered text.
CREATE TABLE IF NOT EXISTS symbols (
    id             INTEGER PRIMARY KEY,
    config_hash    TEXT    NOT NULL REFERENCES build_configs(config_hash),
    file_id        INTEGER NOT NULL REFERENCES files(id),
    file_path      TEXT    NOT NULL DEFAULT '',
    name_tokens    TEXT    NOT NULL DEFAULT '',
    usr            TEXT    NOT NULL,
    name           TEXT    NOT NULL,
    qualified_name TEXT    NOT NULL,
    kind           TEXT    NOT NULL,
    line           INTEGER NOT NULL,
    col            INTEGER NOT NULL,
    end_line       INTEGER NOT NULL DEFAULT 0,
    is_definition  INTEGER NOT NULL DEFAULT 0,
    -- A definition another object may override: `.weak` in assembly.  The
    -- linker keeps the strong one, and without this the index cannot tell
    -- which that is.  Measured on the Mbed project and the second Mbed project, ten
    -- vector slots — HardFault_Handler, SysTick_Handler and the rest of
    -- the core exceptions — reached no handler because a CMSIS startup
    -- defines them weakly and an RTOS defines them properly, and both
    -- looked equally good.
    is_weak        INTEGER NOT NULL DEFAULT 0,
    -- 1 for a C tentative definition (`int g_x;` at file scope, C11
    -- 6.9.2): a definition with an initializer of the same symbol in an
    -- other unit takes its row (insert_symbols_batch).
    is_tentative   INTEGER NOT NULL DEFAULT 0,
    signature      TEXT    NOT NULL DEFAULT '',
    docstring      TEXT    NOT NULL DEFAULT '',
    is_virtual     INTEGER NOT NULL DEFAULT 0,
    is_pure_virtual INTEGER NOT NULL DEFAULT 0,
    parent_usr     TEXT    NOT NULL DEFAULT '',
    is_template    INTEGER NOT NULL DEFAULT 0,
    template_usr   TEXT    NOT NULL DEFAULT '',
    is_project     INTEGER NOT NULL DEFAULT 0,
    pagerank       REAL    NOT NULL DEFAULT 0.0,
    source         TEXT    NOT NULL DEFAULT '',
    -- The name the linker resolves to this symbol: the mangled name of a
    -- function or variable with external linkage (`main`, `SystemInit`,
    -- `_ZN4Uart3irqEv`), the name of a `.global` or `.weak` assembly label,
    -- the name of a linker script symbol.  Empty for all else: a `static`
    -- function, a member of an anonymous namespace, a type.  A name that an
    -- assembly unit writes (`bl main`, a vector slot) is found here, not in
    -- `name`: `main` of C++ has the USR `c:@F@main#`, and a C++ method
    -- `write` is no target of `bl write`.
    link_name      TEXT    NOT NULL DEFAULT '',
    UNIQUE(config_hash, usr)
);

-- ── Index rationale ─────────────────────────────────────────────────────
-- Each index exists because a specific query pattern would otherwise
-- require a full table scan over thousands of symbols.

-- idx_symbols_name: lookup_symbol() exact-name matching — the most frequent
-- query in the system.  Covers both bare names and prefix LIKE.
CREATE INDEX IF NOT EXISTS idx_symbols_name        ON symbols(name);

-- idx_symbols_qname: the ranked name resolution of indexer/db/_resolve.py,
-- where qualified_name carries rank 0 (exact match) and rank 2 (suffix
-- LIKE).  Without this index, every name a tool resolves scans all
-- symbols.
CREATE INDEX IF NOT EXISTS idx_symbols_qname       ON symbols(qualified_name);

-- idx_symbols_kind: filtered queries (search_code with kind='function',
-- find_dead_code with kind IN ('function','method',...)).  Also accelerates
-- get_file_map which groups symbols by kind.
CREATE INDEX IF NOT EXISTS idx_symbols_kind        ON symbols(kind);

-- idx_symbols_file: file-level queries — "give me all symbols in main.cpp".
-- Used by get_file_map and per-file reindex lookups.
CREATE INDEX IF NOT EXISTS idx_symbols_file        ON symbols(file_id);

-- idx_symbols_parent: class member queries — get_class_members and
-- inheritance traversal.  config_hash is the leading column because
-- every query is scoped to one build config.
CREATE INDEX IF NOT EXISTS idx_symbols_parent     ON symbols(config_hash, parent_usr);

-- idx_symbols_template: find_template_instances — resolves
-- specializations by template_usr.  Without this, every specialization
-- lookup scans the entire symbols table.
CREATE INDEX IF NOT EXISTS idx_symbols_template  ON symbols(config_hash, template_usr);

-- idx_symbols_filepath: file-path-based filtering (exclude vendor paths
-- in project_only queries).  Also supports search_content which filters
-- at the file level before joining with FTS5 results.
CREATE INDEX IF NOT EXISTS idx_symbols_filepath  ON symbols(config_hash, file_path);

-- idx_symbols_def_kind: find_dead_code and find_hotspots — both filter
-- on is_definition + kind.  A compound index avoids an intersection of
-- two separate indexes.  config_hash leads because all queries are
-- scoped to one build.
CREATE INDEX IF NOT EXISTS idx_symbols_def_kind   ON symbols(config_hash, is_definition, kind);

-- idx_files_config: joins between files and other tables on config_hash.
-- Every file-related query is config-scoped.
CREATE INDEX IF NOT EXISTS idx_files_config        ON files(config_hash);

-- idx_files_is_project: project_only file filtering for search_content
-- and per-file project/vendor classification.
CREATE INDEX IF NOT EXISTS idx_files_is_project    ON files(is_project);

-- idx_files_config_mtime: incremental indexing — finds files whose mtime
-- changed since the last index.  config_hash + path is the unique key,
-- and including mtime in the index makes change detection a covered query.
CREATE INDEX IF NOT EXISTS idx_files_config_mtime  ON files(config_hash, path, mtime);

-- ── symbols_fts: full-text search over symbol metadata ─────────────────
-- External content FTS5 table (content='symbols') — the FTS5 index stores
-- only the tokenized text, while the actual data lives in symbols.  This
-- avoids duplicating gigabytes of source text.
-- Triggers keep the FTS index in sync: insert → insert, delete → delete,
-- update → delete-old + insert-new.  A run that stores units drops them
-- (drop_fts_triggers) and makes them again afterward, for performance.
-- name_tokens is included so CamelCase/snake_case token searches work
-- without regex — "FileSystem" is indexed as "file system".
-- summary/inputs/outputs enable semantic LLM-generated descriptions to
-- participate in keyword search.
-- source enables search_bodies — the only FTS5 column that points at
-- function body text rather than metadata.
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    name,
    qualified_name,
    signature,
    docstring,
    file_path,
    name_tokens,
    summary,
    inputs,
    outputs,
    source,
    content='symbols',
    content_rowid='id'
);

-- ── FTS5 content-sync triggers ──────────────────────────────────────────
-- Each trigger pattern follows the FTS5 external-content protocol:
-- INSERT → push the new row into the FTS index.
-- DELETE → push a 'delete' token with the old rowid (FTS5 removes it).
-- UPDATE → push a delete for the old row, then an insert for the new row.
-- This is idempotent because FTS5 merges token lists per rowid.
CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
    INSERT INTO symbols_fts(rowid, name, qualified_name, signature, docstring, file_path, name_tokens, summary, inputs, outputs, source)
    VALUES (new.id, new.name, new.qualified_name, new.signature, new.docstring, new.file_path, new.name_tokens, new.summary, new.inputs, new.outputs, new.source);
END;

CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
    INSERT INTO symbols_fts(symbols_fts, rowid, name, qualified_name, signature, docstring, file_path, name_tokens, summary, inputs, outputs, source)
    VALUES ('delete', old.id, old.name, old.qualified_name, old.signature, old.docstring, old.file_path, old.name_tokens, old.summary, old.inputs, old.outputs, old.source);
END;

CREATE TRIGGER IF NOT EXISTS symbols_au AFTER UPDATE ON symbols BEGIN
    INSERT INTO symbols_fts(symbols_fts, rowid, name, qualified_name, signature, docstring, file_path, name_tokens, summary, inputs, outputs, source)
    VALUES ('delete', old.id, old.name, old.qualified_name, old.signature, old.docstring, old.file_path, old.name_tokens, old.summary, old.inputs, old.outputs, old.source);
    INSERT INTO symbols_fts(rowid, name, qualified_name, signature, docstring, file_path, name_tokens, summary, inputs, outputs, source)
    VALUES (new.id, new.name, new.qualified_name, new.signature, new.docstring, new.file_path, new.name_tokens, new.summary, new.inputs, new.outputs, new.source);
END;

-- ── files_fts: full-text search over ifdef-filtered file content ───────
-- External content FTS5 pointing at files.content.  Enables search_content
-- queries that find patterns in full file text (not limited to function
-- bodies).  Separate from symbols_fts because file-level and symbol-level
-- searches have different result granularity and ranking requirements.
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    path,
    content,
    content='files',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
    INSERT INTO files_fts(rowid, path, content)
    VALUES (new.id, new.path, new.content);
END;

CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, path, content)
    VALUES ('delete', old.id, old.path, old.content);
END;

CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE ON files BEGIN
    INSERT INTO files_fts(files_fts, rowid, path, content)
    VALUES ('delete', old.id, old.path, old.content);
    INSERT INTO files_fts(rowid, path, content)
    VALUES (new.id, new.path, new.content);
END;

-- ── refs: cross-reference / call-graph edges ────────────────────────────
-- Each row records one reference from source code to a symbol.  to_usr
-- points at the referenced definition; from_usr is the enclosing function
-- that contains the reference (NULL when at file scope — e.g. a global
-- variable initialization).
-- Why from_usr can be NULL: the constructor calls of objects at namespace
-- scope lack an enclosing function.
-- One row is one reference SITE of one caller: the target, the place
-- (file, line, column), the kind, the slot and from_usr.  The caller is in
-- the identity, because a macro that defines several functions on one line
-- gives each of them a call at one place.  origins records each analysis
-- that found the site.
-- The UNIQUE index idx_refs_site is created during data migration, after
-- the rows of an older key are deduplicated.
CREATE TABLE IF NOT EXISTS refs (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL,
    to_usr       TEXT    NOT NULL,
    from_file    TEXT    NOT NULL,
    from_line    INTEGER NOT NULL,
    from_usr     TEXT,
    ref_kind     TEXT    NOT NULL,
    -- Position of the reference inside the construct that holds it, or NULL
    -- when it has none.  Three producers fill it: the assembly reader, for a
    -- slot of a vector table, and the C indexer, for an element of a
    -- positional one-dimensional array initializer.  Both mean an index
    -- counted from zero.
    --
    -- The third is the NVIC pass, for ref_kind='runtime_vector', and there
    -- it holds the IRQ NUMBER of the argument, not a position.  The slot is
    -- that number plus NVIC_USER_IRQ_OFFSET, which the reader takes from
    -- the macro table of the same index: adding it here would write a
    -- target constant into the data, and the number the build stated is
    -- the one worth keeping.
    --
    -- idx_refs_site covers this column (as ifnull(slot_index, -1)), thus
    -- two slots of one table that hold the same function on one line stay
    -- two rows, and so do two IRQs that one line gives the same handler.
    slot_index   INTEGER,
    -- The column of the site, counted from 1 as libclang counts it, or 0
    -- when the producer has no column (the assembly reader).  It separates
    -- two calls on one line.  In a macro expansion it is the column of the
    -- expansion.
    from_col     INTEGER NOT NULL DEFAULT 0,
    -- The analyses that found the site: a set of models.RefOrigin bits
    -- (1 the AST walk, 4 the assembly reader, 8 a rule of the SDK model,
    -- 16 the body of a template instance, 32 the slot resolution, 64 the
    -- type only).  0 only in a row of an older version.
    origins      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_refs_to_usr   ON refs(config_hash, to_usr);
CREATE INDEX IF NOT EXISTS idx_refs_from_usr ON refs(config_hash, from_usr);
CREATE INDEX IF NOT EXISTS idx_refs_fromfile ON refs(config_hash, from_file);

-- ── ref_producers: the units that found an edge of a template instance ──
-- An edge from the body of an instantiation (origins bit INSTANTIATION) lies
-- in the file of the template, which one unit owns (header_owners), but each
-- unit that uses the instance finds it.  A row of refs is deleted by the
-- file that it lies in when the owner of that file is parsed again, thus an
-- edge that other units found was lost until they were parsed again, and an
-- incremental run gave another graph than a full run.  This table holds
-- each unit that found the INSTANTIATION bit of a row: the bit goes when no
-- unit is left (``_refs.release_ref_producer``), and a new parse of the
-- owner keeps a row that a unit still produces (``delete_refs_for_files``).
CREATE TABLE IF NOT EXISTS ref_producers (
    ref_id          INTEGER NOT NULL REFERENCES refs(id) ON DELETE CASCADE,
    config_hash     TEXT    NOT NULL,
    unit_path       TEXT    NOT NULL,
    unit_flags_hash TEXT    NOT NULL,
    PRIMARY KEY (ref_id, unit_path, unit_flags_hash)
);
CREATE INDEX IF NOT EXISTS idx_ref_producers_unit
    ON ref_producers(config_hash, unit_path, unit_flags_hash);

-- ── slot_*: the slot facts of the indirect calls (indexer/_slots.py) ─────
-- A slot holds a function: a field `F|<USR>`, a variable `V|<USR>`, a
-- parameter `P|<code key>|<index>`, a return value `R|<code key>`.  The
-- facts come from the AST and match no name; the resolution over all the
-- units of a build (phase 5b) turns them into call edges.  Each row is
-- one place (file, line, col) of the unit that writes it, thus a re-parse
-- deletes the rows of its files as it deletes their refs.
-- unit: '' for a fact of the written code.  A fact that only the body of
-- a template instance gives has the key of the listing that parsed it
-- (`<flags_hash>|<path>`, db/_slots.py): it can lie in a header that an
-- other unit owns, and each unit that uses the instance gives it, thus a
-- new parse of that listing deletes its rows by this key and not by file.
-- slot_sources: the address of a function (or a lambda) goes into a slot,
-- or into nothing known (slot '': the address is taken).
CREATE TABLE IF NOT EXISTS slot_sources (
    id             INTEGER PRIMARY KEY,
    config_hash    TEXT    NOT NULL,
    file           TEXT    NOT NULL,
    line           INTEGER NOT NULL,
    col            INTEGER NOT NULL,
    function       TEXT    NOT NULL,
    function_type  TEXT    NOT NULL,
    slot           TEXT    NOT NULL,
    unit         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_sources_slot ON slot_sources(config_hash, slot);
CREATE INDEX IF NOT EXISTS idx_slot_sources_file ON slot_sources(config_hash, file);
CREATE INDEX IF NOT EXISTS idx_slot_sources_function ON slot_sources(config_hash, function);
-- slot_flows: the value of one slot goes into another.
CREATE TABLE IF NOT EXISTS slot_flows (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL,
    file         TEXT    NOT NULL,
    line         INTEGER NOT NULL,
    col          INTEGER NOT NULL,
    source       TEXT    NOT NULL,
    target       TEXT    NOT NULL,
    unit         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_flows_target ON slot_flows(config_hash, target);
CREATE INDEX IF NOT EXISTS idx_slot_flows_source ON slot_flows(config_hash, source);
CREATE INDEX IF NOT EXISTS idx_slot_flows_file   ON slot_flows(config_hash, file);
-- slot_sites: an indirect call ("pointer": through a function pointer;
-- "object": the operator() of a callable object; "address": a call of an
-- address that is a number, with its text in reason), its caller and slot.
-- ordinal: the position of the site among the sites at its place, from 0
-- (the two calls of `f(x)(y)`, and the calls of one macro expansion, have
-- one place).
CREATE TABLE IF NOT EXISTS slot_sites (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL,
    file         TEXT    NOT NULL,
    line         INTEGER NOT NULL,
    col          INTEGER NOT NULL,
    ordinal      INTEGER NOT NULL,
    caller       TEXT,
    kind         TEXT    NOT NULL,
    slot         TEXT    NOT NULL,
    slot_type    TEXT    NOT NULL,
    reason       TEXT    NOT NULL DEFAULT '',
    callee       TEXT    NOT NULL DEFAULT '',
    unit         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_sites_slot   ON slot_sites(config_hash, slot);
CREATE INDEX IF NOT EXISTS idx_slot_sites_caller ON slot_sites(config_hash, caller);
CREATE INDEX IF NOT EXISTS idx_slot_sites_file   ON slot_sites(config_hash, file);
-- slot_arguments: a value that the indirect call at (file, line, col,
-- ordinal) passes as argument arg_index ("function": a code key, "slot":
-- a slot).
CREATE TABLE IF NOT EXISTS slot_arguments (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL,
    file         TEXT    NOT NULL,
    line         INTEGER NOT NULL,
    col          INTEGER NOT NULL,
    ordinal      INTEGER NOT NULL,
    arg_index    INTEGER NOT NULL,
    value_kind   TEXT    NOT NULL,
    value        TEXT    NOT NULL,
    unit         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_arguments_file ON slot_arguments(config_hash, file);
CREATE INDEX IF NOT EXISTS idx_slot_arguments_value ON slot_arguments(config_hash, value);
-- slot_escapes: code that the AST does not show can write the slot.
CREATE TABLE IF NOT EXISTS slot_escapes (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL,
    file         TEXT    NOT NULL,
    line         INTEGER NOT NULL,
    col          INTEGER NOT NULL,
    slot         TEXT    NOT NULL,
    reason       TEXT    NOT NULL,
    unit         TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_escapes_slot ON slot_escapes(config_hash, slot);
CREATE INDEX IF NOT EXISTS idx_slot_escapes_file ON slot_escapes(config_hash, file);
-- slot_targets: the result of the resolution (indexer/_slot_resolution.py):
-- each function that reaches a slot, one row for each slot that gives it
-- (via), '' for a source of the slot itself; a tool follows them back to
-- the places where the code stored the function.  slot_escaped: each slot
-- that code out of view can write.  The step slot_edges replaces both for
-- the whole build at each run, with the call edges.
CREATE TABLE IF NOT EXISTS slot_targets (
    config_hash  TEXT    NOT NULL,
    slot         TEXT    NOT NULL,
    function     TEXT    NOT NULL,
    via          TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_slot_targets_slot     ON slot_targets(config_hash, slot);
CREATE INDEX IF NOT EXISTS idx_slot_targets_function ON slot_targets(config_hash, function);
CREATE TABLE IF NOT EXISTS slot_escaped (
    config_hash  TEXT    NOT NULL,
    slot         TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_slot_escaped_slot ON slot_escaped(config_hash, slot);
-- internal_decls: the definition of each function with internal linkage
-- (`static`) that a unit names, by the USR of the language of the unit
-- (indexer/_internal_usrs.py): clang gives such a function of a header
-- one USR in C and an other in C++.  decl_file, line and col are the place
-- of the name of the definition, as in symbols; from_file is the main
-- file of the unit, which owns the row.
CREATE TABLE IF NOT EXISTS internal_decls (
    config_hash  TEXT    NOT NULL,
    usr          TEXT    NOT NULL,
    name         TEXT    NOT NULL,
    decl_file    TEXT    NOT NULL,
    line         INTEGER NOT NULL,
    col          INTEGER NOT NULL,
    from_file    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_internal_decls_from ON internal_decls(config_hash, from_file);
CREATE INDEX IF NOT EXISTS idx_internal_decls_usr  ON internal_decls(config_hash, usr, from_file);
-- sdk_links: the rules of the SDK model (indexer/_sdk_model.py) that apply
-- to the build.  kind 'flow': code out of the AST gives the value of slot
-- to the slot target.  kind 'call': the function target runs the function
-- in slot, and the edge stands at file, line, col (its declaration).  entry
-- is the concept that starts the function (the scheduler, an interrupt).
-- The step slot_edges replaces the rows of the build at each run.
CREATE TABLE IF NOT EXISTS sdk_links (
    config_hash  TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    slot         TEXT    NOT NULL,
    target       TEXT    NOT NULL,
    entry        TEXT    NOT NULL,
    sdk          TEXT    NOT NULL,
    file         TEXT    NOT NULL DEFAULT '',
    line         INTEGER NOT NULL DEFAULT 0,
    col          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sdk_links_slot   ON sdk_links(config_hash, slot);
CREATE INDEX IF NOT EXISTS idx_sdk_links_target ON sdk_links(config_hash, target);

-- ── embeddings: semantic search vectors ─────────────────────────────────
-- Stored as BLOB of float32 values packed with struct.pack('f', ...).
-- Why BLOB over TEXT: binary packing is 4 bytes per float vs ~10 bytes
-- for textual representation — 4x space savings for 1024-dim vectors.
-- Why ON DELETE CASCADE: when a symbol row is removed, its embeddings
-- are automatically cleaned up without needing a separate DELETE.
-- Why composite PK (symbol_id, chunk_index): supports multi-chunk
-- embeddings for models with output dimensions beyond SQLite's BLOB
-- size limits.  chunk_index = 0 for single-chunk embeddings.
-- Why content_hash: enables incremental re-embedding — a symbol is
-- re-embedded only when its source content changed.  Without this,
-- every `fw-context index` would regenerate all embeddings.
CREATE TABLE IF NOT EXISTS embeddings (
    symbol_id    INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    chunk_index  INTEGER NOT NULL DEFAULT 0,
    embedding    BLOB    NOT NULL,
    model        TEXT    NOT NULL,
    content_hash TEXT    NOT NULL DEFAULT '',
    updated_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (symbol_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_embeddings_symbol ON embeddings(symbol_id);

-- ── llm_analysis: pre-computed LLM symbol descriptions ──────────────────
-- Stores structured analysis (summary, inputs, outputs) generated by
-- an LLM during `fw-context index --analyze`.  1:1 with the symbols
-- table (symbol_id is PRIMARY KEY).
-- Why denormalized into symbols columns too: summary, inputs, and outputs
-- are also stored as columns on the symbols table for direct FTS5 search.
-- The llm_analysis table is the authoritative source; symbols columns
-- are a read-optimized copy updated during migration.
-- Why ON DELETE CASCADE: when a symbol is removed, its analysis must
-- also be removed — no orphan analysis rows.
CREATE TABLE IF NOT EXISTS llm_analysis (
    symbol_id    INTEGER PRIMARY KEY REFERENCES symbols(id) ON DELETE CASCADE,
    summary      TEXT    NOT NULL DEFAULT '',
    inputs       TEXT    NOT NULL DEFAULT '',
    outputs      TEXT    NOT NULL DEFAULT '',
    model        TEXT    NOT NULL,
    analyzed_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    content_hash TEXT    NOT NULL DEFAULT ''
);


-- ── inheritance: C++ class hierarchy edges ──────────────────────────────
-- Each row is one base class of a derived class.  Multiple inheritance
-- produces multiple rows for the same derived_usr.
-- Why UNIQUE(config_hash, derived_usr, base_usr): the same inheritance
-- edge can be observed in multiple TUs — deduplication at INSERT time
-- is cheaper than post-processing.
-- Why access column: method override queries need to know visibility
-- (a private base class's public methods are not accessible).
-- Why is_virtual: virtual base classes in diamond inheritance are
-- only traversed once during BFS — ignoring virtual bases would create
-- duplicate ancestor paths.
CREATE TABLE IF NOT EXISTS inheritance (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL REFERENCES build_configs(config_hash),
    derived_usr  TEXT    NOT NULL,
    base_usr     TEXT    NOT NULL,
    access       TEXT    NOT NULL DEFAULT 'public',
    is_virtual   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(config_hash, derived_usr, base_usr)
);
CREATE INDEX IF NOT EXISTS idx_inheritance_derived ON inheritance(config_hash, derived_usr);
CREATE INDEX IF NOT EXISTS idx_inheritance_base    ON inheritance(config_hash, base_usr);

-- ── overrides: virtual method dispatch tracking ─────────────────────────
-- Each row records that derived_usr overrides base_usr.  The parse of a
-- unit writes the rows of its virtual methods from the record of the
-- compiler (indexer/_overrides.py); each ancestor gets a row.
-- Why a separate table from inheritance: inheritance is a class-level
-- relationship; overrides is a method-level relationship.  Mixing them
-- would require nullable columns and make both queries slower.
-- UNIQUE prevents the same override being recorded from multiple TUs.
CREATE TABLE IF NOT EXISTS overrides (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL REFERENCES build_configs(config_hash),
    derived_usr  TEXT    NOT NULL,
    base_usr     TEXT    NOT NULL,
    UNIQUE(config_hash, derived_usr, base_usr)
);
CREATE INDEX IF NOT EXISTS idx_overrides_derived ON overrides(config_hash, derived_usr);
CREATE INDEX IF NOT EXISTS idx_overrides_base    ON overrides(config_hash, base_usr);

-- ── macros: preprocessor macro definitions ──────────────────────────────
-- Collected via CXCursor_MacroDefinition during TU parsing.
-- Why UNIQUE(config_hash, file_id, line): a macro at a given line in a
-- given file is unique.  The name alone is not unique — the same name
-- can be #define'd differently in different files or #ifdef branches.
-- Why expanded_values: the definition of the name at the end of EACH C or
-- C++ unit of the build that reads the file of the row (an assembly unit
-- gives none: the rows come from the parse of libclang; clang -dM -E of the
-- unit:
-- after #undef and a new #define, and with the -D macros of its flags).
-- A JSON list of the distinct states with their counts of units:
-- {"state": "defined", "value", "params", "is_function_like", "units"},
-- {"state": "undefined", "units"} (an #undef at the end of the unit), and
-- {"state": "no_answer", "units"} (the preprocessor of the unit failed, or
-- the run does not know which files the unit reads).  Before, each unit
-- wrote its definition into every row of the name in turn, thus the last
-- unit decided the value, also of a row in a header that it does not read.
-- Empty: no value is known (macros.store_values_of_build).  A column and
-- not a table: each reader of a macro row reads it, and it goes with the
-- row.  clang -dM -E does not expand the macros in a definition: #define
-- A B gives B.
-- Why expanded_value: the value when each unit agrees (one "defined"
-- state), else empty.  The full-text index reads this column.
-- Why is_function_like: distinguishes object-like from function-like
-- macros — needed because function-like macros participate in search
-- differently (they accept arguments).
-- Why params is a column of its own: `value` used to hold the parameter
-- list glued to the replacement text — `MBED_ASSERT` read
-- `( expr ) do { … }` — and nothing could tell the two apart.  A reader
-- that wants the replacement text got the parameters with it, and a
-- reader that wants the parameters had to parse the string.
-- params is EMPTY both for an object-like macro and for `NAME()`, thus
-- is_function_like is what separates those two.
CREATE TABLE IF NOT EXISTS macros (
    id               INTEGER PRIMARY KEY,
    config_hash      TEXT    NOT NULL REFERENCES build_configs(config_hash),
    file_id          INTEGER NOT NULL REFERENCES files(id),
    name             TEXT    NOT NULL,
    value            TEXT    NOT NULL DEFAULT '',
    params           TEXT    NOT NULL DEFAULT '',
    expanded_value   TEXT    NOT NULL DEFAULT '',
    line             INTEGER NOT NULL,
    is_function_like INTEGER NOT NULL DEFAULT 0,
    expanded_values  TEXT    NOT NULL DEFAULT '',
    UNIQUE(config_hash, file_id, line)
);
CREATE INDEX IF NOT EXISTS idx_macros_name ON macros(name, config_hash);
CREATE INDEX IF NOT EXISTS idx_macros_file ON macros(file_id);

-- ── macros_fts: full-text search over macro definitions ─────────────────
-- Separate from symbols_fts because macros have a different content model
-- (name + value + params + expanded_value vs name + signature + docstring
-- + source).
-- External content FTS5 with content='macros' — non-duplicating storage.
-- Why params is indexed: it used to be part of `value`, thus a parameter
-- name was searchable.  Splitting it into its own column without indexing
-- it would take that reach away — a search for the argument of a HAL macro
-- would stop matching.
CREATE VIRTUAL TABLE IF NOT EXISTS macros_fts USING fts5(
    name,
    value,
    params,
    expanded_value,
    content='macros',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS macros_ai AFTER INSERT ON macros BEGIN
    INSERT INTO macros_fts(rowid, name, value, params, expanded_value)
    VALUES (new.id, new.name, new.value, new.params, new.expanded_value);
END;

CREATE TRIGGER IF NOT EXISTS macros_ad AFTER DELETE ON macros BEGIN
    INSERT INTO macros_fts(macros_fts, rowid, name, value, params, expanded_value)
    VALUES ('delete', old.id, old.name, old.value, old.params, old.expanded_value);
END;

CREATE TRIGGER IF NOT EXISTS macros_au AFTER UPDATE ON macros BEGIN
    INSERT INTO macros_fts(macros_fts, rowid, name, value, params, expanded_value)
    VALUES ('delete', old.id, old.name, old.value, old.params, old.expanded_value);
    INSERT INTO macros_fts(rowid, name, value, params, expanded_value)
    VALUES (new.id, new.name, new.value, new.params, new.expanded_value);
END;

-- ── hotspot_cache: pre-computed caller-count rankings ───────────────────
-- Stores caller_count for each symbol so find_hotspots() returns instantly.
-- Why a cache table instead of a live query: the live query requires a
-- COUNT(*) GROUP BY over the entire refs table (~1M+ rows).  Pre-computing
-- at index time eliminates the 2-5 second latency on every hotspot query.
-- Why UNIQUE(config_hash, symbol_id): one caller count per symbol per build.
-- Why ON DELETE CASCADE: when a symbol is removed, its cache entry is
-- automatically cleaned up.
CREATE TABLE IF NOT EXISTS hotspot_cache (
    id           INTEGER PRIMARY KEY,
    config_hash  TEXT    NOT NULL REFERENCES build_configs(config_hash),
    symbol_id    INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    caller_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(config_hash, symbol_id)
);
CREATE INDEX IF NOT EXISTS idx_hotspot_cache_config ON hotspot_cache(config_hash);

-- ── memory_regions: the MEMORY command of the linker script ─────────────
-- One row per region the linker script of this build declares.  The index
-- has no other source for a memory map: it is not in compile_commands.json
-- and no translation unit holds it.
--
-- Why keyed on config_hash: the map belongs to ONE build, not to a project.
-- Measured on the Zephyr project, which holds nine configurations in one
-- database: `app` starts at flash 372736, `mcuboot` at 110592, and
-- `app_flpr` declares no flash region at all.  A map stored per project
-- would be wrong for eight of the nine.
--
-- Why the raw text AND a number: the script writes an expression, and its
-- form differs by platform.  An mbed script writes `LENGTH = 0xefe00`, a
-- Zephyr script writes `LENGTH = ((673792) - 0xe6)`, which mixes decimal
-- and hexadecimal.  The text is always what the file says; the number is
-- filled in only when the expression is constant arithmetic, and stays
-- NULL for an expression that names a symbol such as
-- `ORIGIN(RAM) + LENGTH(RAM)`.  The index does not evaluate a symbol.
--
-- Why no `end` column: origin_value + length_value is the end, and storing
-- a derived value invites the two to disagree.
--
-- Why UNIQUE(config_hash, name): a MEMORY command names each region once.
--
-- CRITICAL_TABLE — and this annotation is load-bearing, not decoration.
-- CURRENT_SCHEMA_VERSION is a HASH of the column set, thus a schema change
-- can make it SMALLER.  `ensure_schema` compared with `<`: a stored version
-- ABOVE the current one took the `elif` branch, which re-stamped the version
-- and never ran _SCHEMA.  It compares with `!=` now.  `_ensure_migrated_columns`
-- saves every ADD COLUMN unconditionally, but a new TABLE has no such net on
-- an index whose stamp an older process wrote again.
--
-- Measured: adding this table moved the version from 1739388653 down to
-- 275729191, so every existing index re-stamped itself and never created
-- the table.  A full reindex of the second Mbed project then walked all 449
-- translation units and died on the last step with "no such table:
-- memory_regions".  The self-healing block runs on every open and closes
-- that hole.
CREATE TABLE IF NOT EXISTS memory_regions (
    id            INTEGER PRIMARY KEY,
    config_hash   TEXT    NOT NULL REFERENCES build_configs(config_hash),
    name          TEXT    NOT NULL,
    attributes    TEXT    NOT NULL DEFAULT '',
    origin        TEXT    NOT NULL,
    length        TEXT    NOT NULL,
    origin_value  INTEGER,
    length_value  INTEGER,
    file_path     TEXT    NOT NULL DEFAULT '',
    line          INTEGER NOT NULL DEFAULT 0,
    UNIQUE(config_hash, name)
);
-- CRITICAL_TABLE — the extraction stops capturing when the parentheses of
-- the table close, thus the index needs a marker of its own.  It travels
-- with the table because a self-healed table without its index answers
-- correctly and slowly, and the next reader would have no way to tell
-- which of the two states the database is in.
--
-- NOTE for the next editor: never write the two words that open a table
-- definition inside a comment in this string.  `_parse_expected_columns`
-- looks for them with a regex, and a comment that holds them makes the
-- parser read the following statement as a table body.  Measured: this
-- very comment did it, and the fingerprint then held ONE column for
-- memory_regions instead of ten — so a later column would not have moved
-- the schema version at all.
CREATE INDEX IF NOT EXISTS idx_memory_regions_config ON memory_regions(config_hash);
"""

# ── Self-healing critical-tables block ───────────────────────────────────
# Executed on every connection open.  CREATE TABLE IF NOT EXISTS is
# idempotent — it takes microseconds when the table already exists.
# This guarantees that tables survive a crashed migration or partial
# index where some tables were created and others were not.
#
# Why auto-generated from _SCHEMA annotations: tables annotated with
# ``-- CRITICAL_TABLE`` in the comment immediately preceding their
# CREATE statement are automatically included.  This eliminates the
# need to manually synchronize two lists of table names.
#
# A table is critical if its loss would cause query failures rather
# than degraded results.  Tables like embeddings and hotspot_cache
# are NOT critical — they can be re-built from the core tables.


def _build_critical_tables() -> str:
    """Extract CRITICAL_TABLE-annotated CREATE statements from _SCHEMA.

    Every CREATE TABLE / CREATE INDEX whose preceding comment line
    contains ``CRITICAL_TABLE`` is included in the self-healing block.

    Why comment-annotation instead of a separate list: automatic
    extraction ensures the self-healing block is always up to date.
    When a developer adds a table, they only need to add the
    ``-- CRITICAL_TABLE`` comment — the extraction code finds it.
    """
    lines = _SCHEMA.split("\n")
    parts: list[str] = []
    capture = False
    paren_depth = 0
    for line in lines:
        stripped = line.strip()
        if "CRITICAL_TABLE" in stripped and stripped.startswith("--"):
            capture = True
            continue
        if capture:
            if stripped.upper().startswith("CREATE TABLE"):
                parts.append(line)
                paren_depth = line.count("(") - line.count(")")
            elif stripped.upper().startswith("CREATE INDEX"):
                parts.append(line)
            elif paren_depth > 0:
                parts.append(line)
                paren_depth += line.count("(") - line.count(")")
                if paren_depth == 0:
                    capture = False
            elif stripped == "" or stripped.startswith("--"):
                # Blank lines and comments between CRITICAL_TABLE marker
                # and the actual CREATE statement — keep capturing.
                pass
            else:
                capture = False
    result = "\n".join(parts).rstrip("\n") + "\n"
    return result


_CRITICAL_TABLES = _build_critical_tables()


CURRENT_SCHEMA_VERSION = _derive_schema_version(_SCHEMA, _MIGRATION_ADD_COLUMNS)

def missing_columns(conn: sqlite3.Connection) -> list[str]:
    """Return ``table.column`` of each column of this version that the database does not have.

    Only `open_db` of an index run adds the columns of
    ``_MIGRATION_ADD_COLUMNS``.  The MCP server reads the database without
    a migration, thus an index that an older version wrote lacks them, and
    a read of such a column fails with ``IndexError``.  The callers check
    this before they read a row, and name the old schema in place of the
    failure.

    WHY the columns and not CURRENT_SCHEMA_VERSION: the version is a hash
    and has no direction.  An index of a newer version has each column of
    this one, and a server that is older than the index must still answer
    (``client_restart_required``).  The ``_schema_bump_`` columns only move
    the version, and no code reads them.  A table that the database does
    not have is not checked: each version since the columns came creates
    every table.
    """
    missing: list[str] = []
    for table, columns in _MIGRATED_COLUMNS.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # nosec B608 — table names come from this module
        if present:
            missing.extend(
                f"{table}.{column}" for column in sorted(columns)
                if column not in present and not column.startswith("_schema_bump_")
            )
    return missing


def _run_data_migrations(conn: sqlite3.Connection) -> None:
    """Run idempotent data backfills under SAVEPOINT and FTS5 rebuild.

    Data backfills (file_path, name_tokens, llm_analysis denormalization)
    run inside a SAVEPOINT so any failure rolls back to the pre-migration
    state.  The FTS5 rebuild and embeddings migration run outside the
    SAVEPOINT because ``executescript()`` implicitly issues COMMIT.

    Why idempotent: this function runs on each ``open_db()`` of a database
    whose schema version differs, and again after a migration that stopped
    before its stamp, and on an index of a newer version.  Each step checks
    whether it has work to do (e.g., ``WHERE file_path = ''``) before
    executing.  This is cheaper than maintaining a separate migration-tracking
    table.

    Why SAVEPOINT over BEGIN/COMMIT: the caller holds a connection-level
    transaction.  SAVEPOINT nests within it, so a backfill failure only
    rolls back its own work, not the caller's transaction.

    Why FTS5 rebuild after SAVEPOINT: the rebuild function uses
    executescript() which issues an implicit COMMIT — SQLite does not
    allow this inside an active SAVEPOINT.
    """
    from fw_context_mcp.indexer.db import split_tokens

    from ._fts import drop_fts_triggers

    # The schema made the triggers again, and after a run that stopped, the
    # full-text tables do not have the rows that a backfill below updates: a
    # trigger then raises "database disk image is malformed", and no version
    # opens the database any more.  The rebuild at the end makes the tables
    # and the triggers again.
    drop_fts_triggers(conn)
    conn.execute("SAVEPOINT data_migration")
    try:
        # ── file_path backfill ──────────────────────────────────────
        # Symbols indexed before file_path was added have empty strings.
        # Backfill from files.path via the file_id foreign key.
        # Why denormalized: file_path on every symbol avoids a JOIN to
        # files on every query — the most common query patterns
        # (search by name, filter by path) need it thousands of times.
        if conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE file_path = ''"
        ).fetchone()[0] > 0:
            conn.execute(
                """UPDATE symbols SET file_path = COALESCE(
                    (SELECT f.path FROM files f WHERE f.id = symbols.file_id), ''
                ) WHERE file_path = ''"""
            )
            conn.execute("RELEASE data_migration")
            conn.execute("SAVEPOINT data_migration")

        # ── name_tokens backfill ─────────────────────────────────────
        # name_tokens stores CamelCase/snake_case split tokens for FTS5
        # search.  Old indexes lack this column.  Backfill using the
        # split_tokens() function which decomposes identifiers into
        # searchable word tokens (e.g., "FileSystemInit" → "file system init").
        # Why stored: computing tokens at query time is too slow for FTS5
        # matching — FTS5 needs pre-tokenized text.
        # Why RELEASE + new SAVEPOINT between steps: long-running UPDATE
        # within a single SAVEPOINT can bloat the rollback journal.
        # Releasing periodically keeps memory usage bounded.
        if conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE name_tokens = ''"
        ).fetchone()[0] > 0:
            conn.executemany(
                "UPDATE symbols SET name_tokens = ? WHERE id = ?",
                (
                    (split_tokens(r["name"], r["qualified_name"]), r["id"])
                    for r in conn.execute(
                        "SELECT id, name, qualified_name FROM symbols WHERE name_tokens = ''"
                    )
                ),
            )
            conn.execute("RELEASE data_migration")
            conn.execute("SAVEPOINT data_migration")

        # ── LLM analysis denormalization ──────────────────────────────
        # summary/inputs/outputs are stored on both llm_analysis (authoritative)
        # and symbols (read-optimized copy).  This backfill copies existing
        # LLM analysis into the symbols columns so FTS5 search works
        # immediately after migration — no re-analysis needed.
        # Why denormalized: including these fields in symbols_fts means
        # search_code queries can match LLM-generated descriptions without
        # joining llm_analysis.
        if conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE summary = ''"
        ).fetchone()[0] > 0:
            conn.execute(
                """UPDATE symbols SET
                    summary = COALESCE(
                        (SELECT a.summary FROM llm_analysis a
                         WHERE a.symbol_id = symbols.id), ''),
                    inputs = COALESCE(
                        (SELECT a.inputs FROM llm_analysis a
                         WHERE a.symbol_id = symbols.id), ''),
                    outputs = COALESCE(
                        (SELECT a.outputs FROM llm_analysis a
                         WHERE a.symbol_id = symbols.id), '')
                WHERE id IN (SELECT symbol_id FROM llm_analysis)"""
            )
            conn.execute("RELEASE data_migration")
            conn.execute("SAVEPOINT data_migration")


        conn.execute("RELEASE data_migration")
    except sqlite3.Error:
        try:
            conn.execute("ROLLBACK TO data_migration")
        except sqlite3.OperationalError:
            pass  # SAVEPOINT may have already been released or never created
        raise

    # ── FTS5 rebuild (post-SAVEPOINT — executescript() issues COMMIT) ──
    # FTS5 tables can get out of sync when triggers were dropped during
    # bulk indexing but not recreated due to a crash.  Rebuilding here
    # guarantees a fresh, consistent FTS index.  All three: the schema of the
    # new version made the triggers again, thus after this nothing would tell
    # that the rows of a stopped run are not in the full-text tables.
    conn.execute("DROP TABLE IF EXISTS file_analysis")
    # The indirect calls and the function pointer stores of an index before
    # the slot facts.  No code reads them, and their rows only take space.
    conn.execute("DROP TABLE IF EXISTS indirect_call_sites")
    conn.execute("DROP TABLE IF EXISTS fp_assignments")
    from ._fts import rebuild_full_text

    rebuild_full_text(conn)

    # ── Deduplicate refs + create the unique index of a reference site ──
    # One row is one site of one caller: the target, the file, the line,
    # the column, the kind, the slot and the caller (``insert_refs_batch``).
    # An older index has the key idx_refs_unique, which held no column and
    # no slot: it goes, and the rows of one site under the new key become
    # one, the first row wins.  The ifnull of the two nullable columns
    # makes two NULLs one value, as the new index reads them.  Its origins
    # stay 0 (an older version did not record them), and the row format
    # asks for a reindex of such an index.
    #
    # The old key goes at each migration, also when idx_refs_site exists.
    # A release migrates an index whose schema version is smaller than its
    # own: it makes idx_refs_unique again and stamps its version.  A
    # development build of this version had a smaller version, and an index
    # of it got the two keys: two calls on one line gave "UNIQUE constraint
    # failed" and stopped the index run.  The version of this code is now
    # larger than each released version (_derive_schema_version), thus a
    # release only stamps the index, or leaves the stamp, and this drop
    # repairs an index of the development build.
    conn.execute("DROP INDEX IF EXISTS idx_refs_unique")
    idx_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_refs_site'"
    ).fetchone()
    if not idx_exists:
        cur = conn.execute(
            """DELETE FROM refs WHERE rowid NOT IN (
                SELECT rowid FROM (
                    SELECT rowid, ROW_NUMBER() OVER (
                        PARTITION BY config_hash, to_usr, from_file, from_line, from_col,
                                     ref_kind, ifnull(slot_index, -1), ifnull(from_usr, '')
                        ORDER BY rowid
                    ) AS rank FROM refs
                ) WHERE rank = 1
            )"""
        )
        if cur.rowcount > 0:
            log.info("Deduplicated %d ref rows of one reference site", cur.rowcount)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_refs_site "
            "ON refs(config_hash, to_usr, from_file, from_line, from_col, ref_kind, "
            "ifnull(slot_index, -1), ifnull(from_usr, ''))"
        )

    # ── The lookup of a name that an assembly unit writes ──
    # Here and not in _SCHEMA: an older index gets the column only from
    # _ensure_migrated_columns, which runs after _SCHEMA.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_symbols_link_name ON symbols(link_name)")
    # ── The delete of the slot facts of one listing ──
    # Here for the same reason: an older index gets the column `unit` only
    # from _ensure_migrated_columns.
    for table in ("slot_sources", "slot_flows", "slot_sites", "slot_arguments", "slot_escapes"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_unit ON {table}(config_hash, unit)")

    # ── Embeddings composite PK migration ───────────────────────────
    # Delegates to _ensure_embeddings_schema — idempotent, safe to call
    # here (version-gated path) and from ensure_schema (unconditional).
    _ensure_embeddings_schema(conn)


def _ensure_embeddings_schema(conn: sqlite3.Connection) -> None:
    """Ensure the embeddings table has composite PK (symbol_id, chunk_index).

    Idempotent — checks PRAGMA table_info before rebuilding.  Safe to call
    unconditionally on every ``open_db()``, unlike the version-gated
    ``_run_data_migrations`` which only runs on schema version mismatch.

    Why separate from _run_data_migrations: when the schema bump marker
    was added before this migration code, databases that went through
    the version bump without running this rebuild were left with a
    single-column PK — missing ``chunk_index``.
    """
    if not _table_exists(conn, "embeddings"):
        return
    emb_cols = [
        r[1]
        for r in conn.execute(
            "PRAGMA table_info(embeddings)"
        ).fetchall()
    ]
    if "chunk_index" in emb_cols:
        return
    log.info(
        "Migrating embeddings table to composite PK "
        "(symbol_id, chunk_index)..."
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS embeddings_v2 (
                symbol_id    INTEGER NOT NULL
                    REFERENCES symbols(id) ON DELETE CASCADE,
                chunk_index  INTEGER NOT NULL DEFAULT 0,
                embedding    BLOB    NOT NULL,
                model        TEXT    NOT NULL,
                updated_at   TEXT    NOT NULL
                    DEFAULT (datetime('now')),
                PRIMARY KEY (symbol_id, chunk_index)
            )"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO embeddings_v2
                (symbol_id, chunk_index, embedding, model, updated_at)
            SELECT symbol_id, 0, embedding, model, updated_at
            FROM embeddings"""
        )
        conn.execute("DROP TABLE IF EXISTS embeddings")
        conn.execute(
            "ALTER TABLE embeddings_v2 RENAME TO embeddings"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_embeddings_symbol ON embeddings(symbol_id)"
        )
        conn.commit()
    except sqlite3.Error:
        conn.execute("ROLLBACK")
        raise
