"""The function that a call names.

A call names its function when its callee is a reference to it, also in
parentheses and with a ``*`` or ``&``.  The references (``symbols``) and the
slot facts (``_slots``) must agree on this: one of them must not give a
direct call where the other one gives an address.  WHY a module of its own:
``_slots`` imports ``symbols``.
"""

from __future__ import annotations

import re

from ._libclang import cindex as cx

_K = cx.CursorKind

_FUNCTIONS = frozenset({
    _K.FUNCTION_DECL, _K.CXX_METHOD, _K.CONSTRUCTOR, _K.DESTRUCTOR,
    _K.CONVERSION_FUNCTION, _K.FUNCTION_TEMPLATE,
})
# The kinds whose address is a function value.
_ADDRESS_KINDS = frozenset({_K.FUNCTION_DECL, _K.CXX_METHOD, _K.FUNCTION_TEMPLATE})
_REFERENCE_EXPRESSIONS = frozenset({_K.DECL_REF_EXPR, _K.MEMBER_REF_EXPR})
_TRANSPARENT = frozenset({_K.UNEXPOSED_EXPR, _K.PAREN_EXPR})
# The name of an operator (`operator()`, `operator=`, `operator new`), and
# not a function whose name starts with the word (`operatorSelect`).
_OPERATOR_NAME = re.compile(r"operator(?![A-Za-z0-9_])")


def _kind(cursor: cx.Cursor) -> cx.CursorKind | None:
    """The kind of *cursor*, or None for a kind that the binding does not know."""
    try:
        return cursor.kind
    except ValueError:
        return None


def _unwrap(expression: cx.Cursor) -> cx.Cursor:
    while _kind(expression) in _TRANSPARENT:
        children = list(expression.get_children())
        if len(children) != 1:
            break
        expression = children[0]
    return expression


def _callee(expression: cx.Cursor) -> cx.Cursor:
    """The expression under the parentheses, the implicit casts and the `*` or `&` of a callee."""
    expression = _unwrap(expression)
    while _kind(expression) == _K.UNARY_OPERATOR:
        children = list(expression.get_children())
        if len(children) != 1:
            break
        expression = _unwrap(children[0])
    return expression


def _has_callee(call: cx.Cursor) -> bool:
    """*call* has a callee: its first child.  A construction has none: each child is an argument."""
    children = list(call.get_children())
    return bool(children) and len(children) == len(list(call.get_arguments())) + 1


def _callee_child(children: list[cx.Cursor], function: cx.Cursor) -> cx.Cursor | None:
    """The one of the *children* of a call that names *function* as its callee.

    It is the first child.  An operator in operator syntax (`a = b`,
    `a(x)`, `a[i]`) has the reference among the operands.
    """
    for child in children if _OPERATOR_NAME.match(function.spelling) else children[:1]:
        named = _callee(child)
        if _kind(named) in _REFERENCE_EXPRESSIONS and named.referenced == function:
            return child
    return None


def _direct_function(call: cx.Cursor) -> cx.Cursor | None:
    """The function that *call* names, or None for a call through a value.

    WHY not ``referenced`` alone: libclang gives the callee of the inner
    call for `pick(a)(5)` and for `table[i](4)` with an ``operator[]``,
    thus such an indirect call was a direct call of `pick` (review of
    phase 5a).  A call names its function when its callee is a reference
    to it.  The callee is the first child; an operator in operator syntax
    (`a = b`, `a(x)`, `a[i]`) has the reference among the operands.  A
    construction has no callee.  libclang gives no ``referenced`` for a
    function name in parentheses (`(h)(5)`, `(*h)(6)`, `(&h)(7)`, as a macro
    writes `(fn)(args)`): the callee tells it there.
    """
    function = call.referenced
    kind = _kind(function) if function is not None else None
    if kind == _K.CONSTRUCTOR:
        return function
    children = list(call.get_children())
    if kind not in _FUNCTIONS:
        if not _has_callee(call):
            return None
        callee = _callee(children[0])
        named = callee.referenced if _kind(callee) in _REFERENCE_EXPRESSIONS else None
        return named if named is not None and _kind(named) in _ADDRESS_KINDS else None
    return function if _callee_child(children, function) is not None else None


def _named_target(expression: cx.Cursor) -> cx.Cursor | None:
    """The declaration that *expression* names: ``referenced``, also for a call by a name in parentheses.

    WHY not ``_direct_function`` for each call: a caller of this function
    reads the constructions and the dependent calls too, and ``referenced``
    gives their target.
    """
    target = expression.referenced
    if target is None and _kind(expression) == _K.CALL_EXPR:
        return _direct_function(expression)
    return target


def _operands(call: cx.Cursor) -> list[cx.Cursor]:
    """The children of *call* without the reference that names the function of the call.

    WHY by the node and not by the name: in `post(post)`, the callee is a
    call of the function, and the argument takes its address.
    """
    children = list(call.get_children())
    function = _named_target(call)
    callee = _callee_child(children, function) if function is not None else None
    return [child for child in children if child is not callee]
