"""A large list that a macro writes must not cost the square of its size."""
from __future__ import annotations

from pathlib import Path

import pytest

from tests._toolchains import Toolchain, parse_unit, write_sources

COUNT = 400


@pytest.mark.parametrize(("element", "positional"), [("{number}", True), ("[{number}] = 1", False)])
def test_a_list_reads_one_token_of_each_element(
    tmp_path: Path, toolchain: Toolchain, monkeypatch: pytest.MonkeyPatch, element: str, positional: bool,
):
    """Each element of the macro has the extent of the macro, thus of all elements."""
    from clang import cindex as cx

    from fw_context_mcp.indexer.symbols import _init_list_is_positional

    values = ", ".join(element.format(number=number) for number in range(COUNT))
    write_sources(tmp_path, {"list.c": f"#define VALUES {{ {values} }}\nconst int list[] = VALUES;\n"})
    unit = parse_unit(tmp_path / "list.c", toolchain, ["-std=c11"])
    found = next(c for c in unit.cursor.walk_preorder() if c.kind == cx.CursorKind.INIT_LIST_EXPR)
    assert len(list(found.get_children())) == COUNT

    read = 0
    get_tokens = cx.Cursor.get_tokens

    def counted(self):
        nonlocal read
        for token in get_tokens(self):
            read += 1
            yield token

    monkeypatch.setattr(cx.Cursor, "get_tokens", counted)
    assert _init_list_is_positional(found) is positional
    assert 0 < read <= COUNT
