"""What one parse gives to the index, as plain data: the step between libclang and the database.

``prepare_unit`` parses a unit and computes each value that needs the live
parse: the extraction (``symbols.extract_all``), the body of each
definition, the hash and the filtered text of each file that the parse read.
``ops.store_symbols_for_unit`` takes the result and only writes rows.

WHY two steps: the first one is nearly all of the work of an index run, it
needs no database, and its result holds no object of libclang.  Thus it does
not hold the write lock, and it can run apart from the store.  The store
decides with the rows of the database which of the texts it writes.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..path_key import canonical_path, index_key
from ..utils import decode_source_lines, read_file_lines
from ._parsed_text import decode_lines, file_of_parse, parsed_bytes, parsed_hash, parsed_hashes
from .skipped_ranges import collect_skipped_lines

if TYPE_CHECKING:
    from ._file_level import FileLevelCursors
    from ._usr import TypeDecisions
    from .compile_commands import CompilationUnit
    from .symbols import ExtractionResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FileText:
    """The text of one file that a parse read, as the index can store it.

    *content* is the text with a blank line for each line that the unit does
    not compile, or None when it compiles no line of the file.  The source
    file of the unit always has a content: its row holds the view of its own
    unit, also when all lines are blank.

    *has_code* tells that the walk found a cursor or a token of the unit on
    a line of the file.  It is not the same as a content: a header that holds
    only comments has a content and no code.
    """

    path: Path
    source_hash: str
    content: str | None
    line_count: int
    has_code: bool


@dataclass
class UnitTexts:
    """The files that a parse read.

    *headers* are the records of the manifest, ``{path, hash, generated}``,
    one for each included file.  *header_files* gives the same files as
    ``(canonical path, hash)``.

    *files* holds the text of each file by its index key, in the order of the
    store.  A file of the skip set is not there: an earlier unit owns it.  An
    owner compiles a line of its file (``symbols.ExtractionResult``), thus
    the text of the owner is in the index.  Measured on five projects, 236
    units: no unit had to write the text of a file of its skip set.  When the
    store of the owner fails, its files have no text until the next run,
    which parses the owner again.
    """

    headers: list[dict] = field(default_factory=list)
    header_files: list[tuple[str, str]] = field(default_factory=list)
    files: dict[str, FileText] = field(default_factory=dict)


@dataclass
class PreparedUnit:
    """One parsed unit without any object of libclang.

    *result* is the extraction, with ``tu``, ``cursors`` and ``skipped`` set
    to None.  *bodies* holds one text for each symbol of it, empty for a
    declaration.  *file_hashes* maps the canonical path of each file of the
    parse to the hash of the text that the parse read.

    *source_is_skipped* tells that the source file itself is in the skip set:
    an earlier listing of the run claimed it.
    """

    result: ExtractionResult
    bodies: list[str]
    file_hashes: dict[Path, str]
    texts: UnitTexts
    source_is_skipped: bool = False


def prepare_unit(
    unit: CompilationUnit,
    project_root: Path,
    *,
    with_refs: bool,
    skip_files: Collection[str] | None,
    decisions: TypeDecisions | None,
    build_dir_patterns: list[str] | None,
    parsed: FileLevelCursors | None = None,
) -> PreparedUnit:
    """Parse *unit* and give all that the index stores of it.

    *skip_files* holds the canonical paths of the files that the listings
    before this one own.  *decisions* are the decisions of the build about
    the places of the types (``extract_all``).  *parsed* is the parse of the
    unit when the caller made it already (``symbols.parse_unit``).

    Raises what the parse raises: the caller decides if the unit is left out.
    """
    from .symbols import extract_all

    result = extract_all(
        unit, with_refs=with_refs, return_tu=True, skip_files=set(skip_files) if skip_files else None,
        decisions=decisions, parsed=parsed,
    )
    return prepare_result(unit, result, project_root, skip_files=skip_files, build_dir_patterns=build_dir_patterns)


def prepare_result(
    unit: CompilationUnit,
    result: ExtractionResult,
    project_root: Path,
    *,
    skip_files: Collection[str] | None = None,
    build_dir_patterns: list[str] | None = None,
) -> PreparedUnit:
    """Give the stored form of *result*, the extraction of *unit* with *skip_files*.

    A result without a parse (``return_tu=False``) has no text and no hash of
    a file, and its bodies come from the disk with each line.
    """
    source = unit.file.resolve()
    tu = result.tu
    skipped = result.skipped
    if skipped is None:
        skipped = collect_skipped_lines(tu) if tu is not None else {}
    return PreparedUnit(
        result=replace(result, tu=None, cursors=None, skipped=None),
        bodies=_bodies(result.symbols, tu, skipped),
        file_hashes=parsed_hashes(tu, source) if tu is not None else {},
        texts=_read_texts(
            tu, unit, project_root, skip_files=skip_files, build_dir_patterns=build_dir_patterns,
            skipped=skipped, cursors=result.cursors,
        ) if tu is not None else UnitTexts(),
        source_is_skipped=bool(skip_files) and str(source) in (skip_files or ()),
    )


def texts_of_unit(
    unit: CompilationUnit,
    project_root: Path,
    *,
    skip_files: Collection[str] | None,
    build_dir_patterns: list[str] | None,
    only: Collection[str] | None = None,
) -> UnitTexts | None:
    """Parse *unit* for the texts of its files alone, or give None when it cannot be parsed.

    *only* holds the index keys of the files whose text the caller needs,
    None for all.
    """
    from ._libclang import cindex as cx
    from .symbols import _get_index

    try:
        tu = _get_index().parse(
            str(unit.file), args=unit.clang_args, options=cx.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD,
        )
    except (RuntimeError, cx.TranslationUnitLoadError):
        log.debug("texts_of_unit: parse failed for %s", unit.file.name)
        return None
    return _read_texts(
        tu, unit, project_root, skip_files=skip_files, build_dir_patterns=build_dir_patterns,
        skipped=collect_skipped_lines(tu), cursors=None, only=only,
    )


def _bodies(symbols: list, tu: Any, skipped: dict[Path, set[int]]) -> list[str]:
    """Return the body of each of *symbols*, ``""`` for a declaration.

    The bodies power ``search_bodies`` (FTS5 over the text of each
    definition).  A declaration has no code, thus it gets no text.

    The lines are the text that the parse read, when the parse loaded the
    file: a body is cut by the extents of that parse, and a read of the disk
    after the parse cut the text of a file saved meanwhile.  A file that the
    parse did not load has no such text, and the disk is its only source.
    Each file is read one time: a header can hold hundreds of definitions.
    """
    lines_of: dict[str, tuple[list[str] | None, AbstractSet[int]]] = {}
    bodies: list[str] = []
    for symbol in symbols:
        # `end_line >= line` takes the one-line definition too, the inline
        # accessor of an embedded header (see _read_body).
        if not symbol.is_definition or symbol.end_line < symbol.line:
            bodies.append("")
            continue
        if symbol.file not in lines_of:
            # The skipped map is keyed by the canonical path (skipped_ranges).
            lines_of[symbol.file] = (
                _lines_of_file(symbol.file, tu), skipped.get(canonical_path(symbol.file), frozenset()),
            )
        lines, dead = lines_of[symbol.file]
        bodies.append("" if lines is None else _read_body(lines, symbol.line, symbol.end_line, dead))
    return bodies


def _lines_of_file(abs_path: str, tu: Any) -> list[str] | None:
    """Return the lines of *abs_path* as the parse of *tu* read them, else from the disk, or None.

    The decode is the one of the disk (``decode_source_lines``), thus an
    unchanged file gives the same lines from the two sources.
    """
    data = parsed_bytes(tu, file_of_parse(tu, abs_path)) if tu is not None else None
    return decode_source_lines(data) if data is not None else read_file_lines(abs_path)


def _read_body(
    lines: list[str], start_line: int, end_line: int, skipped: AbstractSet[int]
) -> str:
    """Extract symbol body from pre-read file lines using libclang extents.

    *start_line* and *end_line* are 1-based.
    Returns the joined body text or an empty string when the range is invalid.

    *skipped* holds the lines of *the file these lines come from* that the
    preprocessor did not take (see ``skipped_ranges.py``).  An extent is one
    continuous range of lines, thus a dead ``#ifdef`` block inside a body is
    inside the extent of that body.  Such a line becomes a bare newline: the
    body then holds only the code that compiles, and every line that stays
    keeps its number.

    The parameter has no default on purpose.  A body that reaches the index
    unfiltered shows dead code as live code, and an audit can then approve
    code that the compiler never sees.  A required parameter makes the type
    checker name each call site instead.

    ``start_line <= end_line`` reaches a body that begins and ends on ONE
    line.  An embedded header carries that shape by habit — ``bool ready()
    const { return r_; }`` — and the guard that asked for more than one line
    gave every such definition an empty body.  Measured on one index: 1102
    definitions, all of them one line long, none of them reachable through
    ``search_bodies``.  ``_postprocess.py`` already made the same repair for
    the call graph; this is the same off-by-one on the stored text.

    ``0 < start_line`` keeps a row with no extent out.  Python reads a
    negative index from the end of the list, thus line 0 used to give the
    text of the LAST line of the file.
    """
    if not (0 < start_line <= end_line <= len(lines)):
        return ""
    if not skipped:
        return "".join(lines[start_line - 1 : end_line])
    return "".join(
        "\n" if number in skipped else lines[number - 1]
        for number in range(start_line, end_line + 1)
    )


def _token_lines_of_file(tu: Any, handle: Any, size: int) -> set[int]:
    """Give every line that a token of the file of *handle* covers.

    *handle* is the libclang file of the parse, and *size* the length of the
    text that the parse read (``_parsed_text.parsed_bytes``).  The function
    took a path, looked the file up by it, and took the size from the disk:
    a file cut after the parse lost the tokens of its tail, and a header
    reached through a symlink and saved by a rename got no handle.

    The caller asks for one file at a time, and only for a file it is about
    to write.  A header that already holds text needs no answer here, thus
    a batch over every file of the TU would tokenize hundreds of files for
    an answer that nothing reads.

    WHY this function is necessary: ``tu.cursor.get_tokens()`` answers for
    the MAIN file only, and the caller kept one line for each token — the
    line the token starts on.  The two limits together erase text that the
    build compiles:

    * A block comment is ONE token whose extent spans its whole range.  The
      start-line rule stored the ``/*`` and dropped every line after it, the
      closing ``*/`` included.  A reader then saw a comment that no line
      closes, and read the live code below it as commented out.  The same
      shape holds for a string that a backslash continues, and for a raw
      string literal.
    * A header carries no token at all, thus every comment and every
      conditional directive was absent from it.  A vendor SDK keeps the
      description of each register and each bit in those comments.

    Tokenization is a raw lexer, thus it answers for a dead ``#if`` branch
    also.  The caller subtracts ``collect_skipped_lines`` from this answer,
    and that subtraction is what separates live text from dead text.  See
    ``skipped_ranges.py``.

    An empty file and a libclang that will not answer for a file give an
    empty set.  Such a file then keeps the lines that the AST walk found
    for it, which is what it had before this pass existed.
    """
    from clang import cindex as cx

    if not size:
        return set()

    rows: set[int] = set()
    try:
        # The token below carries the spelling that libclang uses, which is
        # the spelling of this handle and not always the string the caller
        # gave.  Comparing against the caller string would drop every token
        # of the file when the two differ.
        own_name = str(handle.name)
        extent = cx.SourceRange.from_locations(
            cx.SourceLocation.from_offset(tu, handle, 0),
            cx.SourceLocation.from_offset(tu, handle, size),
        )
        for token in tu.get_tokens(extent=extent):
            span = token.extent
            start = span.start
            if start.file is None or str(start.file.name) != own_name:
                # A token that a macro expansion moved to a different file.
                # Its lines belong to that file, not to this one.
                continue
            rows.update(range(start.line, span.end.line + 1))
    except (AttributeError, OSError, TypeError, ValueError):
        # A deliberate boundary, for the reason `skipped_ranges.py` gives:
        # an index run of a large project takes hours, thus a file that
        # libclang will not tokenize must cost the run only the comments of
        # that file, and not the run itself.
        log.debug("could not tokenize %s for the content fill", getattr(handle, "name", handle), exc_info=True)
        return set()
    return rows


def _read_texts(
    tu: Any,
    unit: CompilationUnit,
    project_root: Path,
    *,
    skip_files: Collection[str] | None,
    build_dir_patterns: list[str] | None,
    skipped: dict[Path, set[int]],
    cursors: FileLevelCursors | None,
    only: Collection[str] | None = None,
) -> UnitTexts:
    """Find the active lines of each file of *tu*, and give the ifdef-filtered text of each file.

    Collects the lines that hold text and subtracts the lines that the
    preprocessor skipped.  Three steps build the first set — the tokens of
    the TU, the extent of every cursor, and the tokens of each file
    (``_token_lines_of_file``) — and none of them can tell an inactive
    ``#if`` branch from live code.  ``collect_skipped_lines`` gives the
    record the preprocessor made of the branches it did not take, and that
    record (*skipped*) decides.  See ``skipped_ranges.py``.

    The third step is what keeps a comment and a preprocessor directive in
    the text.  The first two lose both: a token contributes only the line it
    starts on, thus a block comment lost its closing marker, and a header
    carries no token of its own at all.

    Inactive lines are replaced with ``\\n`` so line numbers stay
    consistent with the original source.  The text spans the whole file:
    the lines after the last active one are blank, and not absent, thus
    ``len(content.splitlines())`` is the length of the file.

    *cursors* are the file-level cursors of *tu*, without the files of
    *skip_files*: the extraction of the unit read them already.
    """
    from .manifest import _is_generated_header

    texts = UnitTexts()
    skip = skip_files or ()
    source = unit.file.resolve()
    # The libclang file of each file of the parse, keyed by its resolved
    # path.  The reads below take the text of the parse through it, and not
    # through a lookup by the resolved path: a lookup by a path that the
    # parse did not use found no file for a header reached through a
    # symlink and saved by a rename after the parse.  The main file comes
    # under the name that the parse got, which libclang knows.
    handles: dict[Path, Any] = {source: file_of_parse(tu, str(unit.file))}
    seen_headers: set[str] = set()
    for inc in tu.get_includes():
        abs_path = str(inc.include.name)
        if abs_path in seen_headers:
            continue
        seen_headers.add(abs_path)
        resolved = canonical_path(abs_path)
        handles.setdefault(resolved, inc.include)
        # No extension filter: anything reached by an #include belongs in the
        # manifest, or it can neither be kept nor invalidated.
        key = index_key(resolved, project_root)
        # The hash of the text that this parse read, not of the disk now: a
        # header saved after the parse gave the manifest the hash of the new
        # text beside the symbols of the old one.  See _parsed_text.py.
        source_hash = parsed_hash(tu, inc.include)
        texts.headers.append(
            {"path": key, "hash": source_hash, "generated": _is_generated_header(key, build_dir_patterns)}
        )
        texts.header_files.append((str(resolved), source_hash))

    # ── Active lines of the main source file, from its tokens ──
    active: dict[str, set[int]] = {}
    for token in tu.cursor.get_tokens():
        location = token.location
        if location.file is not None:
            active.setdefault(str(location.file.name), set()).add(location.line)

    # ── Active lines of all files, from one walk of the AST ──
    # The subtrees of already-processed headers are not in the walk — content
    # for those files was already stored during the first TU that included
    # them.  A walk of headers that extract_all skipped gave content rows with
    # no matching symbol rows (data inconsistency).
    if cursors is None:
        from ._file_level import FileLevelCursors

        cursors = FileLevelCursors(tu, unit.directory, frozenset(skip) or None)
    for cursor in cursors.walk():
        if cursor.location.file:
            extent = cursor.extent
            if extent.start.file and extent.end.file:
                active.setdefault(str(cursor.location.file.name), set()).update(
                    range(extent.start.line, extent.end.line + 1)
                )

    # ── The files whose text this parse can give ──
    # Two groups, and both are necessary.  The first is every file that
    # carries a cursor line, keyed on the RESOLVED path: `active` is keyed
    # by the spelling libclang used at that point, and one file has more
    # than one spelling inside one TU (see ops._normalize_file_path).  The
    # second is every file this parse read, because a header that holds only
    # comments carries no cursor.
    candidates: dict[Path, set[int]] = {}
    for spelling, rows in active.items():
        if rows:
            candidates.setdefault(canonical_path(spelling), set()).update(rows)
    for path in (str(source), *(header for header, _ in texts.header_files)):
        candidates.setdefault(Path(path), set())

    for resolved, cursor_lines in candidates.items():
        if str(resolved) in skip:
            continue
        key = index_key(resolved, project_root)
        if only is not None and key not in only:
            continue
        # The text that the parse read, and not the disk now: the lines are
        # lines of that text.  A file saved after the parse gave the row the
        # new text, filtered with the active lines of the old one.  A file of
        # a cursor that no include names is looked up by its path.
        handle = handles.get(resolved) or file_of_parse(tu, str(resolved))
        data = parsed_bytes(tu, handle)
        if data is None:
            continue
        # Drop the lines of every inactive #if branch after the merge.
        # `skipped` is keyed by the resolved path, which is the key of this
        # loop, thus the two sides meet.  This subtraction is what keeps the
        # comments of a dead branch out of the stored text.
        active_lines = (cursor_lines | _token_lines_of_file(tu, handle, len(data))) - skipped.get(
            resolved, frozenset()
        )
        lines = decode_lines(data)
        # Replace inactive lines with \n to keep the line numbers.
        #
        # The range covers the whole file, and not only the lines up to the
        # last active one.  A range that stopped at max(active_lines) cut
        # the tail off: measured on a 115-line header, `read_file` stored
        # 113 lines and then reported 113 as the length of the file.  The
        # same column backs `search_content`, so a pattern in the tail was
        # also unreachable.
        content = "".join(
            line if number in active_lines else "\n" for number, line in enumerate(lines, 1)
        ) if active_lines or resolved == source else None
        texts.files[key] = FileText(
            path=resolved, source_hash=hashlib.sha256(data).hexdigest(), content=content, line_count=len(lines),
            # Not from the token lines of the file: they answer for a comment
            # and a directive also, and a header that an edit reduced to
            # comments holds no code.
            has_code=bool(cursor_lines),
        )
    return texts
