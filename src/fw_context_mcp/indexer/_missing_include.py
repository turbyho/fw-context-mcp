"""The headers that a parse did not find, and the check that one is there now.

A parse that does not find a header has a fatal error, and the unit misses
the symbols of that header.  The header list of the unit cannot name it, thus
no hash changed when the header came back (an SDK on a disk that was offline,
a header that the build makes), and the index kept the result of the short
parse until the source of the unit changed.

clang reports only the first missing header, and it reads the directives
after it.  Thus the records come from the include directives and not from the
diagnostics: a directive without a file is a header that is not there.

The record of a missing header has these keys:

* ``name``: the name as the directive gives it, with its macros expanded.
* ``from``: the directory of the file that holds the directive.
* ``seen``: the files with that name that a parse did not take, although they
  were there before it started.  They are no answer.

``seen`` is empty in the usual case.  WHY it is there: the search of
this module does not know the rule of each directive, for example that
``#include_next`` passes the directories up to its own.  It also looks in the
directory of the file for ``<name>``: one path too many costs one parse at
most, and a path too few hides a header.  Without the
list such a file made the unit stale in every run, and each parse gave the
same result.
"""

from __future__ import annotations

import ctypes
import logging
import os
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from ._libclang import cindex as cx

log = logging.getLogger(__name__)

#: The options that name one directory of the header search, joined
#: (``-Idir``) or with the value in the next argument (``-I dir``).  An
#: option comes before each option that is the start of it.
_DIRECTORY_OPTIONS = (
    "-I", "-iquote", "-isystem-after", "-isystem", "-idirafter", "-cxx-isystem", "-stdlib++-isystem",
    "-internal-isystem", "-internal-externc-isystem", "--include-directory-after", "--include-directory",
)
#: The options whose value comes after the text of the last ``-iprefix``.
_PREFIXED_OPTIONS = (
    "-iwithprefixbefore", "-iwithprefix", "--include-with-prefix-before", "--include-with-prefix-after",
    "--include-with-prefix",
)
_PREFIX_OPTIONS = ("-iprefix", "--include-prefix")
#: The options that name a sysroot, joined with ``=`` or not, or in the next argument.
_SYSROOT_OPTIONS = ("--sysroot", "-isysroot")
_OPTIONS = (_DIRECTORY_OPTIONS, _PREFIXED_OPTIONS, _PREFIX_OPTIONS, _SYSROOT_OPTIONS)
#: The directories below a sysroot that clang searches without an option.
_SYSROOT_DIRECTORIES = ("usr/include", "usr/local/include", "include")

MissingInclude = TypedDict("MissingInclude", {"name": str, "from": str, "seen": list[str]})


def _plain_arguments(arguments: Iterable[str]) -> Iterator[str]:
    """Give *arguments* without the wrappers ``-Xclang``, ``-Xpreprocessor`` and ``-Wp,``."""
    for argument in arguments:
        if argument.startswith("-Wp,"):
            yield from argument.split(",")[1:]
        elif argument not in ("-Xclang", "-Xpreprocessor"):
            yield argument


def search_directories(arguments: Sequence[str]) -> list[str]:
    """Return each directory that *arguments* add to the header search, one time.

    The arguments of a GCC build name each directory: the parse gets
    ``-nostdinc`` and the directories that the driver gave
    (``_driver_query.libclang_args``).  A build for the host also searches
    directories that clang knows by itself.  Of these, the usual ones below
    the sysroot (or below ``/``) are here.  The framework directories of
    macOS (``-F``) are not: a framework header has an other path rule.
    """
    directories: dict[str, None] = {}
    sysroots = ["/"]
    prefix = ""
    waiting: tuple[str, ...] = ()
    for argument in _plain_arguments(arguments):
        options, value = waiting, argument
        waiting = ()
        if not options:
            for known in _OPTIONS:
                option = next((o for o in known if argument.startswith(o)), None)
                if option is not None:
                    options, value = known, argument[len(option):].removeprefix("=")
                    break
        if options and not value:
            waiting = options
        elif options is _DIRECTORY_OPTIONS:
            directories.setdefault(value)
        elif options is _PREFIXED_OPTIONS:
            directories.setdefault(prefix + value)
        elif options is _PREFIX_OPTIONS:
            prefix = value
        elif options is _SYSROOT_OPTIONS:
            sysroots.append(value)
    if "-nostdinc" not in arguments:
        for root in sysroots:
            for name in _SYSROOT_DIRECTORIES:
                directories.setdefault(os.path.join(root, name))
    return list(directories)


