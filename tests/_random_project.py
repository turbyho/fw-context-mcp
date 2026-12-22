"""A small C and C++ project that changes at random, one valid state after the other.

The state is a model (which function is in which file, which unit includes
which header), and the source files come from the model.  Thus each state
compiles, and a change keeps the project consistent: a function that moves
takes its body along, and a function that goes loses its calls.
"""
from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tests._toolchains import Toolchain, write_compile_commands

_HEADERS = ("h0", "h1", "h2", "h3")


@dataclass
class _Function:
    """One function: *place* is a unit, or a header that holds it as ``static inline``."""

    place: str
    value: int = 0
    calls: list[str] = field(default_factory=list)
    #: A part of the body depends on the flags of the unit.
    gated: bool = False
    documented: bool = False
    weak: bool = False
    #: The unit of a strong definition next to the weak one, as an
    #: application gives its own handler in place of the one of a library.
    strong_place: str | None = None


@dataclass
class _Header:
    value: int
    includes: list[str] = field(default_factory=list)
    blank_lines: int = 0
    gated: bool = False


@dataclass
class _Unit:
    includes: set[str]
    flags: list[str] = field(default_factory=list)
    blank_lines: int = 0
    #: The function in a table of function pointers of the unit.
    in_table: str | None = None
    has_class: bool = False


