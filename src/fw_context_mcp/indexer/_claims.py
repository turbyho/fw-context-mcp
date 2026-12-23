"""Which files one parse reads and which it claims, before the extraction of the unit.

The extraction of a unit needs the files that the units before it own (the
skip set), and it says only at its end which files the unit claims
(``ExtractionResult.newly_seen_files``).  Units that are prepared at the same
time need the answer earlier: ``read_unit`` gives it from the parse alone.

The answer is a prediction.  It covers the file level, the namespaces, the
linkage specifications (``extern "C" { #include "x.h" }``), and each
declaration with an include directive inside it (a generated list in the
braces of an ``enum``).  The run compares the prediction with the extraction,
and prepares a unit again when the skip set was wrong
(``_unit_workers.UnitWorkers.take``): a wrong prediction costs time, and never
changes a row.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from ..path_key import canonical_path
from ._file_level import FileLevelCursors
from ._libclang import cindex as cx

_SCOPES = frozenset({cx.CursorKind.NAMESPACE, cx.CursorKind.LINKAGE_SPEC, cx.CursorKind.UNEXPOSED_DECL})


@dataclass(frozen=True)
class UnitReads:
    """The files of one parse, as canonical paths.

    *reads* holds each file that the parse read.  *claims* holds pairs
    ``(outer, files)``: the unit has a cursor on a compiled line of each of
    *files*, below scopes that lie in the files *outer*.  The walk of the
    extraction leaves out a scope of a file in the skip set with all that is
    in it, thus the unit claims *files* only when no file of *outer* is
    skipped.  *outer* is empty for the file level.
    """

    reads: frozenset[str]
    claims: tuple[tuple[tuple[str, ...], frozenset[str]], ...]

    def claimed_with(self, skip_files: Collection[str]) -> set[str]:
        """Return the files that the unit claims when the units before it own *skip_files*."""
        return {
            path
            for outer, files in self.claims if not any(path in skip_files for path in outer)
            for path in files if path not in skip_files
        }


def read_unit(cursors: FileLevelCursors, source: Path) -> UnitReads:
    """Return the files that the parse of *cursors* reads and claims; *source* is its source file."""
    paths: dict[str, str] = {}

    def path_of(cursor: cx.Cursor) -> str | None:
        file = cursor.location.file
        if file is None:
            return None
        name = file.name
        if name not in paths:
            paths[name] = str(cursors.resolve(name))
        return paths[name]

    claims: dict[tuple[str, ...], set[str]] = {(): set()}
    # As in the symbol walk of ``symbols._extract_all``: the name of a macro
    # counts only on a line that the preprocessor did not skip.
    macro_lines: dict[str, set[int]] = {}
    levels: list[tuple[tuple[str, ...], list[cx.Cursor]]] = []
    work: list[tuple[tuple[str, ...], list[cx.Cursor]]] = [((), cursors.all)]
    while work:
        outer, level = work.pop()
        levels.append((outer, level))
        for cursor in level:
            path = path_of(cursor)
            if path is None:
                continue
            if cursor.kind == cx.CursorKind.MACRO_INSTANTIATION:
                macro_lines.setdefault(path, set()).add(cursor.location.line)
                continue
            claims.setdefault(outer, set()).add(path)
            if cursor.kind in _SCOPES:
                inner = outer if path in outer else (*outer, path)
                work.append((inner, list(cursor.get_children())))
    top = claims.pop(())
    top.update(
        path for path, lines in macro_lines.items()
        if path not in top and not lines <= cursors.skipped_lines.get(Path(path), set())
    )
    reads: set[str] = set()
    found = top.union(*claims.values())
    inside: dict[str, set[int]] = {}  # {file: the lines of its directives that include a file with no claim}
    for include in cursors.tu.get_includes():
        path = str(canonical_path(str(include.include.name)))
        reads.add(path)
        place = include.location
        # A header of the command line (`-include`) has no directive in a file.
        if path not in found and place.file is not None:
            inside.setdefault(str(cursors.resolve(place.file.name)), set()).add(place.line)
    if inside:
        for outer, level in levels:
            for cursor in level:
                lines = inside.get(path_of(cursor) or "")
                if lines and cursor.kind not in _SCOPES and _spans_one_of(cursor, lines):
                    _add_claims_below(cursor, outer, path_of, claims)
    nested = [(outer, frozenset(files - top)) for outer, files in claims.items()]
    return UnitReads(
        reads=frozenset(reads | set(paths.values()) | {str(source)}),
        claims=(((), frozenset(top)), *((outer, files) for outer, files in nested if files)),
    )


def _spans_one_of(cursor: cx.Cursor, lines: set[int]) -> bool:
    """Tell if *cursor* starts before one of *lines* of its file and ends after it."""
    extent = cursor.extent
    return any(extent.start.line < line < extent.end.line for line in lines)


def _add_claims_below(
    declaration: cx.Cursor, outer: tuple[str, ...],
    path_of: Callable[[cx.Cursor], str | None], claims: dict[tuple[str, ...], set[str]],
) -> None:
    """Add to *claims* each file with a cursor below *declaration*, which lies in the scopes *outer*."""
    work = [(outer, declaration)]
    while work:
        above, cursor = work.pop()
        path = path_of(cursor)
        chain = above
        if path is not None and path not in above:
            claims.setdefault(above, set()).add(path)
            chain = (*above, path)
        work.extend((chain, child) for child in cursor.get_children())
