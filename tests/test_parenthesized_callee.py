"""A call of a function by its name in parentheses is a direct call.

`(putc)(c)` and `(std::min)(a, b)` keep a macro of that name out, and a
macro writes `(fn)(args)`.  libclang gives no ``referenced`` for such a
call, thus the index held the name as an address that the code takes: the
call was missing, and the function was "possibly dead".
"""

from __future__ import annotations

from pathlib import Path

import pytest

import fw_context_mcp  # noqa: F401  (the pysqlite3 redirect, before sqlite3)
from tests._toml import toml_string
from tests._toolchains import Toolchain, write_compile_commands, write_sources

pytestmark = pytest.mark.libclang

_C = """\
typedef int (*cb_t)(int);
static int plain(int x) { return x; }
static int paren(int x) { return x; }
static int star(int x) { return x; }
static int addr(int x) { return x; }
static int by_macro(int x) { return x; }
static int nested(int x) { return x; }
static int left(int x) { return x; }
static int right(int x) { return x; }
static int passed(int x) { return x; }
static int take(cb_t cb) { return cb(1); }
static cb_t pointer;
#define CALL(fn, ...) (fn)(__VA_ARGS__)
int use(int i) {
    int sum = plain(1) + (paren)(2) + (*star)(3) + (&addr)(4) + CALL(by_macro, 5);
    sum += plain((nested)(6));
    sum += (i ? left : right)(7);
    sum += (take)(passed);
    return sum + (pointer)(8);
}
"""

_CPP = """\
namespace ns { template <class T> T low(T a, T b) { return a < b ? a : b; } }
int over(int x) { return x; }
int over(char x) { return x; }
template <class T> T twice(T x) { return (ns::low)(x, x); }
struct S { static int make(int x) { return x; } int run(int x) { return (S::make)(x); } };
int use(S &s) { return (over)(1) + twice(2) + s.run(3); }
"""


def _refs(tmp_path: Path, toolchain: Toolchain, name: str, source: str) -> tuple[set[tuple], set[str]]:
    """Index *source*: the references (caller, target, kind) and the names that find_dead_code gives."""
    import sqlite3  # after fw_context_mcp (module level): the pysqlite3 redirect

    from fw_context_mcp.indexer.runner import run

    root = tmp_path / "proj"
    (root / ".fw-context").mkdir(parents=True)
    (root / ".fw-context" / "config.toml").write_text(
        f'[project]\nid = "proj-paren"\n\n[build]\n\n[index]\ndb_dir = {toml_string(tmp_path)}\n', encoding="utf-8",
    )
    write_sources(root, {name: source})
    std = "-std=c++17" if name.endswith(".cpp") else "-std=gnu11"
    write_compile_commands(root / "compile_commands.json", [{
        "directory": str(root), "file": name, "arguments": toolchain.arguments(name, std, output=name + ".o"),
    }])
    db_path = tmp_path / "proj-paren" / "index.db"
    db_path.parent.mkdir(parents=True)
    run(
        compile_commands=root / "compile_commands.json", db_path=db_path, project_root=root,
        project_id="proj-paren", project_name="proj-paren", index_refs=True, index_embeddings=False,
        analyze_symbols=False, record_git=False,
    )
    conn = sqlite3.connect(db_path)
    try:
        refs = {tuple(row) for row in conn.execute(
            "SELECT c.name, t.name, r.ref_kind FROM refs r"
            " JOIN symbols t ON t.config_hash = r.config_hash AND t.usr = r.to_usr"
            " LEFT JOIN symbols c ON c.config_hash = r.config_hash AND c.usr = r.from_usr"
        )}
        called = {row[1] for row in refs if row[2] == "call"}
        taken = {row[1] for row in refs if row[2] == "indirect"}
    finally:
        conn.close()
    return refs, taken - called


def test_a_name_in_parentheses_is_a_call_and_no_address(tmp_path, toolchain):
    refs, only_taken = _refs(tmp_path, toolchain, "paren.c", _C)
    for function in ("plain", "paren", "star", "addr", "by_macro", "nested", "take"):
        assert ("use", function, "call") in refs, (function, refs)
        assert ("use", function, "indirect") not in refs, (function, refs)
    # The callee chooses a function at run time: the code takes the two addresses.
    assert {("use", "left", "indirect"), ("use", "right", "indirect")} <= refs
    # The argument of such a call is an address, and the parameter calls it.
    assert ("use", "passed", "indirect") in refs
    assert only_taken <= {"left", "right"}, only_taken


def test_a_qualified_name_in_parentheses_is_a_call(tmp_path, toolchain):
    """An overload, a static method and a function template, in written code and in an instance."""
    refs, only_taken = _refs(tmp_path, toolchain, "paren.cpp", _CPP)
    assert {("use", "over", "call"), ("run", "make", "call"), ("twice", "low", "call")} <= refs, refs
    assert not only_taken, only_taken


_SELF = """\
typedef void (*job_t)(void *);
static void again(void *p) { (void) p; }
static void paren(void *p) { (void) p; }
static void wrapped(void *p) { (void) p; }
static void *box(job_t job) { return (void *) job; }
static void only_called(void *p) { (void) p; }
void use(void) {
    again((void *) again);
    (paren)((void *) paren);
    wrapped(box(wrapped));
    only_called(0);
}
"""


def test_a_function_that_a_call_gives_to_itself_is_an_address_too(tmp_path, toolchain):
    """`post(post)`: the callee is a call, and the argument of the same name takes the address."""
    refs, _only_taken = _refs(tmp_path, toolchain, "self.c", _SELF)
    for function in ("again", "paren", "wrapped"):
        assert {("use", function, "call"), ("use", function, "indirect")} <= refs, (function, refs)
    assert ("use", "only_called", "indirect") not in refs
    assert ("use", "box", "indirect") not in refs


_TYPE = """\
typedef int (*cb_t)(int);
static int in_type(int x) { return x; }
static int stored(int x) { return x; }
#define HOOK(fn, value) static __typeof__(fn) *hook_##fn = value
HOOK(in_type, stored);
static __typeof__(&in_type) plain = stored;
int use(void) { return hook_in_type(1) + plain(2); }
"""


def test_a_function_in_the_type_of_a_variable_is_no_address(tmp_path, toolchain):
    """`__typeof__(f) *hook = g`: the code takes the address of `g` only."""
    refs, _only_taken = _refs(tmp_path, toolchain, "type.c", _TYPE)
    assert {target for _caller, target, kind in refs if kind == "indirect"} == {"stored"}, refs
    called = {target for caller, target, kind in refs if caller == "use" and kind == "call"}
    assert called & {"in_type", "stored"} == {"stored"}, refs
