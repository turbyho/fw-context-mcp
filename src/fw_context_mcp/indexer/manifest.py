"""Build manifest — deterministic snapshot of compile_commands + header hashes + macros.

Replaces ``.d`` dependency files with a single ``manifest.json`` in the index
directory.

WHY a manifest: ``.d`` dependency files are fragile — they depend on build
output paths that change between builds and are scattered across the build
tree.  A centralised manifest with SHA-256 hashes provides uniform,
content-addressable staleness detection: compare stored hashes against
current on-disk content.  This is faster (one JSON read vs. thousands of
``.d`` file reads) and more reliable (no missing or stale ``.d`` files).

The manifest records every translation unit's source hash, included
header hashes (collected from the libclang token stream), and preprocessor
macro definitions (from ``clang -dM -E``).  Staleness detection is uniform:
compare the stored hashes against current on-disk content.

``config_hash`` is ``SHA-256`` of the **structural** part of the manifest
(file, directory, arguments, macros — excluding source_hash, headers, and
build_dir_patterns).  This means a header content change triggers per-TU
reparsing (the hashes of the manifest entry) but NOT a full reindex
(config_hash stays the same).
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from fw_context_mcp.indexer._missing_include import headers_in, is_there_now, search_directories
from fw_context_mcp.indexer.compile_commands import _DROP_WITH_ARG, load_entries
from fw_context_mcp.indexer.config_hash import (
    _TRANSIENT_DROP,
    compute_flags_hash,
    drop_transient_defines,
)
from fw_context_mcp.path_key import canonical_path, index_key, key_path
from fw_context_mcp.utils import compute_source_hash, write_text_atomic

if TYPE_CHECKING:
    from fw_context_mcp.indexer.symbols import ExtractionResult

log = logging.getLogger(__name__)

# Bumped from /1, which repeated every header's hash and every TU's argument
# list inside each entry.  On the Mbed project that was 86 686 header records for 1 037
# distinct files and 876 argument lists for 2 distinct ones — 52.45 MB, of
# which 74% was duplication.  /2 keeps one ``headers`` map and one
# ``arg_sets`` table and has each entry reference them.
MANIFEST_FORMAT = "fw-context-manifest/2"

#: The key of an entry whose last parse had a fatal error, for example a
#: header that is not there.  The header list of the entry can then be too
#: short: it names neither the missing header nor the headers that it includes.  The entry holds it, not only the
#: ``files`` row: a build can list one file more than once with other flags,
#: and the row has the result of the listing that was parsed last.
PARSE_FATAL = "parse_fatal"

#: The key of the headers that the last parse of an entry did not find
#: (``_missing_include``).  The return of one makes the unit stale.
MISSING_INCLUDES = "missing_includes"


def fatal_fields(result: ExtractionResult) -> dict:
    """Return the fields of an entry whose parse gave *result*: none when it had no fatal error."""
    if not result.parse_fatal:
        return {}
    if not result.missing_includes:
        return {PARSE_FATAL: True}
    return {PARSE_FATAL: True, MISSING_INCLUDES: result.missing_includes}


def tus_with_found_header(manifest: dict) -> set[str]:
    """Return ``entry["file"]`` for every unit with a missing header that is there now.

    The header list of such a unit cannot name the header, thus no hash
    tells that it came back.  Only an entry with the record costs a look at
    the disk, and the entries of a build mostly have none.
    """
    found: set[str] = set()
    # Many units of a build miss the same header with the same flags.
    in_search: dict[tuple[int | None, str], list[str]] = {}
    # A build has some hundred search directories, and with an SDK that is
    # offline most of them are gone: a gone directory holds no header.
    searched: dict[int | None, list[str]] = {}
    for entry in manifest.get("entries", []):
        arg_set = entry.get("arg_set")
        for missing in entry.get(MISSING_INCLUDES) or ():
            if arg_set not in searched:
                searched[arg_set] = [
                    d for d in search_directories(tu_arguments(manifest, entry)) if os.path.isdir(d)
                ]
            key = (arg_set, missing["name"])
            if key not in in_search:
                in_search[key] = headers_in(searched[arg_set], missing["name"])
            if is_there_now(missing, in_search[key]):
                found.add(entry["file"])
                break
    return found


def resolve_headers(entry: dict, header_table: dict[str, dict] | None) -> list[dict]:
    """Resolve one entry's header paths into ``{path, hash, generated}`` dicts.

    This is the only place that knows how the ``headers`` map and the per-TU
    path list fit together.  Everything downstream keeps working with the
    record shape it always had.

    A path the map does not cover gets an empty hash, which every staleness
    check reads as "changed".  The alternative — dropping it — would take the
    file out of the coverage set and let the purge delete rows for a header
    that is still included.  Erring towards one extra re-parse is cheap;
    erring towards deletion is not.

    Takes the table rather than the manifest so callers that carry the table
    alone — the indexing loop passes it beside its ``{path: entry}`` lookup —
    do not have to fake a manifest dict around it.
    """
    table = header_table or {}
    resolved: list[dict] = []
    for path in entry.get("headers") or ():
        record = table.get(path)
        if record is None:
            resolved.append({"path": path, "hash": "", "generated": False})
        else:
            resolved.append({"path": path, **record})
    return resolved


def tu_headers(manifest: dict, entry: dict) -> list[dict]:
    """Resolve one entry's headers against *manifest*'s shared table."""
    return resolve_headers(entry, manifest.get("headers"))


CONFLICTING_READS_HASH = "conflicting-reads"
"""The hash of a header that two units of one run read with two texts.

