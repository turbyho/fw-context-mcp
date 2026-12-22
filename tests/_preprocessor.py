"""One unit through the preprocessor of the macros step, for a test."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from fw_context_mcp.indexer.macros import UnitMacros, _UnitPreprocessor


def macros_of_unit(
    flags: Sequence[str], source: Path, *, clang_binary: str | None = None, cwd: Path | None = None,
) -> UnitMacros:
    """Return the answer of clang for *source* with *flags*; raise ``NoMacroAnswer`` as the step sees it."""
    with closing(_UnitPreprocessor(flags, source, clang_binary=clang_binary, cwd=cwd)) as unit:
        unit.start()
        return unit.answer()
