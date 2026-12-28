"""The slot facts of a declaration that takes its initializer from a macro argument.

libclang gives each node of a macro argument an empty extent at the place
of the expansion, which is also the place of the name of the declaration.
The walk took such an initializer for the type part of the declaration and
left it out, with each call and each lambda in it (GitHub issue #13): a
callback that a plug-in registers was "possibly dead".
"""

from __future__ import annotations

from pathlib import Path

import pytest

import fw_context_mcp  # noqa: F401  (the pysqlite3 redirect, before sqlite3)
from tests._toolchains import parse_unit
from tests._usr_keys import base_names

pytestmark = pytest.mark.libclang

_C = """\
typedef int (*cb_t)(int);
typedef struct { int id; cb_t run; } mod_t;
int f1(int); int f2(int); int f3(int); int f4(int); int f5(int); int f6(int); int f7(int);
#define VA(name, ...) static const mod_t name = __VA_ARGS__
#define NAMED(name, ident, fn) static const mod_t name = { ident, fn }
#define FN(name, fn) static cb_t name = fn
#define NESTED(name, fn) FN(name, fn)
#define WHOLE(...) __VA_ARGS__
#define TRY(var, expr) int var = expr
#define BUFFER(name, size) char name[size]
VA(m_va, { 2, f1 });
NAMED(m_named, 3, f2);
FN(v_name, f3);
FN(v_address, &f4);
FN(v_cast, (cb_t) f5);
NESTED(v_nested, f6);
WHOLE(static const mod_t m_whole = { 2, f7 };)
int call(const mod_t *m) { TRY(ret, m->run(1)); return ret; }
int bound(const mod_t *m) { BUFFER(buf, m->run(2)); return sizeof buf; }
static cb_t other;
static __typeof__(other) v_typeof = f1;
int real(int); int stub(int);
#define DECLARE(type, name) static type name
#define DECLARE_INIT(type, name, init) static type name = init
#define HOOK(fn) static __typeof__(fn) *hook_##fn
DECLARE(__typeof__(&real), t_argument);
DECLARE_INIT(__typeof__(other), t_init, stub);
HOOK(real);
DECLARE(__typeof__(m_va.run(3)), t_call);
"""

_CPP = """\
typedef int (*cb_t)(int);
int f1(int); int f2(int); int f3(int);
static cb_t g_cb;
#define FIELD(name, init) cb_t name = init
#define LOCAL(name, ...) auto name = __VA_ARGS__
struct S { FIELD(on_field, f1); cb_t plain = f3; };
void param(FIELD(cb, f2)) { cb(1); }
void lambda() { LOCAL(lam, [](int i) { return g_cb(i); }); lam(1); }
decltype(g_cb) v_decltype = f3;
#define MEMBER(type, name) type name
#define MEMBER_INIT(type, name, init) type name = init
struct M { MEMBER(decltype(&f1), m_none); MEMBER(decltype(&f1), m_null) = nullptr; MEMBER_INIT(decltype(g_cb), m_init, f2); };
void typed(MEMBER_INIT(decltype(g_cb), p_init, f3)) { p_init(1); }
"""


def _facts(tmp_path: Path, name: str, code: str, toolchain):
    from fw_context_mcp.indexer._file_level import FileLevelCursors
    from fw_context_mcp.indexer._slots import collect_slot_facts

    src = tmp_path / name
    # newline="\n": the USR of a local variable holds its byte offset.
    src.write_text(code, encoding="utf-8", newline="\n")
    unit = parse_unit(src, toolchain, ["-std=c++17"] if name.endswith(".cpp") else ["-std=gnu11"])
    assert not list(unit.diagnostics)
    return base_names(collect_slot_facts(FileLevelCursors(unit, Path.cwd())), src)


@pytest.fixture(scope="module")
def c_facts(tmp_path_factory, toolchain):
    return _facts(tmp_path_factory.mktemp("c"), "macro.c", _C, toolchain)


@pytest.fixture(scope="module")
def cpp_facts(tmp_path_factory, toolchain):
    return _facts(tmp_path_factory.mktemp("cpp"), "macro.cpp", _CPP, toolchain)


@pytest.mark.parametrize(("function", "line", "slot"), [
    ("f1", 11, "run"), ("f2", 12, "run"), ("f3", 13, "v_name"), ("f4", 14, "v_address"),
    ("f5", 15, "v_cast"), ("f6", 16, "v_nested"), ("f7", 17, "run"),
])
def test_an_initializer_from_a_macro_argument_fills_its_slot(c_facts, function, line, slot):
    rows = {(s.function, s.line, s.slot.rsplit("@", 1)[-1]) for s in c_facts.sources}
    assert (f"c:@F@{function}", line, slot) in rows, rows


def test_a_call_in_a_macro_argument_is_a_site(c_facts):
    """`TRY(ret, m->run(1))`: the initializer is the call.  `BUFFER`: the size of the array is evaluated."""
    assert {(site.caller, site.line) for site in c_facts.sites} == {("c:@F@call", 18), ("c:@F@bound", 19)}


def test_a_default_of_a_field_and_of_a_parameter_fills_its_slot(cpp_facts):
    stored = {(s.function.split("#")[0], s.line, s.slot[0]) for s in cpp_facts.sources}
    assert {("c:@F@f1", 6, "F"), ("c:@F@f3", 6, "F"), ("c:@F@f2", 7, "P")} <= stored, stored


def test_the_body_of_a_lambda_in_a_macro_argument_is_walked(cpp_facts):
    assert ("V|c:macro.cpp@g_cb", 8) in {(site.slot, site.line) for site in cpp_facts.sites}


def test_the_type_part_of_a_declaration_gives_no_flow(c_facts, cpp_facts):
    """`__typeof__(other) v = f1`, `decltype(g_cb) v = f3`: the expression in the type is not evaluated."""
    assert not [flow for flow in c_facts.flows if flow.source.endswith("@other")]
    assert not [flow for flow in cpp_facts.flows if flow.source.endswith("@g_cb") and flow.line == 9]


def test_the_type_that_a_macro_writes_gives_no_fact(c_facts, cpp_facts):
    """In a macro the type, the name and the initializer have one place: the compiler tells the initializer."""
    assert {(s.function, s.line) for s in c_facts.sources if s.line > 21} == {("c:@F@stub", 27)}
    assert not [flow for flow in c_facts.flows if flow.line > 21]
    assert not [site for site in c_facts.sites if site.line > 21]
    stored = {(s.function.split("#")[0], s.line) for s in cpp_facts.sources if s.line > 9}
    assert stored == {("c:@F@f2", 12), ("c:@F@f3", 13)}
    assert not [flow for flow in cpp_facts.flows if flow.source.endswith("@g_cb") and flow.line > 9]