No file gives this value: a hash is 64 hex digits, and a file that cannot be
read gives ``""``.  ``""`` was not usable here, because a header deleted
before the next run also hashes to ``""``, and that run then found the
entry current.
"""


def fold_headers(
    headers: list[dict] | list[str],
    header_table: dict[str, dict],
    read_this_run: dict[str, str] | None = None,
) -> list[str]:
    """Fold header records into *header_table*, return the entry's path list.

    The indexing loop collects ``{path, hash, generated}`` records per TU,
    because that is what a single parse naturally produces.  The manifest
    stores one record per distinct path.  This is the one place that converts
    between the two.

    Accepts a list of plain path strings unchanged, so an entry reused from a
    previous manifest passes through without a special case at the call site.
    A record whose path is already in the table wins over the stored one: it
    was read during this run and is the newer of the two.

    *read_this_run* holds the hash of each path that an earlier record of
    the same run gave.  Two units of one run can read two texts of one
    header, when the operator saves it between the two parses.  The table
    holds one hash for each header, and the symbols of the header are the
    ones of the unit that walked it first.  The record of the later unit
    then replaced the other one, and the next run found every unit current
    beside the symbols of the old text.  When two records of one run
    disagree, the hash is :data:`CONFLICTING_READS_HASH`: no file has that
    hash, thus the next run parses each unit that includes the header.
    """
    paths: list[str] = []
    for item in headers:
        if isinstance(item, str):
            paths.append(item)
            continue
        path = item["path"]
        paths.append(path)
        item_hash = item.get("hash", "")
        if read_this_run is not None:
            if read_this_run.setdefault(path, item_hash) != item_hash:
                read_this_run[path] = CONFLICTING_READS_HASH
            item_hash = read_this_run[path]
        header_table[path] = {
            "hash": item_hash,
            "generated": item.get("generated", False),
        }
    return paths


def tu_arguments(manifest: dict, entry: dict) -> list[str]:
    """Resolve one entry's compiler arguments from the shared ``arg_sets``.

    Returns an empty list when the index is out of range, which can only
    happen for a hand-edited manifest — the writer and the reader are the same
    module.
    """
    arg_sets = manifest.get("arg_sets") or []
    index = entry.get("arg_set")
    if isinstance(index, int) and 0 <= index < len(arg_sets):
        return list(arg_sets[index])
    return []


def path_resolver(project_root: Path) -> Callable[[str], Path]:
    """Give a function that resolves a path of the manifest or of ``files`` (relative to *project_root*, or absolute).

    The index run (``runner``) and ``reindex_file`` resolve the files that
    the units read with it, thus the two decide the merge of the types from
    the same paths.

    WHY a cache: the units of a build read mostly the same headers, and each
    resolve is a call of the file system for each part of the path.

    WHY ``canonical_path``: the paths of this function and the paths of the
    source files (``runner._files_read_by_unit``) go into one set, and the
    case of the disk makes one path for each file on Windows and macOS.
    """
    @functools.cache
    def resolve(name: str) -> Path:
        return canonical_path(key_path(name, project_root))

    return resolve


def _intern_arguments(arguments: list[str], arg_sets: list[list[str]]) -> int:
    """Return the index of *arguments* in *arg_sets*, appending it if new.

    Linear search is deliberate: a project has a handful of distinct argument
    lists (2 on the Mbed project, 14 on the ESP32 project), so the scan is shorter than the cost
    of hashing a 410-token list to key a dict.
    """
    for index, existing in enumerate(arg_sets):
        if existing == arguments:
            return index
    arg_sets.append(arguments)
    return len(arg_sets) - 1


def derive_extension_sets(
    compile_commands_path: Path, header_table
) -> tuple[list[str], list[str]]:
    """Return ``(tu_extensions, header_extensions)`` of THIS project.

    The compiler rules in ``utils`` say which suffix means C or C++.  This
    says something else: which suffixes this particular build actually
    touches.  No list can answer that in advance — measured across the test
    projects, five of seven compile ``.S`` units, and their headers include
    ``.tcc`` and extension-less libstdc++ ones that no hand-written set had.

    Taken from the manifest itself, so it cannot drift from what was
    indexed.  Stored rather than derived on read, because a reader on the
    query path must not parse a 52 MB manifest to learn two short lists —
    see ``load_build_dir_patterns`` for the same reasoning.

    An empty suffix is kept.  ``<string>`` and ``<vector>`` have none, and
    dropping them would make the watcher blind to a header the project
    really includes.

    The units come from compile_commands.json and NOT from the manifest
    entries, and that is the whole point.  An entry exists only for a unit
    libclang read, because the assembly pass writes no entry.  Deriving
    from the entries would say that a project never compiles assembly.
    The truth is that its assembly went to a different reader, and the
    new-file scan would then stay blind to the files that need reporting.

    Reading the file again costs a plain json.load of a few hundred
    kilobytes, once per write of the manifest (the end of an index run and
    each checkpoint).  It is not on the query path.
    """
    try:
        raw = load_entries(compile_commands_path)
    except (OSError, ValueError):
        raw = []
    tu = {
        Path(e["file"]).suffix
        for e in raw
        if isinstance(e, dict) and e.get("file")
    }
    headers = {Path(h).suffix for h in (header_table or ())}
    return sorted(tu), sorted(headers)


def _is_generated_header(header_path: str, build_dir_patterns: list[str] | None = None) -> bool:
    """Return True when *header_path* looks like a build-generated file.

    Uses *build_dir_patterns* passed from the caller (detected per build
    system).  When no patterns are provided, no header is treated as generated.
    """
    if not build_dir_patterns:
        return False
    return any(pat in header_path for pat in build_dir_patterns)





def headers_entry(headers: list[str] | None) -> dict:
    """Return the fields of a manifest entry for the headers that :func:`_collect_headers_from_tokens` gave.

    None (libclang did not load the unit) gives no headers and
    ``needs_reparse``: the index does not hold the unit, thus it is not
    current until a run parses it.
    """
    if headers is None:
        return {"headers": [], "needs_reparse": True}
    return {"headers": headers}


def _collect_headers_from_tokens(
    tu,
    project_root: Path,
    build_dir_patterns: list[str] | None = None,
    header_table: dict[str, dict] | None = None,
) -> list[str] | None:
    """Collect the paths of the headers this TU includes, hashing each once.

    Returns the paths as stored in the manifest, or None when libclang did
    not load the unit (:func:`headers_entry` makes such an entry stale).  The hash and the
    ``generated`` flag go into *header_table*, keyed by path — a file included
    by 300 TUs is hashed on the first TU that reaches it and looked up by the
    other 299.  On the Mbed project that is 1 037 hashes instead of 86 686.

    Pass a fresh dict per manifest, not per TU; the table is the manifest's
    ``headers`` section and must span every entry.  When *header_table* is
    ``None`` a throwaway table is used, which only makes sense for a caller
    that wants the path list alone.

    WHY libclang token stream: libclang's ``get_includes()`` returns the
    ACTUAL resolved header set after preprocessing — including files pulled
    in via nested ``#include`` chains, ``-include`` forced headers, and
    platform-conditional ``#ifdef`` branches.  This is more accurate than
    parsing ``.d`` files, which can miss headers from different build configs
    or become stale after incremental builds.

    Paths inside *project_root* are stored relative so the manifest is
    portable across machines.  Paths outside (SDK, framework, system headers)
    are stored absolute.

    *build_dir_patterns* are passed through to ``_is_generated_header``
    so that the builder's actual build-output directories (not just the
    hardcoded fallback set) are used to mark generated headers.
    """
    from fw_context_mcp.indexer.symbols import _get_index

    from ._libclang import cindex as cx

    try:
        translation_unit = _get_index().parse(
            str(tu.file),
            args=tu.clang_args,
            options=cx.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD,
        )
        includes = list(translation_unit.get_includes())
    except (cx.TranslationUnitLoadError, ValueError, TypeError, RuntimeError, AttributeError) as error:
        # libclang did not load the unit (its source is not there, for
        # example): the headers are not known.  None, not an empty list:
        # the caller marks the entry needs_reparse, as an incomplete index
        # is never current.  An empty list read as a unit without headers,
        # and a change of a header then did not show.
        # TranslationUnitLoadError derives from Exception, thus it is named.
        log.warning(
            "manifest: libclang did not load %s (%s); the unit is parsed again in the next run", tu.file, error,
        )
        return None

    if header_table is None:
        header_table = {}
    seen: set[str] = set()
    headers: list[str] = []

    for inc in includes:
        abs_path = str(inc.include.name)
        if abs_path in seen:
            continue
        seen.add(abs_path)

        resolved = canonical_path(abs_path)
        # Everything get_includes() returns was reached by an #include, so it
        # IS a header — whatever it is called.  There used to be an extension
        # whitelist here ({.h .hpp .hxx .hh .inl}), and it silently dropped
        # every extensionless C++ standard header (<algorithm>, <bit>) and
        # every .tcc template body.  Two consequences, both measured on
        # The ESP32 project: the coverage purge deleted 29 such files and 1810 symbols
        # because the manifest did not list them, and a toolchain upgrade
        # could change any of them without marking a single TU stale, because
        # no hash was recorded to compare.  A whitelist of "what counts as a
        # header" cannot be kept complete; not filtering can.
        rel = index_key(resolved, project_root)

        headers.append(rel)
        if rel not in header_table:
            header_table[rel] = {
                "hash": compute_source_hash(resolved),
                "generated": _is_generated_header(rel, build_dir_patterns),
            }

    return headers


def generate(
    compile_commands_path: Path,
    db_dir: Path,
    project_root: Path,
    units: list,
    macros: dict[str, str] | None = None,
    build_dir_patterns: list[str] | None = None,
    config_hash: str = "",
    scope: list[str] | None = None,
    vendor_patterns: list[str] | None = None,
    *,
    transient_defines: Collection[str],
) -> str:
    """Generate ``manifest.json`` from compile_commands + libclang token stream.

    Args:
        compile_commands_path: Path to ``compile_commands.json`` (for recording only).
        db_dir: Index directory where ``manifest.json`` will be written.
        project_root: Project root for relative path resolution.
        units: List of ``CompilationUnit`` objects (from ``parse_compile_commands``).
        macros: Optional pre-computed macro dictionary from ``clang -dM -E``.
        build_dir_patterns: Optional patterns for build-output directories
            (e.g. ``["BUILD/", ".pio/"]``).  Used to mark generated headers.
        config_hash: Optional pre-computed config_hash.  When empty, the hash
            is computed from the manifest dict (backward-compatible fallback).
        vendor_patterns: The effective vendor/SDK set this build used.  Stored
            so the query layer reads the same boundary the indexer applied
            instead of deriving its own.
        transient_defines: ``[index] transient_defines``, for the flags hash
            of each entry and for the fallback config_hash.

    Returns:
        The ``config_hash`` — SHA-256 of the structural part of the manifest.
    """
    from fw_context_mcp.config.settings import derive_project_id

    entries: list[dict] = []
    # Shared across every entry — see MANIFEST_FORMAT for why.
    header_table: dict[str, dict] = {}
    arg_sets: list[list[str]] = []
    t0 = time.monotonic()

    for unit in units:
        source_rel = index_key(unit.file, project_root)

        source_hash = compute_source_hash(unit.file.resolve())
        headers = _collect_headers_from_tokens(
            unit, project_root, build_dir_patterns, header_table
        )

        entry: dict = {
            "file": source_rel,
            "directory": str(unit.directory) if unit.directory else str(project_root),
            "arg_set": _intern_arguments(unit.clang_args, arg_sets),
            "source_hash": source_hash,
            **headers_entry(headers),
            "flags_hash": (
                compute_flags_hash(unit.raw_entry, transient_defines=transient_defines)
                if unit.raw_entry else ""
            ),
        }
        entries.append(entry)

    manifest: dict = {
        "_format": MANIFEST_FORMAT,
        "compile_commands_path": str(compile_commands_path),
        "project_root": str(project_root),
        "arg_sets": arg_sets,
        "headers": header_table,
        "entries": entries,
    }
    tu_exts, header_exts = derive_extension_sets(compile_commands_path, header_table)
    manifest["tu_extensions"] = tu_exts
    manifest["header_extensions"] = header_exts
    if macros:
        manifest["macros"] = macros
    if build_dir_patterns:
        manifest["build_dir_patterns"] = build_dir_patterns
    # `is not None`: an empty set is the correct answer for a project whose
    # SDK lives outside it, and a missing key means something else entirely.
    if vendor_patterns is not None:
        manifest["vendor_patterns"] = vendor_patterns

    if not config_hash:
        # Backward-compatible fallback — compute hash from manifest dict.
        # New callers should pass config_hash computed from the normalized
        # compile_commands.json instead.
        project_id = derive_project_id(project_root)
        config_hash = compute_config_hash(
            units, project_root, project_id, build_dir_patterns, scope=scope, db_dir=db_dir,
            transient_defines=transient_defines,
        )

    manifest["config_hash"] = config_hash
    manifest_json = json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False)
    write_text_atomic(_manifest_path(db_dir, config_hash), manifest_json)

    elapsed = time.monotonic() - t0
    # Both numbers, because their ratio is the whole point of the /2 format:
    # references are what /1 stored, distinct files are what /2 stores.
    reference_count = sum(len(e.get("headers", [])) for e in entries)
    log.info(
        "manifest.json written: %d TUs, %d distinct headers (%d references), "
        "%d arg sets, config_hash=%s  %s",
        len(entries),
        len(header_table),
        reference_count,
        len(arg_sets),
        config_hash[:12],
        f"{elapsed:.1f}s",
    )

    return config_hash


def _manifest_path(db_dir: Path, config_hash: str) -> Path:
    """Return the per-``config_hash`` manifest path.

    WHY per-hash: multi-variant builds produce one manifest per (variant,
    image) — a single ``manifest.json`` would be overwritten by each build.
    The file is keyed by ``config_hash`` (content-addressable, stable).
    """
    return db_dir / f"manifest.{config_hash}.json"


# Keyed by (manifest path, mtime_ns) so a rewritten manifest misses.  Only the
# small list is retained — never the parsed manifest, which is 150 MB+ of
# Python objects for a large project and would sit in the MCP server for its
# whole life.
_BUILD_PATTERNS_CACHE: dict[tuple[str, int], dict] = {}

# The top-level keys a reader on the query path may need.  All short, all
# read from one parse — adding a second cache would mean a second parse of
# the same 52 MB file.
_CHEAP_KEYS = ("build_dir_patterns", "tu_extensions", "header_extensions")


def _load_cheap_keys(db_dir: Path, config_hash: str) -> dict:
    """Return the short top-level manifest keys, cached across calls.

    WHY this exists rather than ``load(...)[key]``: the staleness helpers on
    the MCP query path need nothing else from the manifest, and parsing the
    whole file to reach one short list is the most expensive thing they do.
    Measured on the Mbed project (876 TUs), the manifest is 52 MB and takes 109 ms
    to read and parse — paid on EVERY query routed through
    ``_with_stale_recovery``.

    The first call after an index still parses once; every later one is a
    dict lookup.  Only the short lists are kept, so the cost is bytes rather
    than the hundreds of megabytes a parsed manifest occupies.
    """
    path = _manifest_path(db_dir, config_hash)
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return {}
    cached = _BUILD_PATTERNS_CACHE.get(key)
    if cached is not None:
        return cached
    manifest = load(db_dir, config_hash)
    cheap = {k: list(manifest.get(k, [])) for k in _CHEAP_KEYS} if manifest else {}
    # One project has one active manifest; bound the dict so a long-running
    # server that reindexes repeatedly cannot accumulate entries.
    if len(_BUILD_PATTERNS_CACHE) > 32:
        _BUILD_PATTERNS_CACHE.clear()
    _BUILD_PATTERNS_CACHE[key] = cheap
    return cheap


def load_tu_extensions(db_dir: Path, config_hash: str) -> frozenset[str] | None:
    """Return the suffixes this build compiles, or None when unknown.

    None means the manifest predates the key or does not exist.  The caller
    then falls back to the compiler rules in ``utils.TU_EXTENSIONS``, which
    is what a project without a manifest — manual mode, a first run — needs
    anyway.
    """
    exts = _load_cheap_keys(db_dir, config_hash).get("tu_extensions")
    return frozenset(exts) if exts else None


def load_header_extensions(db_dir: Path, config_hash: str) -> frozenset[str] | None:
    """Return the suffixes of the headers this build includes, or None."""
    exts = _load_cheap_keys(db_dir, config_hash).get("header_extensions")
    return frozenset(exts) if exts else None


def load_build_dir_patterns(db_dir: Path, config_hash: str) -> list[str]:
    """Return just ``build_dir_patterns``, cached across calls.

    WHY this exists rather than ``load(...)["build_dir_patterns"]``: the
    staleness helpers on the MCP query path need nothing else from the
    manifest, and parsing the whole file to reach one short list is the most
    expensive thing they do.  Measured on the Mbed project (876 TUs), the manifest
    is 52 MB and takes 109 ms to read and parse — paid on EVERY query routed
    through ``_with_stale_recovery``, to obtain a list of two or three
    strings.

    Shares one parse with the other cheap keys — see ``_load_cheap_keys``.
    """
    return _load_cheap_keys(db_dir, config_hash).get("build_dir_patterns", [])


def _read_manifest_file(manifest_path: Path) -> dict | None:
    """Parse one manifest file, or return None when it is unusable.

    A manifest written by an older format is rejected rather than migrated.
    Its entries carry per-TU header records and argument lists that the /2
    readers do not understand, and a silent misread would look like "this TU
    has no headers" — which marks nothing stale and freezes the index.
    Returning None makes the caller treat the build as un-indexed, and the
    reindex that follows writes the current format.
    """
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Failed to load %s: %s", manifest_path.name, exc)
        return None
    if not isinstance(data, dict):
        log.warning("Ignoring %s: not a JSON object", manifest_path.name)
        return None
    stored_format = data.get("_format")
    if stored_format != MANIFEST_FORMAT:
        log.info(
            "Ignoring %s: format %r, this build reads %r",
            manifest_path.name, stored_format, MANIFEST_FORMAT,
        )
        return None
    return data


def load_build_dir_patterns_any(db_dir: Path) -> list[str]:
    """Return ``build_dir_patterns`` for the newest manifest in *db_dir*.

    Same purpose as :func:`load_build_dir_patterns`, for the caller that does
    not know the active config_hash yet — the file-watch daemon reads the
    patterns before it has resolved a build.
    """
    try:
        newest = max(
            db_dir.glob("manifest.*.json"), key=lambda p: p.stat().st_mtime, default=None
        )
    except OSError:
        return []
    if newest is None:
        return []
    config_hash = newest.name.removeprefix("manifest.").removesuffix(".json")
    return load_build_dir_patterns(db_dir, config_hash)


def load(db_dir: Path, config_hash: str | None = None) -> dict | None:
    """Load the manifest for *config_hash* from *db_dir*, or None.

    With *config_hash*, reads ``manifest.<config_hash>.json``.  Without it,
    returns the most recently modified ``manifest.*.json`` — a best-effort
    fallback for callers that only need ``build_dir_patterns`` and do not
    know the active build yet (e.g. the file-watch daemon).
    """
    if config_hash:
        manifest_path = _manifest_path(db_dir, config_hash)
        if not manifest_path.exists():
            return None
        return _read_manifest_file(manifest_path)

    candidates: list[Path] = []
    try:
        candidates = sorted(
            db_dir.glob("manifest.*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    for manifest_path in candidates:
        data = _read_manifest_file(manifest_path)
        if data is not None:
            return data
    return None


def compute_structural_hash(
    compile_commands_path: Path,
    project_root: Path,
    units: list,
    build_dir_patterns: list[str] | None = None,
    project_id: str = "",
    scope: list[str] | None = None,
    *,
    transient_defines: Collection[str],
) -> str:
    """Compute the config_hash from structural build identity — no I/O, no libclang.

    Uses the normalized compile_commands.json hashing via
    :func:`compute_config_hash`.  Does **not** write ``manifest.json``
    to disk.  Useful for comparing against a stored manifest to detect
    structural changes.

    Returns the *config_hash* string.
    """
    from fw_context_mcp.config.settings import derive_project_id

    if not project_id:
        project_id = derive_project_id(project_root)
    return compute_config_hash(
        units, project_root, project_id, build_dir_patterns, scope=scope,
        transient_defines=transient_defines,
    )


def build_preliminary(
    compile_commands_path: Path,
    db_dir: Path,
    project_root: Path,
    units: list,
    build_dir_patterns: list[str] | None = None,
    project_id: str = "",
    scope: list[str] | None = None,
    *,
    transient_defines: Collection[str],
) -> str:
    """Build a preliminary ``manifest.json`` from structural data only — no libclang.

    WHY preliminary: full manifest generation (with ``_collect_headers_from_tokens``)
    requires parsing every TU with libclang, which can take minutes on large projects.
    This function captures the structural identity (files, directories, compiler flags)
    immediately so staleness checks (the config_hash comparison) work BEFORE the full
    parse phase.  If the config_hash matches the stored manifest, we know the build
    structure hasn't changed and can proceed to incremental header updates.

    Creates a manifest with ``file``, ``directory``, and ``arguments`` for each
    translation unit, leaving ``source_hash`` and ``headers`` empty.  The
    config_hash is computed from the normalized compile_commands.json via
    :func:`compute_config_hash`, so it stays stable when the real manifest
    (with headers) is generated later.

    This is cheap — no file I/O beyond reading ``compile_commands.json``,
    no libclang parsing.
    """
    from fw_context_mcp.config.settings import derive_project_id

    if not project_id:
        project_id = derive_project_id(project_root)

    config_hash = compute_config_hash(
        units, project_root, project_id, build_dir_patterns, scope=scope, db_dir=db_dir,
        transient_defines=transient_defines,
    )

    # Build entries for the manifest file
    entries: list[dict] = []
    arg_sets: list[list[str]] = []
    for unit in units:
        source_rel = index_key(unit.file, project_root)

        entries.append({
            "file": source_rel,
            "directory": str(unit.directory) if unit.directory else str(project_root),
            "arg_set": _intern_arguments(unit.clang_args, arg_sets),
            "source_hash": "",
            "headers": [],
        })

    manifest: dict = {
        "_format": MANIFEST_FORMAT,
        "compile_commands_path": str(compile_commands_path),
        "project_root": str(project_root),
        "arg_sets": arg_sets,
        # Empty until generate() runs — a preliminary manifest has no hashes.
        "headers": {},
        "entries": entries,
    }
    if build_dir_patterns:
        manifest["build_dir_patterns"] = build_dir_patterns
    # The units are known even in a preliminary manifest; the headers are
    # not, and an empty list there is the honest answer rather than a guess.
    tu_exts, _ = derive_extension_sets(compile_commands_path, None)
    manifest["tu_extensions"] = tu_exts
    manifest["header_extensions"] = []

    manifest["config_hash"] = config_hash
    manifest_json = json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False)
    db_dir.mkdir(parents=True, exist_ok=True)

    # Don't overwrite an existing manifest that already has full header-hash
    # data just because the structural config_hash changed (e.g. a new
    # -Wno-unused flag was added to compile_commands.json).  The preliminary
    # manifest has empty source_hash/headers — writing it would degrade the
    # on-disk manifest.  _update_manifest_after_index will handle the
    # regeneration when it detects the degraded entries.
    manifest_path = _manifest_path(db_dir, config_hash)
    existing = load(db_dir, config_hash)
    if existing is not None:
        existing_entries = existing.get("entries", [])
        if existing_entries and existing_entries[0].get("source_hash"):
            # Existing manifest has real data — keep it, don't overwrite
            log.info(
                "manifest.json (preliminary): skipped — existing manifest has %d TUs with full hashes, "
                "config_hash=%s (was %s)",
                len(existing_entries),
                config_hash[:12],
                existing.get("config_hash", "")[:12],
            )
            return config_hash

    write_text_atomic(manifest_path, manifest_json)
    log.info("manifest.json (preliminary): %d TUs, config_hash=%s", len(entries), config_hash[:12])
    return config_hash


def build_scope(
    variant: str = "",
    image: str = "",
    env: dict[str, str] | None = None,
) -> list[str]:
    """Build the canonical scope token list that enters ``config_hash``.

    WHY scope: two (variant, image) builds may compile the same shared source
    (``proj/common/*.c``) with identical normalized flags after build-dir paths
    are stripped — the raw compile_commands hash could collide.  Folding
    variant/image/env into the hash disambiguates them explicitly.  Empty parts
    are omitted so single-project builds (variant='' image='' env={}) produce
    the exact same hash as before this feature.  ``env`` is serialized with
    sorted keys so the hash is deterministic across dict ordering.
    """
    tokens: list[str] = []
    if variant:
        tokens.append(variant)
    if image:
        tokens.append(image)
    if env:
        tokens.append("env:" + json.dumps(dict(sorted(env.items()))))
    return tokens


def compute_config_hash(
    units: list,
    project_root: Path,
    project_id: str,
    build_dir_patterns: list[str] | None = None,
    scope: list[str] | None = None,
    db_dir: Path | None = None,
    *,
    transient_defines: Collection[str],
) -> str:
    """Return SHA-256 of the build's **compilation dialect**.

    The hash answers exactly one question: *could the same source text compile
    to something different now?*  Only two kinds of flag can change that
    answer, so only those are hashed:

    1. ``-D`` macros — they flip ``#ifdef``, so they change which code exists.
    2. Dialect / target flags (``-std``, ``-mcpu``, ``-f*``, ``-O*``, …) —
       they change what the parser accepts and how it behaves.

    Everything else is deliberately excluded:

    - **The translation-unit list.**  Which files exist is not build identity.
      Including it meant adding one ``.c`` file minted a new identity for
      every unchanged TU, and their rows then had to be migrated to it.  That
      migration was the "reuse" tier, and it was incomplete: rows owned by a
      header stayed under the old hash and retention deleted them.
    - **Include search paths INSIDE the project** (``-I``, ``-isystem``,
      ``-include``, …).  This is where per-directory variance lives —
      the ESP32 project has 14 distinct flag-sets but 208 distinct include paths, and
      the Mbed project has 268 in-project ones.  A directory that moves inside the
      project does not change what the compiler reads.

    An include path OUTSIDE the project is KEPT, because it names the
    toolchain and the SDK.  Two toolchains must map to two config_hash
    values: rows parsed against different system headers cannot share one
    build.  Those paths go in as the INTERSECTION over the units, so a path
    that only some units carry stays out — otherwise the translation-unit
    list comes back into the hash through the side door.
    - **Build-output paths**, whether they arrive as a path flag or embedded
      in another flag, detected via *build_dir_patterns*.
    - **The ``-D`` macros of *transient_defines*** (``[index]
      transient_defines``: build times, build counters).  Their value changes
      in each build, and each build would get a new identity.  The same list
      goes to compute_flags_hash, see :func:`drop_transient_defines`.

    Flag order and TU order do not matter: both accumulate into sets.

    What detects real change is therefore split by scope: this hash for the
    dialect, and the manifest entry of each listing for the rest — the hash
    of the source, of each header, and of the flags of that listing — and
    the manifest entry list for which files belong to the build at all.

    The flags hash of an entry holds every include path, thus it sees a
    changed include path too.  The out-of-project paths belong in THIS hash
    for another reason: they name the toolchain, and two toolchains must be
    two builds (see the path pass below).

    The canonical JSON is written to
    ``<db_dir>/<project_id>/compile_commands.<hash>.json``
    as a debug artifact — ``diff`` between two versions shows only
    semantic differences.

    Returns the *config_hash* hex string.
    """
    # Path-bearing flags — consumed and dropped, see the docstring.
    _PATH_PREFIXES = ("-I", "-isystem", "-idirafter", "-iquote", "-include", "-imacros")
    _PATH_EQ_PREFIXES = ("--sysroot=",)

    # Build-output directory patterns from the build system.
    # When no patterns are provided, no arguments are filtered.
    _markers: tuple[str, ...] = tuple(build_dir_patterns) if build_dir_patterns else ()

    def _is_build_output(arg_value: str) -> bool:
        return any(marker in arg_value for marker in _markers)

    def _is_outside_project(path_value: str) -> bool:
        """Is *path_value* outside the project tree and outside the build tree?

        Does no I/O: compute_structural_hash() documents this code path as
        "no I/O, no libclang", so this function does not call Path.resolve().
        normalize_args() already resolved the relative paths, and an absolute
        path arrives as the build system wrote it, which is stable between
        runs.
        """
        if _is_build_output(path_value):
            return False
        p = Path(path_value)
        if not p.is_absolute():
            # normalize_args resolves an include path against the translation
            # unit's directory, so a relative path here is not a search path.
            return False
        try:
            p.relative_to(project_root)
        except ValueError:
            return True
        return False

    def _is_dialect_token(token: str) -> bool:
        """Does *token* belong to the build's compilation dialect?

        A dialect flag always starts with '-'.  Anything else is a filename or
        a stray value.  The pre-pass joins every separated flag with its
        value, so a bare token that arrives here belongs to no flag.

        This test compared the token SUFFIX against a source-extension
        whitelist and an output-extension one before.  A whitelist of "what counts as a source file"
        cannot stay complete, and a suffix outside the list put a filename
        into the hash — the translation-unit coupling that this function
        exists to remove.  The rule above needs no list.

        The rule does NOT mean the hash holds no project path.  A path can
        ride inside a non-path flag, and -fmacro-prefix-map=<project>=NAME
        stays.  That flag has one value per build, not one per translation
        unit, so it makes no churn.
        """
        if not token.startswith("-"):
            return False
        if token in _TRANSIENT_DROP or token in _DROP_WITH_ARG:
            return False
        # A build-output path can ride inside a non-path flag
        # (-Wl,-Map=BUILD/x.map, -fprofile-dir=BUILD/...).  Those names
        # change per build without changing semantics.
        return not _is_build_output(token)

    # Accumulated across ALL translation units, deduplicated: a macro or
    # dialect flag anywhere in the build is part of that build's identity,
    # and it counts once no matter how many TUs carry it.  (Measured: the STM32 project has
    # an identical -D set on all 216 TUs; the ESP32 project has exactly one macro
    # that varies, ARDUINO_CORE_BUILD on 46 of 114.)
    defines: set[str] = set()
    dialect: set[str] = set()
    # Out-of-project include paths go in as the INTERSECTION over translation
    # units, not as the union.  A path that only some units carry is per-unit
    # state, and to put it in would put the translation-unit list back into
    # the hash: on the Zephyr project one generated unit,
    # validate_binding_headers.c, carries 11 devicetree binding headers, so
    # the union moves each time the board overlay changes.  The intersection
    # does not move.  Measured over 2 052 translation units in 7 real builds:
    # no single unit changes it, and it still holds all 16 toolchain
    # directories.
    #
    # A running intersection needs no list of per-unit sets, and `None` for
    # "no unit seen yet" removes the empty-build special case.
    external: set[str] | None = None
    for unit in units:
        # ── Pre-pass: collapse space-separated -D NAME=VALUE → -DNAME=VALUE ──
        # Sorting alphabetically (next step) would separate "-D" from its value
        # token — join them first so the sort is semantically safe.
        raw_args = unit.clang_args
        # The unit's own source file, by basename.  The join below must not
        # take it for the value of the flag in front of it: "-c main.c" would
        # become "-cmain.c" and put the translation-unit list back into the
        # hash.  normalize_args() strips the positional tokens on the
        # production path, but this function does not trust its caller — see
        # _is_dialect_token().  Read without resolve(): this code path is
        # documented as "no I/O".
        source_name = Path(str(unit.file)).name
        collapsed_args: list[str] = []
        j = 0
        while j < len(raw_args):
            a = raw_args[j]
            if a in _DROP_WITH_ARG:
                # -o, -MF, -MT, -MQ: the flag AND its value go.  Without this
                # the join below would attach the value and hide it from
                # _is_dialect_token(), which only recognises the bare flag.
                j += 2 if (j + 1 < len(raw_args) and not raw_args[j + 1].startswith("-")) else 1
                continue
            if a == "-D" and j + 1 < len(raw_args):
                collapsed_args.append(f"-D{raw_args[j + 1]}")
                j += 2
            elif a.startswith("-D") and len(a) > 2:
                collapsed_args.append(a)
                j += 1
            # Join ANY flag with a following non-flag token, before the sort.
            # The path pass below pairs a flag with its neighbour BY POSITION,
            # and the sort has already moved each value away from its flag.
            # Measured on the Zephyr project, one build of 257 translation units:
            # a sorted -isystem consumed -mabi=aapcs 230 times, and it left
            # its own directory in the set as a token with no flag.
            #
            # WHY no list of "flags that take a value": such a list cannot
            # stay complete, and _is_dialect_token() drops what it forgets.
            # Measured on the STM32 project, the forgotten ones were
            # "--param max-inline-insns-single=500" and the separated
            # --sysroot form, which carries the toolchain root.
            #
            # Two structural guards keep a stray token out, so the join
            # needs no list of flag names either.  A flag that already holds
            # an '=' carries its own value and takes no second one
            # (-std=c11, -mcpu=cortex-m4, -Wl,-Map=x.map), and the unit's own
            # source file is never a value.  normalize_args() removes the
            # positional tokens on the production path, but this function
            # does not trust its caller — see _is_dialect_token().
            elif (
                a.startswith("-")
                and "=" not in a
                and j + 1 < len(raw_args)
                and not raw_args[j + 1].startswith("-")
                and Path(raw_args[j + 1]).name != source_name
            ):
                collapsed_args.append(f"{a}{raw_args[j + 1]}")
                j += 2
            else:
                collapsed_args.append(a)
                j += 1

        # The macros of transient_defines go AFTER the pre-pass, which made
        # each of them one -DNAME token.  Before the pre-pass, a removed
        # macro no longer separates its two neighbours, and the join puts
        # them into one token: "-mthumb -DBUILD_ID=1 x.c" became
        # "-mthumbx.c", and the config_hash of the build changed.
        collapsed_args = drop_transient_defines(collapsed_args, transient_defines)

        # Normalize arguments: sort, then process path-bearing flags
        args = sorted(collapsed_args)
        normalized_args: list[str] = []
        # The out-of-project paths of THIS unit.  _is_build_output is tested
        # while they are collected, because the running intersection below
        # bypasses _is_dialect_token().
        tu_external: set[str] = set()

        i = 0
        while i < len(args):
            arg = args[i]
            handled = False

            # ── Path-bearing flags ──
            # Include search paths INSIDE the project are dropped.  Paths
            # outside it are kept.  The two answer different questions.
            #
            # An in-project path is per-unit state.  The Mbed project has 268 of
            # them, and they move when a directory moves.  A moved directory
            # does not change what the compiler reads.
            #
            # An out-of-project path names the toolchain and the SDK.  Those
            # are the system headers that the parse reads.  Measured: 16
            # toolchain directories on every translation unit of a Zephyr
            # build and of a PlatformIO build.
            #
            # A toolchain update creates a new build IDENTITY.  Two
            # toolchains must map to two config_hash values: rows parsed
            # against different system headers cannot share one build, and a
            # variant project would mix them under a single hash.  That is
            # what this path pass buys, and the full reindex it causes is
            # intended.
            #
            # Detection is a separate question, answered elsewhere: the
            # staleness pass hashes every header the units include, so it
            # sees a content change at an unchanged path, and the flags hash
            # of each manifest entry sees a changed path.
            for prefix in _PATH_PREFIXES:
                if arg == prefix:
                    # Dangling: the pre-pass joined every real pair, so a
                    # bare prefix here has no value.  Consume the flag alone.
                    # When this branch consumed args[i + 1], it removed a
                    # sorted neighbour that belongs to no flag.
                    i += 1
                    handled = True
                    break
                elif arg.startswith(prefix) and len(arg) > len(prefix):
                    # Concatenated form: -I/path/to/include
                    if _is_outside_project(arg[len(prefix):]):
                        tu_external.add(arg)
                    i += 1
                    handled = True
                    break

            if handled:
                continue

            for prefix in _PATH_EQ_PREFIXES:
                if arg.startswith(prefix):
                    # --sysroot= is a toolchain root by definition, so it is
                    # kept whenever it points outside the project.
                    if _is_outside_project(arg[len(prefix):]):
                        tu_external.add(arg)
                    i += 1
                    handled = True
                    break

            if handled:
                continue

            # Non-path argument — keep as-is
            normalized_args.append(arg)
            i += 1

        # Split this TU's surviving flags into the two things that define
        # the compilation dialect.  The TU's own identity is deliberately
        # NOT recorded — see the canonical dict below.
        for token in normalized_args:
            if token.startswith("-D"):
                defines.add(token)
            elif _is_dialect_token(token):
                dialect.add(token)

        # The attached token goes into the intersection, not the bare path:
        # it keeps the invariant that a dialect token starts with '-', and it
        # records WHICH flag carried the path.
        external = tu_external if external is None else external & tu_external

    if external:
        dialect |= external

    canonical: dict = {
        # /1 keyed the hash on the per-TU {file, arguments} list.  /2 removed
        # that list.  /3 marks the change of the STORED ROWS, not of the
        # question this function asks: from /3 on, ``files.content`` and
        # ``symbols.source`` hold only the lines that the preprocessor took.
        # Before it, an inactive #ifdef branch stayed in both, and a dead
        # block inside a function body was invisible as dead.  /4 marks a
        # second change of the stored rows: ``files.content`` holds the
        # comments and the preprocessor directives of every file, which the
        # one-line-per-token rule and the token-free headers had dropped.
        # /5 marks a third change: ``symbols.source`` holds a definition that
        # begins and ends on one line, ``macros.is_function_like`` says
        # whether a macro takes arguments, and ``symbols.template_usr`` links
        # an instance to its template.  Each of the three held a constant
        # before, thus no answer over them could be right.  ``macros.value``
        # also lost the parameter list it used to carry — that text is now
        # ``macros.params``.  /6 marks a fourth change: a build with a GCC
        # compiler is parsed with the system headers and the macros of its
        # own driver (``_driver_query``).  Before it, an ESP32 or AVR build
        # was parsed with the headers and the #if branches of the host.
        # /7 marks a fifth change: ``files.content`` of each file that only
        # assembly units read comes from the preprocessor record of libclang,
        # and a file that a C unit also reads keeps the C text.  Before it, the
        # assembly pass wrote the ``clang -E`` view over the C text: each
        # directive was blank, and a short skipped block read as live.
        # /8 marks a sixth change: ``refs`` holds no call edge that a name in
        # the text gave, and each constructor edge goes to the constructor
        # that the compiler selected.  A changed TU alone rewrites its refs,
        # thus without a new config_hash an unchanged TU kept its old edges.
        # /9 marks the move from libclang 18 to libclang 22 (libclang-ng) and
        # the compiler headers of clang 22.  Another parser gives other rows:
        # the binding of libclang 18 raised ValueError for the C++20 cursor
        # kinds that it did not know, and libclang 18 gave an error for each
        # ``__malloc__(dealloc)`` attribute of a Zephyr header.
        # /10 marks the key of a row of ``refs``: one reference site of one
        # caller, with its column and the analyses that found it (origins).
        # Before it, two calls on one line were one row, and two slots of
        # one function inside a body were one row.
        # /11 marks the edges of template instances: an edge to an implicit
        # instance goes to the template, and the calls in the bodies of the
        # instances are edges (origins INSTANTIATION, ref_producers).
        # /12 marks the link name of each symbol (``symbols.link_name``): the
        # assembly pass resolves a vector slot or an alias by it.  A changed
        # TU alone writes its symbols again, thus without a new config_hash
        # an unchanged C unit kept rows with no link name.
        # /13 marks the references with no name resolution (no origin
        # `text`) and the slot facts of the template instances: an
        # unchanged unit kept its rows from the text and had no facts of its
        # instances.
        # /14 marks the overrides from the compiler and the slot facts of an
        # integer or a `void *` place: an unchanged unit kept the overrides
        # of the match of names and its casts as escapes.
        # /15 marks the place of each `static` function that a unit names
        # (`internal_decls`): an unchanged unit had no such rows, thus a
        # call from a C unit to a function of a header kept the USR of C.
        # /16 names the file of an internal USR by a key of its path
        # (`_usr.file_key`): an unchanged unit kept the USRs with the base
        # name, and they named no symbol.
        # /17 writes the place of each anonymous type into its USR: an
        # unchanged unit kept the USRs with no place.
        # /18 writes the place of the definition of each named type, and the
        # key of its target into a typedef: an unchanged unit kept the USRs
        # with no place.
        # /19 writes each key of a file by path_key (the case of the disk, and
        # "/" on Windows), and is_project by sdk_detect.classify_key: an
        # unchanged unit kept the rows of the old keys, and no run lowers
        # is_project.  It also writes the expanded values of the macros by
        # the units that read each file (macros.store_values_of_build).
        # /20 marks the slot facts of a declaration that a macro argument
        # initializes, and the calls by a name in parentheses: an unchanged
        # unit kept no such fact, and the address of the function as an
        # `indirect` reference.
        #
        # WHY the format version belongs in THIS hash: a new config_hash
        # leaves no row for the build, thus a plain `fw-context index` writes
        # every file and every body again.  A bump of the schema version
        # cannot do the same job — the migration keeps the rows, and the
        # content pass skips a file that already holds text, thus the stale
        # text survives until `index --force`.
        #
        # Every existing index therefore gets one final reindex, which is
        # intended.
        "_format": "fw-context-cc/20",
        "project_root": str(project_root),
        # WHY only these two: config_hash answers "could the same source text
        # compile to something different now?"  Macros flip #ifdef, and the
        # standard / target / dialect flags change what the parser accepts.
        # Nothing else can change the meaning of unchanged source.
        #
        # WHY the translation-unit list is absent: it made adding one .c file
        # mint a new build identity for every unchanged TU, whose rows then
        # had to be migrated to it.  That migration was the reuse tier, and it
        # was incomplete — rows owned by a header stayed behind under the old
        # hash and retention deleted them.  Which files exist is recorded in
        # the manifest entries; whether one changed is answered by
        # ``files.source_hash`` and ``files.flags_hash``; whether one left the
        # build is answered by comparing the manifest to the files table.
        "defines": sorted(defines),
        "dialect": sorted(dialect),
    }
    if scope:
        canonical["scope"] = scope

    canonical_json = json.dumps(canonical, sort_keys=True, indent=2, ensure_ascii=False)
    config_hash = hashlib.sha256(canonical_json.encode()).hexdigest()

    # Write canonical JSON as a debug artifact under the configured index dir
    # (db_dir), never ~/.fw-context/index.  db_dir is None only on the no-I/O
    # path (compute_structural_hash) — skip the artifact there so no stray
    # file escapes test isolation (FW_CONTEXT_INDEX_DIR).
    #
    # db_dir is the database directory of the project, which already holds
    # the project id, and the manifest of the same hash goes there too.  The
    # artifact went to `db_dir / project_id` before, where no cleanup looks:
    # see `_embedding._cleanup_orphaned_cc_artifacts`, which removes those.
    if db_dir is not None:
        db_dir.mkdir(parents=True, exist_ok=True)
        out_path = db_dir / f"compile_commands.{config_hash}.json"
        try:
            out_path.write_text(canonical_json, encoding="utf-8")
        except OSError:
            pass  # best-effort — hash is already computed

    return config_hash


def _hash_with_cache(path: Path, hash_cache: dict[str, str] | None) -> str:
    """Return the SHA-256 of *path*, memoized in *hash_cache* by resolved path.

    WHY a cache: a project header included by 300 TUs is asked for by the
    staleness pre-pass and again by every per-TU check.  Without memoization
    each of those reads and hashes the same file, which dominates the cost of
    an otherwise no-op index run on large codebases.

    Callers that pass ``None`` get the uncached behaviour.
    """
    if hash_cache is None:
        return compute_source_hash(path)
    key = str(path)
    cached = hash_cache.get(key)
    if cached is None:
        cached = compute_source_hash(path)
        hash_cache[key] = cached
    return cached


def merge_header_records(
    manifest: dict,
    header_records: dict[str, dict],
) -> None:
    """Merge fresh header records into the manifest's shared ``headers`` map.

    Merge, do not replace: the hash is newer and wins, but ``generated`` is a
    property of the PATH, not of this parse.  A caller with no
    build_dir_patterns computes False for every header, and ``generated`` is
    a property of the file that the query layer and the coverage purge
    read — to let False overwrite True gives them a wrong answer in silence.

    ONE definition, and every writer of that map calls it.  A second copy of
    this merge is how the defect it fixes came back the first time.
    """
    table = manifest.setdefault("headers", {})
    for path, record in header_records.items():
        existing = table.get(path)
        if existing is not None and existing.get("generated"):
            record = {**record, "generated": True}
        table[path] = record


def check_tu_staleness(
    entry: dict,
    project_root: Path,
    *,
    hash_cache: dict[str, str] | None = None,
    headers: list[dict] | None = None,
    source_hash: str | None = None,
) -> tuple[bool, str | None]:
    """Check whether a translation unit's source or project headers have changed.

    *source_hash* is the current hash of the source file when the caller
    read it already: the index run hashes each source for its decision, and
    a second read of each source here doubled that work.

    *headers* are the entry's resolved header records from
    :func:`tu_headers`.  It is a required argument in practice: the entry
    itself only stores paths, so omitting it checks the source hash alone and
    silently stops tracking headers.  It stays optional so a caller that
    genuinely wants the source-only check can ask for it.

    WHY per-TU staleness: re-parsing every TU on every index run is wasteful
    when only a few source files changed.  This function enables incremental
    indexing — only TUs whose source or project headers changed are re-parsed.

    Every header is re-hashed, and no header keeps its stored hash without a
    re-read.  A vendor header and a header outside the project are re-hashed
    because external code reaches the index THROUGH the project's own units:
    an inline function, a macro, a constexpr, a C++ template, or a struct
    layout expands from the header INTO every unit that includes it.  A
    build-generated header is re-hashed because it carries the configuration
    of the build: ``autoconf.h`` (Zephyr), ``sdkconfig.h`` (ESP-IDF) and
    ``mbed_config.h`` (Mbed) change when ``prj.conf``, ``sdkconfig`` or
    ``mbed_app.json`` changes, and the #ifdefs of the units follow them.
    The rule that trusted it said that its content changes with each build;
    measured on 2026-10-07, it does not: 0 of 212 (NCS), 2 (ESP-IDF), 1 (Mbed)
    and 325 (a real sysbuild project) headers changed between two pristine
    builds, and only the header of the configuration changed after a change
    of it.  Cost: to hash every header of a manifest takes 45 ms.

    An entry marked ``needs_reparse`` is stale whatever its hashes say.  The
    manifest keeps ONE hash per header path and every entry shares it, so a
    unit that another unit's re-parse left behind cannot be told apart by
    the hashes alone.  See ``_headers_moved_on``.

    Compares the stored ``source_hash`` and ``headers[].hash`` from *entry*
    against the current on-disk content.

    Returns:
        ``(stale, new_source_hash)`` — *stale* is True when the TU needs
        re-parsing.  *new_source_hash* is the current SHA-256 of the source
        file (for updating the manifest after reparse), or None when stale
        is False.
    """
    # ── Check source file hash ──
    # WHY key_path alone: a key of the manifest is canonical already (the
    # case of the disk, links resolved), and ``key_path`` makes its path
    # with no call of the file system.  ``canonical_path`` resolved each of
    # the tens of thousands of header records of a large project again in
    # each check, and on macOS also opened each one.
    source_file = key_path(entry["file"], project_root)

    current_source_hash = source_hash if source_hash is not None else compute_source_hash(source_file)
    if current_source_hash != entry.get("source_hash", ""):
        return True, current_source_hash

    if entry.get("needs_reparse"):
        # Another unit refreshed a header that this entry shares.  The shared
        # hash proves nothing about THIS entry's rows any more.
        return True, current_source_hash

    # ── Check header hashes ──
    for h in headers or ():
        p = key_path(h["path"], project_root)

        if _hash_with_cache(p, hash_cache) != h.get("hash", ""):
            return True, current_source_hash

    return False, None


def collect_stale_headers(
    manifest: dict,
    project_root: Path,
    *,
    hash_cache: dict[str, str] | None = None,
) -> set[str]:
    """Return the manifest header paths whose on-disk content has changed.

    WHY this pre-pass exists: a header is not a translation unit, so editing
    one changes the hash of no TU source.  Collecting the changed headers up
    front lets the runner mark each file with a dependent listing for
    re-parsing, every listing of it, and log how many it marked.  The check
    of each entry (check_tu_staleness) reads the same hashes.

    Every header is re-read, as :func:`check_tu_staleness` re-reads it.

    Reads the manifest's ``headers`` map, which already holds each path once,
    so a header shared by 300 TUs is checked once.  Pass *hash_cache* to share
    those hashes with the per-TU staleness checks that follow.

    Returns the paths exactly as stored in the manifest, so the result can be
    fed straight into :func:`tus_affected_by_headers`.
    """
    stale: set[str] = set()

    for header_path, record in (manifest.get("headers") or {}).items():
        # key_path alone: see check_tu_staleness.
        p = key_path(header_path, project_root)

        if _hash_with_cache(p, hash_cache) != record.get("hash", ""):
            stale.add(header_path)

    return stale


def tus_affected_by_headers(manifest: dict, stale_headers: set[str]) -> set[str]:
    """Return ``entry["file"]`` for every TU that includes one of *stale_headers*.

    WHY every dependent TU and not just one: symbols from a shared header are
    stored by whichever TU claims them first in a run.  A TU that keeps its
    old rows would hold the fresh ones out through the
    ``ON CONFLICT(config_hash, usr)`` guard in ``insert_symbols_batch``, so a
    partial re-parse leaves stale line numbers and signatures behind.
    """
    if not stale_headers:
        return set()
    affected: set[str] = set()
    for entry in manifest.get("entries", []):
        # The per-TU list holds paths, so this is a plain membership test.
        if any(path in stale_headers for path in entry.get("headers") or ()):
            affected.add(entry["file"])
    return affected


def update_entry(
    manifest: dict,
    entry_index: int,
    source_hash: str,
    headers: list[str],
    header_records: dict[str, dict] | None = None,
    *,
    flags_hash: str,
    arguments: list[str],
    fatal: Mapping[str, object] = MappingProxyType({}),
) -> None:
    """Update a single translation unit's entry in the manifest in-place.

    Called after a TU has been re-parsed — updates ``source_hash``, the
    ``flags_hash`` and the ``arg_set`` of the flags that the parse used (a
    listing whose flags changed refreshes the entry of its old flags, and
    the two fields must describe the same flags), and the entry's header
    path list, and removes ``needs_reparse``: the parse is the reparse that
    the mark asked for, and check_tu_staleness reads a marked entry as stale
    whatever its hashes say.  *fatal* holds the fields of a parse that
    had a fatal error (:func:`fatal_fields`).  *header_records* carries the
    ``{hash, generated}`` records for those paths and is merged into the manifest's
    shared ``headers`` map; a re-parse that discovered a header no other TU
    has seen must contribute its record, or the path would resolve with an
    empty hash and stay permanently stale.

    The hash of a record already in the map is overwritten, because the
    re-parse just read the file.  ``generated`` is NOT — see
    :func:`merge_header_records`.
    """
    entries = manifest.get("entries", [])
    if entry_index >= len(entries):
        return
    entries[entry_index]["source_hash"] = source_hash
    entries[entry_index]["headers"] = headers
    entries[entry_index]["flags_hash"] = flags_hash
    entries[entry_index]["arg_set"] = _intern_arguments(arguments, manifest.setdefault("arg_sets", []))
    entries[entry_index].pop("needs_reparse", None)
    for key in (PARSE_FATAL, MISSING_INCLUDES):
        entries[entry_index].pop(key, None)
    entries[entry_index].update(fatal)
    if header_records:
        merge_header_records(manifest, header_records)


def mark_entries_behind(
    manifest: dict,
    changed_paths: set[str],
    keep: set[int],
) -> int:
    """Flag each entry that depends on a header another unit refreshed.

    Every changed header counts, as in collect_stale_headers() and
    _headers_moved_on().

    *changed_paths* is the difference of the shared header table, taken
    BEFORE the loop over the re-parsed units, not one time per unit.  A
    per-unit difference makes the second unit read what the first one just
    wrote as somebody else's change.

    *keep* is the set of the INDEXES of the entries this run really
    re-parsed.  Those entries hold current rows and must not be flagged.
    An index, not a file: a file that compile_commands.json lists twice has
    two entries, and a run can parse one listing only (reindex_file of a
    header parses one unit, and a listing can fail to parse).  A set of
    files kept the other listing too, and its rows from the old header text
    stayed in the index with no mark that a later run could see.

    Returns the number of entries flagged.
    """
    if not changed_paths:
        return 0
    flagged = 0
    for idx, entry in enumerate(manifest.get("entries", [])):
        if idx in keep or entry.get("needs_reparse"):
            continue
        if any(path in changed_paths for path in entry.get("headers") or ()):
            entry["needs_reparse"] = True
            flagged += 1
    return flagged


def prune_header_table(manifest: dict) -> int:
    """Drop ``headers`` records no entry references, return how many.

    A re-parse that stops including a header leaves its record behind.  The
    coverage set is built from the per-TU lists, never from this map, so an
    orphan cannot keep a removed file inside the build — but it would still
    make the artifact claim a dependency that no longer exists, and it would
    grow the map without bound across incremental runs.
    """
    table = manifest.get("headers")
    if not table:
        return 0
    referenced: set[str] = set()
    for entry in manifest.get("entries", []):
        referenced.update(entry.get("headers") or ())
    orphans = [path for path in table if path not in referenced]
    for path in orphans:
        del table[path]
    return len(orphans)


def save(manifest: dict, db_dir: Path, config_hash: str) -> str:
    """Save the per-hash manifest (``manifest.<config_hash>.json``), return it.

    The caller is responsible for computing *config_hash* — save() no
    longer calls ``compute_config_hash()`` internally.  This removes the
    circular dependency between manifest content and config_hash.
    """
    prune_header_table(manifest)
    manifest["config_hash"] = config_hash
    manifest_json = json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False)
    write_text_atomic(_manifest_path(db_dir, config_hash), manifest_json)
    return config_hash
