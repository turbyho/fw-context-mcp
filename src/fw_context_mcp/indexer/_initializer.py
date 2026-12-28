"""The initializer of a declaration, as the compiler gives it.

The children of a declaration mix three expressions: the operand of a
``__typeof__`` or ``decltype`` in its type, the size of an array (or the
width of a bit field), and the initializer.  WHY not their places: in a
macro expansion each of them has the place of the name.
"""

from __future__ import annotations

from ._libclang import cindex as cx

_K = cx.CursorKind


def _variable_initializer(declaration: cx.Cursor) -> cx.Cursor | None:
    """``clang_Cursor_getVarDeclInitializer``, which the binding does not have.  It reads a parameter too."""
    function = cx.conf.lib["clang_Cursor_getVarDeclInitializer"]
    function.argtypes = [cx.Cursor]
    function.restype = cx.Cursor
    return cx.Cursor.from_result(function(declaration), declaration)


def _field_has_initializer(declaration: cx.Cursor) -> bool:
    """The field has a default initializer (`cb_t cb = f;`, `cb_t cb{f};`).

    libclang has no function for it.  The printer of the compiler leaves
    the initializer out on request, thus the two texts differ when there
    is one.  Limit: they also differ for a field whose type holds a lambda
    with an initializer in its body (`decltype([] { int i = 0; }) f;`).
    """
    policy = cx.PrintingPolicy.create(declaration)
    texts = []
    for suppress in (0, 1):
        policy.set_property(cx.PrintingPolicyProperty.SuppressInitializers, suppress)
        texts.append(declaration.pretty_printed(policy))
    return texts[0] != texts[1]


def initializer_of(declaration: cx.Cursor, expressions: list[cx.Cursor]) -> cx.Cursor | None:
    """The initializer among *expressions*, the expression children of a variable, a parameter or a field.

    None: the declaration has no initializer, or none that the source
    writes (the loop variable of a range ``for``).
    """
    if not expressions:
        return None
    if declaration.kind == _K.FIELD_DECL:
        # The type and the size of a field come before its initializer.  For
        # a bit field with an initializer (`int b : 3 = 2;`), libclang gives
        # the width only.  The width is a constant, thus it holds no fact.
        return expressions[-1] if _field_has_initializer(declaration) else None
    initializer = _variable_initializer(declaration)
    if initializer is None:
        return None
    # The hash of an expression is the hash of its node: a cursor of an
    # other path of the binding can hold other data, thus `==` can fail.
    return next((e for e in expressions if e.hash == initializer.hash and e.kind == initializer.kind), None)
