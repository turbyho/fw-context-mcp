"""The cursors at the file level of one parse, read from libclang one time.

A translation unit has all declarations and macros of all its headers as
direct children of its root: thousands of cursors, of which the source file
and the headers that the unit owns have a few hundred.  Each pass over a
unit (the anonymous types, the symbols, the weak declarations, the macros,
the references, the slot facts, the text of the files) read that list from
libclang again, and tested the file of each cursor again.  Each cursor is an
object of the binding, thus these reads took about half of the time of a
unit (measured on four projects, 110 units).

``FileLevelCursors`` reads the list one time and keeps the cursors that do
not lie in a file of the skip set.  Each pass takes its cursors from it.  A
cursor of the binding keeps its location and its extent after the first
read, thus the later passes also read them from the object.

The order of the cursors is the order of libclang, thus each pass gives the
same rows in the same order as a walk from the root.
"""

from __future__ import annotations

import copy
from collections.abc import Generator
from functools import cache, cached_property
from pathlib import Path

from ..path_key import canonical_path
from ._libclang import cindex as cx
from .skipped_ranges import collect_skipped_lines


class FileLevelCursors:
    """The file-level cursors of *tu*, without the files of *skip_files*.

    ``all`` holds each cursor, also of a file that an earlier unit owns: a
    fact of the object file (``symbols._weak_usrs``) can come from there.
    ``own`` holds the cursors that the unit extracts.  A cursor with no file
    (a macro of the compiler) is in the two lists.

    *directory* is the working directory of the unit: ``resolve`` gives the
    canonical path of a file name of libclang, which can be relative to it.
    The names are cached for the life of the object, thus for one unit: the
    directory differs between units.

    *skip_files* holds canonical paths (``db._owners.skip_form``).  Only the
    file level is filtered here.  A file that is included in a body or in a
    namespace can be in the skip set too, thus a pass that goes below the
    file level must test the cursors there (``walk`` does).
    """

    def __init__(self, tu: cx.TranslationUnit, directory: Path, skip_files: frozenset[str] | None = None) -> None:
        self.tu = tu
        self.root: cx.Cursor = tu.cursor

        @cache
        def resolve(name: str) -> Path:
            return canonical_path(directory / name)

        self.resolve = resolve
        self.all: list[cx.Cursor] = list(self.root.get_children())
        self._leave_out(skip_files)

    def _leave_out(self, skip_files: frozenset[str] | None) -> None:
        self.skip_files = skip_files or None
        self.own: list[cx.Cursor] = (
            [cursor for cursor in self.all if not self.skips(cursor)] if self.skip_files else self.all
        )

    def without(self, skip_files: frozenset[str] | None) -> FileLevelCursors:
        """Return the cursors of the same parse with another skip set; the parse is not read again."""
        other = copy.copy(self)
        other._leave_out(skip_files)
        return other

    @cached_property
    def skipped_lines(self) -> dict[Path, set[int]]:
        """The lines that the preprocessor skipped, for each file of the parse (``skipped_ranges``)."""
        return collect_skipped_lines(self.tu)

    def skips(self, cursor: cx.Cursor) -> bool:
        """Tell if *cursor* lies in a file of the skip set."""
        if self.skip_files is None:
            return False
        file = cursor.location.file
        return file is not None and str(self.resolve(file.name)) in self.skip_files

    def walk(self) -> Generator[cx.Cursor, None, None]:
        """Give the root and each cursor below it, in pre-order.

        A cursor of a file in the skip set is left out with all that is
        below it, thus the caller does not need to test it again.

        A manual stack and not ``Cursor.walk_preorder``: that one cannot
        leave out a subtree.  It serves when there is no skip set.
        """
        yield self.root
        if self.skip_files is None:
            for cursor in self.own:
                yield from cursor.walk_preorder()
            return
        stack = self.own[::-1]
        while stack:
            cursor = stack.pop()
            if self.skips(cursor):
                continue
            yield cursor
            children = list(cursor.get_children())
            children.reverse()
            stack.extend(children)