class RandomProject:
    """The model of the project; :meth:`change` changes it, and :meth:`write` writes its files."""

    def __init__(self, seed: int) -> None:
        self._random = random.Random(seed)
        self._count = 0
        self._headers = {name: _Header(value=number) for number, name in enumerate(_HEADERS)}
        self._units = {name: self._new_unit() for name in ("a.c", "b.c", "m.cpp", "n.cpp")}
        self._functions: dict[str, _Function] = {}
        #: Further listings of a unit in compile_commands.json: its name and the flags.
        self._listings: list[tuple[str, list[str]]] = []
        for _ in range(8):
            self._add_function()

    # ── The changes ──

    def change(self) -> str:
        """Make one change, and return its name for the message of a failed test."""
        operation = self._random.choice(self._OPERATIONS)
        return f"{operation.__name__.strip('_')}({operation(self) or ''})"

    def _new_unit(self) -> _Unit:
        return _Unit(includes=set(self._random.sample(_HEADERS, 2)))

    def _a_unit(self) -> str:
        return self._random.choice(sorted(self._units))

    def _a_header(self) -> str:
        return self._random.choice(_HEADERS)

    def _a_function(self) -> str:
        return self._random.choice(sorted(self._functions))

    def _callable(self) -> list[str]:
        """The functions with external linkage: each unit can call them."""
        return sorted(name for name, function in self._functions.items() if function.place in self._units)

    def _new_calls(self) -> list[str]:
        names = self._callable()
        return self._random.sample(names, min(len(names), self._random.randint(0, 3)))

    def _add_function(self) -> str:
        name = f"f{self._count}"
        self._count += 1
        self._functions[name] = _Function(
            place=self._random.choice([*sorted(self._units), *_HEADERS]), calls=self._new_calls(),
            gated=self._random.random() < 0.3, documented=self._random.random() < 0.3,
        )
        return name

    def _remove_function(self) -> str:
        name = self._a_function()
        if len(self._functions) > 3:
            del self._functions[name]
        return name

    def _change_body(self) -> str:
        name = self._a_function()
        self._functions[name].value += 1
        self._functions[name].calls = self._new_calls()
        return name

    def _move_function(self) -> str:
        name, place = self._a_function(), self._a_unit()
        self._functions[name].place = place
        return f"{name} to {place}"

    def _move_into_header(self) -> str:
        name, place = self._a_function(), self._a_header()
        self._functions[name].place = place
        return f"{name} to {place}"

    def _change_weak(self) -> str:
        name = self._a_function()
        self._functions[name].weak ^= True
        return name

    def _change_strong_definition(self) -> str:
        name = self._a_function()
        function = self._functions[name]
        function.weak = True
        function.strong_place = None if function.strong_place else self._a_unit()
        return f"{name} in {function.strong_place}"

    def _change_include(self) -> str:
        unit, header = self._a_unit(), self._a_header()
        self._units[unit].includes ^= {header}
        return f"{header} in {unit}"

    def _change_include_of_header(self) -> str:
        number = self._random.randint(1, len(_HEADERS) - 1)
        # Only a header before it: two headers never include each other.
        other = self._random.choice(_HEADERS[:number])
        includes = self._headers[_HEADERS[number]].includes
        includes[:] = [] if other in includes else [other]
        return f"{other} in {_HEADERS[number]}"

    def _change_macro(self) -> str:
        name = self._a_header()
        self._headers[name].value += 10
        return name

    def _change_gate_of_header(self) -> str:
        name = self._a_header()
        self._headers[name].gated ^= True
        return name

    def _move_lines_of_header(self) -> str:
        name = self._a_header()
        self._headers[name].blank_lines = self._random.randint(0, 4)
        return name

    def _move_lines_of_unit(self) -> str:
        name = self._a_unit()
        self._units[name].blank_lines = self._random.randint(0, 4)
        return name

    def _change_flags(self) -> str:
        name = self._a_unit()
        self._units[name].flags = [] if self._units[name].flags else ["-DFEATURE=1"]
        return name

    def _change_table(self) -> str:
        name = self._a_unit()
        self._units[name].in_table = self._random.choice([None, *self._callable()])
        return name

    def _change_class(self) -> str:
        units = sorted(name for name in self._units if name.endswith(".cpp"))
        if not units:
            return ""
        name = self._random.choice(units)
        self._units[name].has_class ^= True
        return name

    def _add_unit(self) -> str:
        name = f"{self._random.choice('cklz')}{self._count}{self._random.choice(('.c', '.cpp'))}"
        self._units[name] = self._new_unit()
        self._functions[f"f{self._count}"] = _Function(place=name, documented=True)
        self._count += 1
        return name

    def _remove_unit(self) -> str:
        # a.c defines the variable that each unit reads.
        names = sorted(self._units.keys() - {"a.c"})
        if len(names) < 3:
            return ""
        name = self._random.choice(names)
        del self._units[name]
        self._functions = {key: value for key, value in self._functions.items() if value.place != name}
        for function in self._functions.values():
            if function.strong_place == name:
                function.strong_place = None
        self._listings = [listing for listing in self._listings if listing[0] != name]
        return name

    def _rename_unit(self) -> str:
        old = self._a_unit()
        if old == "a.c":
            return ""
        new = f"{self._random.choice('bdxy')}{self._count}{Path(old).suffix}"
        self._count += 1
        self._units[new] = self._units.pop(old)
        for function in self._functions.values():
            if function.place == old:
                function.place = new
            if function.strong_place == old:
                function.strong_place = new
        self._listings = [(new if unit == old else unit, flags) for unit, flags in self._listings]
        return f"{old} to {new}"

    def _add_listing(self) -> str:
        name = self._a_unit()
        self._listings.append((name, ["-DFEATURE=1", f"-DLISTING_{len(self._listings)}=1"]))
        return name

    def _remove_listing(self) -> str:
        return self._listings.pop()[0] if self._listings else ""

    _OPERATIONS: tuple[Callable[[RandomProject], str], ...] = (
        _add_function, _remove_function, _change_body, _move_function, _move_into_header,
        _change_weak, _change_strong_definition, _change_include, _change_include_of_header, _change_macro,
        _change_gate_of_header, _move_lines_of_header, _move_lines_of_unit, _change_flags, _change_table,
        _change_class, _add_unit, _remove_unit, _rename_unit, _add_listing, _remove_listing,
    )

    # ── The files ──

    def write(self, root: Path, toolchain: Toolchain) -> None:
        """Write the files of the state into *root*, and compile each unit with *toolchain*."""
        for path in root.iterdir():
            path.unlink()
        self._write(root / "declarations.h", self._declarations())
        self._write(root / "classes.hpp", _CLASSES)
        for name in self._headers:
            self._write(root / f"{name}.h", self._text_of_header(name))
        for name in self._units:
            self._write(root / name, self._text_of_unit(name))
        listings = [(name, unit.flags) for name, unit in self._units.items()] + self._listings
        write_compile_commands(root / "compile_commands.json", [
            {
                "directory": str(root), "file": name,
                "arguments": toolchain.arguments(name, "-I.", *flags),
            }
            for name, flags in listings
        ])

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8", newline="\n")

    def _declarations(self) -> str:
        functions = "".join(f"int {name}(void);\n" for name in self._callable())
        return f"#pragma once\n{_C_BEGIN}extern int g_feature;\n{_OPERATIONS_TYPE}{functions}{_C_END}"

    def _text_of_header(self, name: str) -> str:
        header = self._headers[name]
        guard = f"{name.upper()}_H"
        gated = f"#ifdef FEATURE\nstruct gated_{name} {{ int z; }};\n#endif\n" if header.gated else ""
        return (
            f"#ifndef {guard}\n#define {guard}\n#include \"declarations.h\"\n"
            + "".join(f'#include "{other}.h"\n' for other in header.includes)
            + "\n" * header.blank_lines
            + f"#define VALUE_{name} {header.value}\n#define ADD_{name}(x) ((x) + VALUE_{name})\n"
            + f"struct data_{name} {{ int a; struct {{ int q; }} inner; }};\n"
            + f"enum state_{name} {{ {name}_FIRST = {header.value}, {name}_SECOND }};\n"
            + gated
            + "".join(
                self._text_of_function(key, "static inline ") for key, function in self._functions.items()
                if function.place == name
            )
            + "#endif\n"
        )

    def _text_of_unit(self, name: str) -> str:
        unit = self._units[name]
        stem = name.replace(".", "_")
        is_cpp = name.endswith(".cpp")
        text = '#include "declarations.h"\n' + "".join(f'#include "{header}.h"\n' for header in sorted(unit.includes))
        text += "\n" * unit.blank_lines
        if name == "a.c":
            text += "int g_feature;\n"
        if is_cpp and unit.has_class:
            text += _CLASS_OF_UNIT.replace("@", stem)
        if is_cpp:
            text += 'extern "C" {\n'
        for key, function in self._functions.items():
            if function.place == name and function.strong_place != name:
                text += self._text_of_function(key, "__attribute__((weak)) " if function.weak else "")
            elif function.strong_place == name and function.place in self._units:
                text += self._text_of_function(key, "")
        if is_cpp:
            text += "}\n"
        if unit.in_table in self._callable():
            text += (
                f"static const struct operations table_{stem} = {{ {unit.in_table}, 1 }};\n"
                f"int call_{stem}(void) {{ return table_{stem}.run(); }}\n"
            )
        return text

    def _text_of_function(self, name: str, prefix: str) -> str:
        function = self._functions[name]
        known = set(self._callable())
        comment = f"/** The documentation of {name}. */\n" if function.documented else ""
        gate = "#ifdef FEATURE\n  g_feature = 1;\n#else\n  g_feature = 2;\n#endif\n" if function.gated else ""
        calls = "".join(f"  {other}();\n" for other in function.calls if other in known)
        return f"{comment}{prefix}int {name}(void)\n{{\n{calls}{gate}  return {function.value};\n}}\n"


_C_BEGIN = "#ifdef __cplusplus\nextern \"C\" {\n#endif\n"
_C_END = "#ifdef __cplusplus\n}\n#endif\n"
_OPERATIONS_TYPE = "typedef int (*run_t)(void);\nstruct operations { run_t run; int id; };\n"

_CLASSES = """\
#pragma once
class Base { public: virtual int go() { return 1; } };
template <typename T> struct Box { T value; int get() { return value.go(); } };
"""

_CLASS_OF_UNIT = """\
#include "classes.hpp"
class Derived_@ : public Base { public: int go() override { return 2; } };
int use_@() { Box<Derived_@> box; auto same = [](int x) { return x; }; return box.get() + same(1); }
"""