def headers_in(directories: Iterable[str], name: str) -> list[str]:
    """Return the path of the header *name* in each of *directories* that holds it.

    A file without the permission to read does not count: clang cannot open
    it.  ``os.path.join`` gives *name* itself when it is absolute.
    """
    paths = (os.path.join(directory, name) for directory in directories)
    return [path for path in paths if os.path.isfile(path) and os.access(path, os.R_OK)]


@cache
def _included_file() -> Any:
    """Bind ``clang_getIncludedFile`` a second time, with a plain pointer as its result.

    WHY: ``Cursor.get_included_file()`` of the bindings asserts that there
    is a file.  An assertion is no answer to build on: ``python -O`` removes
    it.  The index of the library gives a function object of its own, thus
    the one of the bindings stays as it is.
    """
    from ._libclang import cindex as cx

    function = cx.conf.lib["clang_getIncludedFile"]
    function.argtypes = [cx.Cursor]
    function.restype = ctypes.c_void_p
    return function


def _directives_without_file(tu: cx.TranslationUnit, cwd: Path) -> dict[tuple[str, str], None]:
    """Return ``(name, directory of the file)`` of each include directive that found no file, in order.

    A directive with a name or a path that is not UTF-8 is left out, with a
    warning: the manifest is a UTF-8 text and cannot hold it.  WHY no error:
    an error here lost the whole unit.
    """
    from ._libclang import cindex as cx

    missing: dict[tuple[str, str], None] = {}
    for cursor in tu.cursor.get_children():
        if cursor.kind != cx.CursorKind.INCLUSION_DIRECTIVE:
            continue
        if _included_file()(cursor):
            continue
        try:
            file = cursor.location.file
            # No file: the directive of `-include`.  validate_include_files
            # stops the run before the parse when that header is missing.
            if file is not None:
                missing.setdefault((cursor.spelling, str((cwd / file.name).parent)))
        except UnicodeDecodeError as error:
            log.warning("%s: a missing header has a name that is not UTF-8 (%s); its return does not show",
                        cwd, error)
    return missing


def find_missing_includes(
    tu: cx.TranslationUnit, arguments: Sequence[str], cwd: Path, parse_again: Callable[[], cx.TranslationUnit],
) -> list[MissingInclude]:
    """Return the record of each header that the parse of *tu* did not find.

    A file with the name of a missing header can be in the search now.
    Either the parse passed it, or the build made it after clang looked: a
    build can run at the same time.  *parse_again* tells the two apart: the
    file was there before that parse started.  When the second parse passes
    it too, it goes into ``seen``.  When not, the record leaves it out, and
    the next run finds the header and parses the unit.  The second parse
    runs only when there is such a file, which is seldom.
    """
    missing = _directives_without_file(tu, cwd)
    if not missing:
        return []
    directories = search_directories(arguments)
    there = {
        (name, directory): sorted(set(headers_in([directory, *directories], name)))
        for name, directory in missing
    }
    if any(there.values()):
        still_missing = _directives_without_file(parse_again(), cwd)
        there = {key: paths if key in still_missing else [] for key, paths in there.items()}
    return [
        {"name": name, "from": directory, "seen": there[name, directory]}
        for name, directory in missing
    ]


def is_there_now(missing: MissingInclude, in_search: Iterable[str]) -> bool:
    """Say if a file with the name of the missing header is there now, and no parse passed it.

    *in_search* holds the files with that name in the search directories of
    the unit (:func:`headers_in`).  The caller gives them, because the units
    of a build ask for the same names in the same directories.
    """
    return any(
        path not in missing["seen"]
        for path in (*headers_in([missing["from"]], missing["name"]), *in_search)
    )
