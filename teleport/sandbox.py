"""AST-whitelisted tree-walking interpreter for teleported functions.

Client source is parsed with :mod:`ast` and evaluated node by node.
``eval``/``exec``/``compile`` are never applied to client source.

This is a toy sandbox for a demo protocol, not production isolation:
it restricts the language to a small subset and enforces resource
limits, but it runs in the server process. See CONTRACT.md.

Allowed subset (binding, CONTRACT.md):
  literals (int/float/str/bool/None), names, arithmetic / comparison /
  boolean ops, if/elif/else, for/while (+else), break/continue, return,
  list/dict/set/tuple displays, comprehensions (incl. generator
  expressions, evaluated eagerly), subscript, slicing, conditional
  expressions, nested function definitions and lambdas as local values,
  calls to whitelisted builtins and whitelisted methods.

Forbidden: imports, classes, attribute access except whitelisted method
calls, dunder names, global/nonlocal, try/except, with, yield, await,
starred arguments/displays, f-strings, decorators, annotations,
*args/**kwargs, and any name not defined locally or whitelisted.

Limits: step budget, wall-clock deadline, result size (JSON bytes),
source size, call depth, plus internal caps on collection/string/int
sizes so a single operation cannot allocate unbounded memory before the
step budget notices. One step is charged per statement execution,
loop/comprehension iteration, call, and element materialized by a
builtin; expression nodes inside a single statement are bounded by the
AST size/depth caps, and the wall-clock deadline is the hard backstop.
"""

from __future__ import annotations

import ast
import json
import math
import operator
from operator import itemgetter
import time
from dataclasses import dataclass
from typing import Any, NamedTuple, Optional

__all__ = [
    "Limits",
    "SandboxError",
    "SandboxResult",
    "run_function",
    "WHITELISTED_BUILTINS",
    "WHITELISTED_METHODS",
]

WHITELISTED_BUILTINS = frozenset(
    {
        "len", "sum", "min", "max", "sorted", "abs", "round",
        "int", "float", "str", "bool", "list", "dict", "set",
        "tuple", "range", "enumerate", "zip",
    }
)

_DICT_METHODS = frozenset({"get", "keys", "values", "items"})
_STR_METHODS = frozenset(
    {"lower", "upper", "strip", "split", "startswith", "endswith"}
)
_LIST_METHODS = frozenset({"append"})
WHITELISTED_METHODS = _DICT_METHODS | _STR_METHODS | _LIST_METHODS

# Internal allocation caps (independent of the configurable limits).
_MAX_COLLECTION = 1_000_000       # elements in any list/dict/set/tuple
_MAX_STRING = 4_194_304           # characters in any string
_MAX_RANGE = 5_000_000            # length of a range object
_MAX_INT_BITS = 16_384            # bits in any integer
_MAX_AST_DEPTH = 128
_MAX_AST_NODES = 20_000
_MAX_RESULT_DEPTH = 100

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_,
    ast.BitXor: operator.xor,
}
_EMPTY_KWARGS: dict = {}
_CMPOPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


class SandboxError(Exception):
    """Raised for every sandbox rejection or runtime failure.

    ``code`` is a stable machine-readable string (sent over the wire in
    ERROR frames); ``message`` is human-readable detail.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Limits:
    step_budget: int = 2_000_000
    deadline_seconds: float = 2.0
    result_bytes: int = 1_048_576        # 1 MiB of JSON
    source_bytes: int = 65_536           # 64 KiB
    max_depth: int = 64                  # nested user-function calls

    def __post_init__(self) -> None:
        for name in ("step_budget", "result_bytes", "source_bytes", "max_depth"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise SandboxError("invalid_limits", f"{name} must be a positive int")
        if (
            isinstance(self.deadline_seconds, bool)
            or not isinstance(self.deadline_seconds, (int, float))
            or not math.isfinite(self.deadline_seconds)
            or self.deadline_seconds <= 0
        ):
            raise SandboxError(
                "invalid_limits", "deadline_seconds must be a positive number"
            )

    @classmethod
    def from_dict(cls, data: Optional[dict], ceiling: Optional["Limits"] = None) -> "Limits":
        """Build limits from a wire dict, clamped to ``ceiling``.

        Clients may only tighten limits, never loosen them past the
        server ceiling. Unknown keys are rejected.
        """
        ceiling = ceiling or cls()
        if data is None:
            return ceiling
        if not isinstance(data, dict):
            raise SandboxError("invalid_limits", "limits must be an object")
        known = {"step_budget", "deadline_seconds", "result_bytes",
                 "source_bytes", "max_depth"}
        unknown = set(data) - known
        if unknown:
            raise SandboxError(
                "invalid_limits", f"unknown limit(s): {sorted(unknown)}"
            )
        values = {}
        for name in known:
            if name not in data:
                values[name] = getattr(ceiling, name)
                continue
            raw = data[name]
            if name == "deadline_seconds":
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    raise SandboxError("invalid_limits", "deadline_seconds must be a number")
                values[name] = min(float(raw), ceiling.deadline_seconds)
            else:
                if isinstance(raw, bool) or not isinstance(raw, int):
                    raise SandboxError("invalid_limits", f"{name} must be an int")
                values[name] = min(raw, getattr(ceiling, name))
        return cls(**values)

    def to_dict(self) -> dict:
        return {
            "step_budget": self.step_budget,
            "deadline_seconds": self.deadline_seconds,
            "result_bytes": self.result_bytes,
            "source_bytes": self.source_bytes,
            "max_depth": self.max_depth,
        }


class SandboxResult(NamedTuple):
    value: Any            # plain JSON-compatible value
    steps: int
    duration_ms: float


# --------------------------------------------------------------------------
# Internal value types
# --------------------------------------------------------------------------

class _Env:
    __slots__ = ("vars", "parent")

    def __init__(self, parent: Optional["_Env"] = None):
        self.vars: dict = {}
        self.parent = parent

    def lookup(self, name: str) -> Any:
        env: Optional[_Env] = self
        while env is not None:
            if name in env.vars:
                return env.vars[name]
            env = env.parent
        raise KeyError(name)

    def set_local(self, name: str, value: Any) -> None:
        self.vars[name] = value


class _UserFunction:
    __slots__ = ("name", "params", "defaults", "body", "is_lambda", "closure")

    def __init__(self, name, params, defaults, body, is_lambda, closure):
        self.name = name
        self.params = params          # list[str]
        self.defaults = defaults      # dict[str, value]
        self.body = body              # list[stmt] or expr for lambda
        self.is_lambda = is_lambda
        self.closure = closure


class _Builtin:
    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name


_BUILTIN_VALUES = {name: _Builtin(name) for name in WHITELISTED_BUILTINS}


class _Return(Exception):
    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


def _is_frozen(value: Any) -> bool:
    return bool(getattr(value, "_teleport_frozen", False))


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


# --------------------------------------------------------------------------
# Static validation
# --------------------------------------------------------------------------

_ALLOWED_NODES = frozenset(
    {
        ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Lambda,
        ast.Return, ast.Assign, ast.AugAssign, ast.For, ast.While, ast.If,
        ast.Break, ast.Continue, ast.Pass, ast.Expr,
        ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Call,
        ast.keyword, ast.IfExp, ast.Name, ast.Constant, ast.List,
        ast.Tuple, ast.Set, ast.Dict, ast.Subscript, ast.Slice,
        ast.Attribute, ast.ListComp, ast.SetComp, ast.DictComp,
        ast.GeneratorExp, ast.comprehension, ast.Load, ast.Store,
        ast.And, ast.Or, ast.Not, ast.Invert, ast.UAdd, ast.USub,
        ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
        ast.Pow, ast.BitOr, ast.BitAnd, ast.BitXor, ast.LShift, ast.RShift,
        ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
        ast.In, ast.NotIn, ast.Is, ast.IsNot,
    }
)


def _validate(tree: ast.Module) -> None:
    """Reject forbidden constructs anywhere, even in dead code."""
    count = 0
    # stack of (node, parent, depth)
    stack = [(tree, None, 0)]
    while stack:
        node, parent, depth = stack.pop()
        count += 1
        if count > _MAX_AST_NODES:
            raise SandboxError("source_too_complex", "too many AST nodes")
        if depth > _MAX_AST_DEPTH:
            raise SandboxError("source_too_deep", "expression nesting too deep")
        if type(node) not in _ALLOWED_NODES:
            raise SandboxError(
                "forbidden_syntax",
                f"{type(node).__name__} is not allowed in teleported functions",
            )
        if isinstance(node, ast.Attribute):
            if not (isinstance(parent, ast.Call) and parent.func is node):
                raise SandboxError(
                    "forbidden_attribute",
                    "attribute access is only allowed as a whitelisted method call",
                )
            if node.attr not in WHITELISTED_METHODS or _is_dunder(node.attr):
                raise SandboxError(
                    "forbidden_attribute", f"method {node.attr!r} is not whitelisted"
                )
        elif isinstance(node, ast.Name):
            if _is_dunder(node.id):
                raise SandboxError("forbidden_name", f"dunder name {node.id!r} is forbidden")
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float, str, bool, type(None))):
                raise SandboxError(
                    "forbidden_literal",
                    f"{type(node.value).__name__} literals are not allowed",
                )
            if isinstance(node.value, int) and not isinstance(node.value, bool):
                if node.value.bit_length() > _MAX_INT_BITS:
                    raise SandboxError("literal_too_large", "integer literal too large")
            if isinstance(node.value, float) and not math.isfinite(node.value):
                raise SandboxError("forbidden_literal", "non-finite float literal")
        elif isinstance(node, (ast.FunctionDef, ast.Lambda)):
            _validate_signature(node)
        elif isinstance(node, ast.Dict):
            if any(key is None for key in node.keys):
                raise SandboxError("forbidden_syntax", "dict unpacking (**) is not allowed")
        elif isinstance(node, ast.comprehension):
            if node.is_async:
                raise SandboxError(
                    "forbidden_syntax", "async comprehensions are not allowed"
                )
        elif isinstance(node, ast.keyword):
            if node.arg is None:
                raise SandboxError("forbidden_syntax", "**kwargs are not allowed")
            if _is_dunder(node.arg):
                raise SandboxError("forbidden_name", f"dunder name {node.arg!r} is forbidden")
        for child in ast.iter_child_nodes(node):
            stack.append((child, node, depth + 1))


def _validate_signature(node) -> None:
    if isinstance(node, ast.FunctionDef):
        if node.decorator_list:
            raise SandboxError("forbidden_syntax", "decorators are not allowed")
        if _is_dunder(node.name):
            raise SandboxError("forbidden_name", f"dunder name {node.name!r} is forbidden")
        if node.returns is not None:
            raise SandboxError("forbidden_syntax", "annotations are not allowed")
        if getattr(node, "type_params", None):
            raise SandboxError("forbidden_syntax", "type parameters are not allowed")
    args = node.args
    if args.vararg is not None or args.kwarg is not None or args.kwonlyargs:
        raise SandboxError(
            "forbidden_syntax", "*args/**kwargs/keyword-only parameters are not allowed"
        )
    for arg in list(args.posonlyargs) + list(args.args):
        if _is_dunder(arg.arg):
            raise SandboxError("forbidden_name", f"dunder name {arg.arg!r} is forbidden")
        if arg.annotation is not None:
            raise SandboxError("forbidden_syntax", "annotations are not allowed")


def _params_of(node) -> list:
    return [a.arg for a in list(node.args.posonlyargs) + list(node.args.args)]


# --------------------------------------------------------------------------
# Interpreter
# --------------------------------------------------------------------------

class _Interpreter:
    def __init__(self, limits: Limits):
        self.limits = limits
        self._step_budget = limits.step_budget
        self._deadline_seconds = limits.deadline_seconds
        self.steps = 0
        self.depth = 0
        self._since_clock_check = 0
        self.started = time.monotonic()
        self.deadline = self.started + limits.deadline_seconds

    # -- accounting ------------------------------------------------------
    def tick(self, n: int = 1) -> None:
        self.steps += n
        if self.steps > self._step_budget:
            raise SandboxError(
                "step_limit_exceeded",
                f"step budget of {self._step_budget} exceeded",
            )
        self._since_clock_check += n
        if self._since_clock_check >= 4096:
            self._since_clock_check = 0
            if time.monotonic() > self.deadline:
                raise SandboxError(
                    "deadline_exceeded",
                    f"deadline of {self._deadline_seconds}s exceeded",
                )

    def _charge_one(self) -> None:
        """Inline-friendly single-step charge used by the dispatchers."""
        self.steps += 1
        if self.steps > self._step_budget:
            raise SandboxError(
                "step_limit_exceeded",
                f"step budget of {self._step_budget} exceeded",
            )
        if self.steps & 4095 == 0 and time.monotonic() > self.deadline:
            raise SandboxError(
                "deadline_exceeded",
                f"deadline of {self._deadline_seconds}s exceeded",
            )

    # -- statements ------------------------------------------------------
    def exec_block(self, stmts, env: _Env) -> None:
        exec_stmt = self.exec_stmt
        for stmt in stmts:
            exec_stmt(stmt, env)

    def exec_stmt(self, node, env: _Env) -> None:
        self.steps += 1
        if self.steps > self._step_budget:
            raise SandboxError(
                "step_limit_exceeded",
                f"step budget of {self._step_budget} exceeded",
            )
        if self.steps & 4095 == 0 and time.monotonic() > self.deadline:
            raise SandboxError(
                "deadline_exceeded",
                f"deadline of {self._deadline_seconds}s exceeded",
            )
        if type(node) is ast.Assign:
            self._exec_assign(node, env)
            return
        handler = self._STMT_HANDLERS.get(type(node))
        if handler is None:
            raise SandboxError(
                "forbidden_syntax", f"{type(node).__name__} is not allowed"
            )
        handler(self, node, env)

    def _exec_return(self, node, env):
        value = self.eval_expr(node.value, env) if node.value is not None else None
        raise _Return(value)

    def _exec_expr_stmt(self, node, env):
        self.eval_expr(node.value, env)

    def _exec_pass(self, node, env):
        pass

    def _exec_break(self, node, env):
        raise _Break()

    def _exec_continue(self, node, env):
        raise _Continue()

    def _exec_assign(self, node, env):
        value = self.eval_expr(node.value, env)
        targets = node.targets
        if len(targets) == 1:
            target = targets[0]
            target_type = type(target)
            if target_type is ast.Name:
                env.vars[target.id] = value
                return
            if target_type is ast.Subscript:
                container = self.eval_expr(target.value, env)
                key_node = target.slice
                key = self._eval_subscript_key(key_node, env) \
                    if type(key_node) is ast.Slice else self.eval_expr(key_node, env)
                container_type = type(container)
                if container_type is dict:
                    try:
                        container[key] = value
                    except TypeError as exc:
                        raise SandboxError("runtime_error", str(exc))
                    if len(container) > _MAX_COLLECTION:
                        raise SandboxError("value_too_large", "collection grew too large")
                    return
                if container_type is list and type(key) is not slice:
                    try:
                        container[key] = value
                    except (IndexError, TypeError) as exc:
                        raise SandboxError("runtime_error", str(exc))
                    return
                self._subscript_assign(container, key, value)
                return
        for target in targets:
            self.assign(target, value, env)

    def _exec_aug_assign_stmt(self, node, env):
        self.exec_aug_assign(node, env)

    def _exec_if(self, node, env):
        branch = node.body if self.eval_expr(node.test, env) else node.orelse
        self.exec_block(branch, env)

    def _exec_for(self, node, env):
        iterable = self.eval_expr(node.iter, env)
        target = node.target
        target_name = target.id if type(target) is ast.Name else None
        body = node.body
        env_vars = env.vars
        exec_stmt = self.exec_stmt
        exec_block = self.exec_block
        broke = False
        for item in self._iterate(iterable):
            self.steps += 1
            if self.steps > self._step_budget:
                raise SandboxError(
                    "step_limit_exceeded",
                    f"step budget of {self._step_budget} exceeded",
                )
            if target_name is not None:
                env_vars[target_name] = item
            else:
                self.assign(target, item, env)
            try:
                if len(body) == 1:
                    exec_stmt(body[0], env)
                else:
                    exec_block(body, env)
            except _Continue:
                continue
            except _Break:
                broke = True
                break
        if not broke:
            self.exec_block(node.orelse, env)

    def _exec_while(self, node, env):
        broke = False
        while True:
            self.steps += 1
            if self.steps > self._step_budget:
                raise SandboxError(
                    "step_limit_exceeded",
                    f"step budget of {self._step_budget} exceeded",
                )
            if self.steps & 4095 == 0 and time.monotonic() > self.deadline:
                raise SandboxError(
                    "deadline_exceeded",
                    f"deadline of {self._deadline_seconds}s exceeded",
                )
            if not self.eval_expr(node.test, env):
                break
            try:
                self.exec_block(node.body, env)
            except _Continue:
                continue
            except _Break:
                broke = True
                break
        if not broke:
            self.exec_block(node.orelse, env)

    def _exec_function_def(self, node, env):
        env.vars[node.name] = self._make_function(node, env, is_lambda=False)

    _STMT_HANDLERS = {
        ast.Return: _exec_return,
        ast.Expr: _exec_expr_stmt,
        ast.Pass: _exec_pass,
        ast.Break: _exec_break,
        ast.Continue: _exec_continue,
        ast.Assign: _exec_assign,
        ast.AugAssign: _exec_aug_assign_stmt,
        ast.If: _exec_if,
        ast.For: _exec_for,
        ast.While: _exec_while,
        ast.FunctionDef: _exec_function_def,
    }

    def exec_aug_assign(self, node: ast.AugAssign, env: _Env) -> None:
        rhs = self.eval_expr(node.value, env)
        target = node.target
        target_type = type(target)
        if target_type is ast.Name:
            current = self._lookup(target.id, env)
            if type(node.op) is ast.Add and isinstance(current, list) \
                    and isinstance(rhs, (list, tuple)):
                self._check_mutable(current)
                self._check_collection_size(len(current) + len(rhs))
                current.extend(rhs)
                return
            env.vars[target.id] = self._binop(node.op, current, rhs)
            return
        if target_type is ast.Subscript:
            container = self.eval_expr(target.value, env)
            key = self._subscript_key(target.slice, env)
            current = self._subscript(container, key)
            self._subscript_assign(container, key, self._binop(node.op, current, rhs))
            return
        raise SandboxError("forbidden_syntax", "unsupported augmented assignment target")

    def assign(self, target, value, env: _Env) -> None:
        target_type = type(target)
        if target_type is ast.Name:
            env.vars[target.id] = value
            return
        if target_type is ast.Tuple or target_type is ast.List:
            items = self._materialize(value)
            if len(items) != len(target.elts):
                raise SandboxError(
                    "runtime_error",
                    f"cannot unpack {len(items)} values into {len(target.elts)} targets",
                )
            for elt, item in zip(target.elts, items):
                self.assign(elt, item, env)
            return
        if target_type is ast.Subscript:
            container = self.eval_expr(target.value, env)
            key = self._subscript_key(target.slice, env)
            self._subscript_assign(container, key, value)
            return
        raise SandboxError("forbidden_syntax", "unsupported assignment target")

    def _subscript_key(self, node, env: _Env):
        if type(node) is ast.Slice:
            return self._eval_subscript_key(node, env)
        return self.eval_expr(node, env)

    # -- expressions -----------------------------------------------------
    def eval_expr(self, node, env: _Env):
        node_type = type(node)
        if node_type is ast.Name:
            name = node.id
            try:
                return env.vars[name]
            except KeyError:
                pass
            current = env.parent
            while current is not None:
                try:
                    return current.vars[name]
                except KeyError:
                    current = current.parent
            if name in WHITELISTED_BUILTINS:
                return _BUILTIN_VALUES[name]
            raise SandboxError("undefined_name", f"name {name!r} is not defined")
        if node_type is ast.Constant:
            return node.value
        if node_type is ast.Subscript:
            container = self.eval_expr(node.value, env)
            key_node = node.slice
            key = self._eval_subscript_key(key_node, env) \
                if type(key_node) is ast.Slice else self.eval_expr(key_node, env)
            try:
                result = container[key]
            except KeyError:
                raise SandboxError("runtime_error", f"key {key!r} not present")
            except (IndexError, ValueError) as exc:
                raise SandboxError("runtime_error", str(exc))
            except TypeError as exc:
                if isinstance(container, (dict, list, tuple, str, range)):
                    raise SandboxError("runtime_error", str(exc))
                raise SandboxError(
                    "runtime_error",
                    f"{type(container).__name__} value is not subscriptable",
                )
            if type(result) is list and _is_frozen(container):
                return list(result)  # slicing a frozen list yields a plain list
            return result
        if node_type is ast.BinOp:
            left = self.eval_expr(node.left, env)
            right = self.eval_expr(node.right, env)
            if (type(left) is int or type(left) is float) \
                    and (type(right) is int or type(right) is float):
                op_type = type(node.op)
                try:
                    if op_type is ast.Add:
                        result = left + right
                    elif op_type is ast.Sub:
                        result = left - right
                    elif op_type is ast.Mult:
                        result = left * right
                    elif op_type is ast.Div:
                        return left / right
                    elif op_type is ast.FloorDiv:
                        result = left // right
                    elif op_type is ast.Mod:
                        result = left % right
                    else:
                        return self._binop(node.op, left, right)
                except ZeroDivisionError:
                    raise SandboxError("runtime_error", "division by zero")
                except (TypeError, ValueError, OverflowError) as exc:
                    raise SandboxError("runtime_error", str(exc))
                if type(result) is int and result.bit_length() > _MAX_INT_BITS:
                    raise SandboxError("value_too_large", "integer grew too large")
                return result
            return self._binop(node.op, left, right)
        if node_type is ast.Call:
            return self._eval_call(node, env)
        handler = self._EXPR_HANDLERS.get(node_type)
        if handler is None:
            raise SandboxError(
                "forbidden_syntax", f"{node_type.__name__} is not allowed"
            )
        return handler(self, node, env)

    def _eval_name(self, node, env):
        name = node.id
        current = env
        while current is not None:
            try:
                return current.vars[name]
            except KeyError:
                current = current.parent
        if name in WHITELISTED_BUILTINS:
            return _BUILTIN_VALUES[name]
        raise SandboxError("undefined_name", f"name {name!r} is not defined")

    def _eval_constant(self, node, env):
        return node.value

    def _eval_binop(self, node, env):
        left = self.eval_expr(node.left, env)
        right = self.eval_expr(node.right, env)
        fn = _BINOPS.get(type(node.op))
        if fn is not None and type(left) in (int, float) \
                and type(right) in (int, float):
            try:
                result = fn(left, right)
            except ZeroDivisionError:
                raise SandboxError("runtime_error", "division by zero")
            except (TypeError, ValueError, OverflowError) as exc:
                raise SandboxError("runtime_error", str(exc))
            if type(result) is int and result.bit_length() > _MAX_INT_BITS:
                raise SandboxError("value_too_large", "integer grew too large")
            return result
        return self._binop(node.op, left, right)

    def _eval_unary(self, node, env):
        return self._unary(node.op, self.eval_expr(node.operand, env))

    def _eval_boolop(self, node, env):
        result = None
        if type(node.op) is ast.And:
            for value_node in node.values:
                result = self.eval_expr(value_node, env)
                if not result:
                    return result
        else:
            for value_node in node.values:
                result = self.eval_expr(value_node, env)
                if result:
                    return result
        return result

    def _eval_compare(self, node, env):
        left = self.eval_expr(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = self.eval_expr(comparator, env)
            op_type = type(op)
            try:
                if op_type is ast.Eq:
                    matched = left == right
                elif op_type is ast.NotEq:
                    matched = left != right
                elif op_type is ast.Lt:
                    matched = left < right
                elif op_type is ast.LtE:
                    matched = left <= right
                elif op_type is ast.Gt:
                    matched = left > right
                elif op_type is ast.GtE:
                    matched = left >= right
                else:
                    matched = self._compare(op, left, right)
            except SandboxError:
                raise
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
            if not matched:
                return False
            left = right
        return True

    def _eval_ifexp(self, node, env):
        branch = node.body if self.eval_expr(node.test, env) else node.orelse
        return self.eval_expr(branch, env)

    def _eval_list(self, node, env):
        return [self.eval_expr(elt, env) for elt in node.elts]

    def _eval_tuple(self, node, env):
        return tuple(self.eval_expr(elt, env) for elt in node.elts)

    def _eval_set(self, node, env):
        try:
            return {self.eval_expr(elt, env) for elt in node.elts}
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))

    def _eval_dict(self, node, env):
        result = {}
        for key_node, value_node in zip(node.keys, node.values):
            key = self.eval_expr(key_node, env)
            value = self.eval_expr(value_node, env)
            try:
                result[key] = value
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        return result

    def _eval_subscript(self, node, env):
        container = self.eval_expr(node.value, env)
        key_node = node.slice
        key = self._eval_subscript_key(key_node, env) \
            if type(key_node) is ast.Slice else self.eval_expr(key_node, env)
        if type(container) in (dict, list, tuple, str, range) \
                or isinstance(container, (dict, list)):
            try:
                result = container[key]
            except KeyError:
                raise SandboxError("runtime_error", f"key {key!r} not present")
            except (IndexError, TypeError, ValueError) as exc:
                raise SandboxError("runtime_error", str(exc))
            if type(result) is list and type(container) is not list:
                return list(result)  # slicing a frozen list yields a plain list
            return result
        raise SandboxError(
            "runtime_error", f"{type(container).__name__} value is not subscriptable"
        )

    def _eval_lambda(self, node, env):
        return self._make_function(node, env, is_lambda=True)

    def _eval_attribute(self, node, env):
        # Validation only permits Attribute as a method-call target,
        # which _eval_call handles without evaluating it standalone.
        raise SandboxError("forbidden_attribute", "attribute access is not allowed")

    _EXPR_HANDLERS = {
        ast.Name: _eval_name,
        ast.Constant: _eval_constant,
        ast.BinOp: _eval_binop,
        ast.UnaryOp: _eval_unary,
        ast.BoolOp: _eval_boolop,
        ast.Compare: _eval_compare,
        ast.IfExp: _eval_ifexp,
        ast.List: _eval_list,
        ast.Tuple: _eval_tuple,
        ast.Set: _eval_set,
        ast.Dict: _eval_dict,
        ast.Subscript: _eval_subscript,
        ast.Call: None,  # filled in below, after _eval_call is defined
        ast.Lambda: _eval_lambda,
        ast.Attribute: _eval_attribute,
        ast.ListComp: None,
        ast.SetComp: None,
        ast.DictComp: None,
        ast.GeneratorExp: None,
    }

    def _eval_comprehension(self, node, env: _Env):
        # Comprehension variables live in their own scope (Python 3 rules).
        comp_env = _Env(parent=env)
        node_type = type(node)
        if node_type is ast.DictComp:
            out: Any = {}
        elif node_type is ast.SetComp:
            out = set()
        else:
            out = []  # ListComp and GeneratorExp (eager) both yield a list

        if len(node.generators) == 1:
            gen = node.generators[0]
            target = gen.target
            target_name = target.id if type(target) is ast.Name else None
            conditions = gen.ifs
            iterable = self.eval_expr(gen.iter, comp_env)
            for item in self._iterate(iterable):
                self.steps += 1
                if self.steps > self._step_budget:
                    raise SandboxError(
                        "step_limit_exceeded",
                        f"step budget of {self._step_budget} exceeded",
                    )
                if self.steps & 4095 == 0 and time.monotonic() > self.deadline:
                    raise SandboxError(
                        "deadline_exceeded",
                        f"deadline of {self._deadline_seconds}s exceeded",
                    )
                if target_name is not None:
                    comp_env.vars[target_name] = item
                else:
                    self.assign(target, item, comp_env)
                matched = True
                for cond in conditions:
                    if not self.eval_expr(cond, comp_env):
                        matched = False
                        break
                if not matched:
                    continue
                self._comp_emit(node, node_type, out, comp_env)
            return out

        def recurse(index: int) -> None:
            if index == len(node.generators):
                self.tick()
                self._comp_emit(node, node_type, out, comp_env)
                return
            gen = node.generators[index]
            iterable = self.eval_expr(gen.iter, comp_env)
            for item in self._iterate(iterable):
                self.tick()
                self.assign(gen.target, item, comp_env)
                if all(self.eval_expr(cond, comp_env) for cond in gen.ifs):
                    recurse(index + 1)

        recurse(0)
        return out

    def _comp_emit(self, node, node_type, out, comp_env) -> None:
        if node_type is ast.DictComp:
            key = self.eval_expr(node.key, comp_env)
            value = self.eval_expr(node.value, comp_env)
            try:
                out[key] = value
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        elif node_type is ast.SetComp:
            try:
                out.add(self.eval_expr(node.elt, comp_env))
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        else:
            out.append(self.eval_expr(node.elt, comp_env))
        if len(out) > _MAX_COLLECTION:
            raise SandboxError("value_too_large", "collection grew too large")

    def _eval_call(self, node: ast.Call, env: _Env):
        self.steps += 1
        if self.steps > self._step_budget:
            raise SandboxError(
                "step_limit_exceeded",
                f"step budget of {self._step_budget} exceeded",
            )
        eval_expr = self.eval_expr
        if type(node.func) is ast.Attribute:
            receiver = eval_expr(node.func.value, env)
            attr = node.func.attr
            if not node.keywords:
                if attr == "get" and isinstance(receiver, dict) \
                        and 1 <= len(node.args) <= 2:
                    key = eval_expr(node.args[0], env)
                    default = eval_expr(node.args[1], env) \
                        if len(node.args) == 2 else None
                    try:
                        return receiver.get(key, default)
                    except TypeError as exc:
                        raise SandboxError("runtime_error", str(exc))
                if attr == "append" and isinstance(receiver, list) \
                        and len(node.args) == 1:
                    value = eval_expr(node.args[0], env)
                    self._check_mutable(receiver)
                    self._check_collection_size(len(receiver) + 1)
                    receiver.append(value)
                    return None
                args = [eval_expr(arg, env) for arg in node.args]
                return self._call_method(receiver, attr, args, _EMPTY_KWARGS)
            args = [eval_expr(arg, env) for arg in node.args]
            kwargs = {kw.arg: eval_expr(kw.value, env) for kw in node.keywords}
            return self._call_method(receiver, attr, args, kwargs)
        func = eval_expr(node.func, env)
        args = [eval_expr(arg, env) for arg in node.args]
        kwargs = {kw.arg: eval_expr(kw.value, env) for kw in node.keywords} \
            if node.keywords else _EMPTY_KWARGS
        if type(func) is _UserFunction:
            return self._call_user(func, args, kwargs)
        if type(func) is _Builtin:
            return self._call_builtin(func.name, args, kwargs)
        raise SandboxError(
            "runtime_error", f"{type(func).__name__} value is not callable"
        )

    def _make_function(self, node, env: _Env, is_lambda: bool) -> _UserFunction:
        params = _params_of(node)
        if len(set(params)) != len(params):
            raise SandboxError("syntax_error", "duplicate parameter name")
        defaults = {}
        default_nodes = node.args.defaults
        for param, default_node in zip(params[len(params) - len(default_nodes):],
                                       default_nodes):
            defaults[param] = self.eval_expr(default_node, env)
        name = "<lambda>" if is_lambda else node.name
        body = node.body
        return _UserFunction(name, params, defaults, body, is_lambda, env)

    def _call_user(self, func: _UserFunction, args: list, kwargs: dict):
        self.steps += 1
        if self.steps > self._step_budget:
            raise SandboxError(
                "step_limit_exceeded",
                f"step budget of {self._step_budget} exceeded",
            )
        if self.steps & 4095 == 0 and time.monotonic() > self.deadline:
            raise SandboxError(
                "deadline_exceeded",
                f"deadline of {self._deadline_seconds}s exceeded",
            )
        if self.depth >= self.limits.max_depth:
            raise SandboxError(
                "recursion_depth_exceeded",
                f"call depth limit of {self.limits.max_depth} exceeded",
            )
        params = func.params
        if len(args) > len(params):
            raise SandboxError(
                "runtime_error",
                f"{func.name} takes {len(params)} arguments, got {len(args)}",
            )
        call_env = _Env(parent=func.closure)
        bound = call_env.vars
        for param, value in zip(params, args):
            bound[param] = value
        for key, value in kwargs.items():
            if key not in params:
                raise SandboxError(
                    "runtime_error", f"{func.name} got unexpected argument {key!r}"
                )
            if key in bound:
                raise SandboxError(
                    "runtime_error", f"{func.name} got multiple values for {key!r}"
                )
            bound[key] = value
        for param in params[len(args):]:
            if param not in bound:
                if param in func.defaults:
                    bound[param] = func.defaults[param]
                else:
                    raise SandboxError(
                        "runtime_error", f"{func.name} missing argument {param!r}"
                    )
        self.depth += 1
        try:
            if func.is_lambda:
                return self.eval_expr(func.body, call_env)
            try:
                self.exec_block(func.body, call_env)
            except _Return as ret:
                return ret.value
            return None
        finally:
            self.depth -= 1

    # -- names -----------------------------------------------------------
    def _lookup(self, name: str, env: _Env):
        try:
            return env.lookup(name)
        except KeyError:
            pass
        if name in WHITELISTED_BUILTINS:
            return _BUILTIN_VALUES[name]
        raise SandboxError("undefined_name", f"name {name!r} is not defined")

    # -- operators -------------------------------------------------------
    def _truthy(self, value) -> bool:
        return bool(value)

    def _check_int(self, value):
        if isinstance(value, int) and not isinstance(value, bool):
            if value.bit_length() > _MAX_INT_BITS:
                raise SandboxError("value_too_large", "integer grew too large")
        return value

    def _check_string(self, value: str) -> str:
        if len(value) > _MAX_STRING:
            raise SandboxError("value_too_large", "string grew too large")
        return value

    def _check_collection_size(self, size: int) -> None:
        if size > _MAX_COLLECTION:
            raise SandboxError("value_too_large", "collection grew too large")

    def _check_mutable(self, value) -> None:
        if _is_frozen(value):
            raise SandboxError(
                "forbidden_mutation", "the dataset is read-only inside the sandbox"
            )

    def _binop(self, op, left, right):
        op_type = type(op)
        if op_type is ast.Pow:
            return self._pow(left, right)
        if op_type is ast.LShift or op_type is ast.RShift:
            return self._shift(op_type, left, right)
        if op_type is ast.Mult:
            # Pre-check sequence repetition: the allocation happens
            # inside the operator, before any post-check could run.
            for seq, count in ((left, right), (right, left)):
                if isinstance(seq, (str, list, tuple)) and isinstance(count, int) \
                        and not isinstance(count, bool):
                    total = len(seq) * max(count, 0)
                    if isinstance(seq, str):
                        self._check_string_len(total)
                    else:
                        self._check_collection_size(total)
                    result = seq * count
                    return list(result) if isinstance(seq, list) else result
        if op_type is ast.Mod and isinstance(left, str):
            raise SandboxError(
                "forbidden_operator", "string % formatting is not allowed"
            )
        fn = _BINOPS.get(op_type)
        if fn is None:
            raise SandboxError(
                "forbidden_operator", f"{op_type.__name__} is not allowed"
            )
        try:
            result = fn(left, right)
        except ZeroDivisionError:
            raise SandboxError("runtime_error", "division by zero")
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandboxError("runtime_error", str(exc))
        result_type = type(result)
        if result_type is int:
            if result.bit_length() > _MAX_INT_BITS:
                raise SandboxError("value_too_large", "integer grew too large")
        elif result_type is str:
            self._check_string_len(len(result))
        elif result_type in (list, tuple, dict, set):
            self._check_collection_size(len(result))
        return result

    def _shift(self, op_type, left, right):
        if not (isinstance(left, int) and isinstance(right, int)):
            raise SandboxError("runtime_error", "shift requires integers")
        if right < 0:
            raise SandboxError("runtime_error", "negative shift count")
        if op_type is ast.LShift:
            if right > _MAX_INT_BITS:
                raise SandboxError("value_too_large", "shift count too large")
            return self._check_int(left << right)
        return left >> min(right, _MAX_INT_BITS + 1)

    def _check_string_len(self, length: int) -> None:
        if length > _MAX_STRING:
            raise SandboxError("value_too_large", "string grew too large")

    def _pow(self, left, right):
        if isinstance(left, int) and isinstance(right, int) \
                and not isinstance(left, bool) and not isinstance(right, bool):
            if right >= 0:
                estimated_bits = right * max(left.bit_length(), 1)
                if estimated_bits > _MAX_INT_BITS:
                    raise SandboxError("value_too_large", "power result too large")
                return left ** right
        try:
            result = left ** right
        except (TypeError, ValueError, OverflowError, ZeroDivisionError) as exc:
            raise SandboxError("runtime_error", str(exc))
        if isinstance(result, complex):
            raise SandboxError("runtime_error", "complex results are not allowed")
        return self._check_int(result)

    def _unary(self, op, value):
        try:
            if isinstance(op, ast.Not):
                return not self._truthy(value)
            if isinstance(op, ast.USub):
                return self._check_int(-value)
            if isinstance(op, ast.UAdd):
                return self._check_int(+value)
            if isinstance(op, ast.Invert):
                return self._check_int(~value)
        except SandboxError:
            raise
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))
        raise SandboxError("forbidden_operator", f"{type(op).__name__} is not allowed")

    def _compare(self, op, left, right) -> bool:
        # Eq/Lt/... are handled inline in _eval_compare via _CMPOPS;
        # this covers membership and identity.
        op_type = type(op)
        try:
            if op_type is ast.In:
                return self._contains(right, left)
            if op_type is ast.NotIn:
                return not self._contains(right, left)
            if op_type is ast.Is:
                return left is right
            if op_type is ast.IsNot:
                return left is not right
        except SandboxError:
            raise
        except (TypeError, ValueError) as exc:
            raise SandboxError("runtime_error", str(exc))
        raise SandboxError(
            "forbidden_operator", f"{op_type.__name__} is not allowed"
        )

    def _contains(self, container, item) -> bool:
        if isinstance(container, (list, tuple, set, dict, str, range)):
            return item in container
        raise SandboxError(
            "runtime_error", f"argument of type {type(container).__name__} is not a container"
        )

    def _eval_subscript_key(self, node, env: _Env):
        if isinstance(node, ast.Slice):
            lower = self.eval_expr(node.lower, env) if node.lower is not None else None
            upper = self.eval_expr(node.upper, env) if node.upper is not None else None
            step = self.eval_expr(node.step, env) if node.step is not None else None
            for part in (lower, upper, step):
                if part is not None and not isinstance(part, int):
                    raise SandboxError("runtime_error", "slice indices must be integers")
            if step == 0:
                raise SandboxError("runtime_error", "slice step cannot be zero")
            return slice(lower, upper, step)
        return self.eval_expr(node, env)

    def _subscript(self, container, key):
        try:
            if isinstance(container, dict):
                return container[key]
            if isinstance(container, (list, tuple, str, range)):
                result = container[key]
                if isinstance(result, list):
                    return list(result)  # slicing a frozen list yields a plain list
                return result
        except KeyError:
            raise SandboxError("runtime_error", f"key {key!r} not present")
        except (IndexError, TypeError, ValueError) as exc:
            raise SandboxError("runtime_error", str(exc))
        raise SandboxError(
            "runtime_error", f"{type(container).__name__} value is not subscriptable"
        )

    def _subscript_assign(self, container, key, value) -> None:
        self._check_mutable(container)
        try:
            if isinstance(container, dict):
                container[key] = value
                self._check_collection_size(len(container))
                return
            if isinstance(container, list):
                if isinstance(key, slice):
                    items = self._materialize(value)
                    container[key] = items
                    self._check_collection_size(len(container))
                    return
                container[key] = value
                return
        except SandboxError:
            raise
        except (IndexError, TypeError, ValueError) as exc:
            raise SandboxError("runtime_error", str(exc))
        raise SandboxError(
            "runtime_error", f"{type(container).__name__} value does not support item assignment"
        )

    # -- iteration -------------------------------------------------------
    def _iterate(self, value):
        """Return an iterator over a sandbox value (snapshot for dict/set)."""
        if isinstance(value, (list, tuple, str, range)):
            return iter(value)
        if isinstance(value, dict):
            return iter(list(value.keys()))
        if isinstance(value, set):
            return iter(list(value))
        raise SandboxError(
            "runtime_error", f"{type(value).__name__} value is not iterable"
        )

    def _materialize(self, value, borrow: bool = False) -> list:
        """Materialize an iterable as a list, charging steps per item.

        With ``borrow=True`` a list is returned as-is (no copy) for
        read-only consumers such as sum/min/max/sorted.
        """
        if borrow and type(value) is list:
            items = value
        elif isinstance(value, range):
            if len(value) > _MAX_COLLECTION:
                raise SandboxError("value_too_large", "range too large to materialize")
            items = list(value)
        elif isinstance(value, dict):
            items = list(value.keys())
        elif isinstance(value, (list, tuple, set, str)):
            items = list(value)
        else:
            raise SandboxError(
                "runtime_error", f"{type(value).__name__} value is not iterable"
            )
        self._check_collection_size(len(items))
        self.tick(len(items))
        return items

    # -- methods ---------------------------------------------------------
    def _call_method(self, receiver, attr: str, args: list, kwargs: dict):
        if kwargs:
            raise SandboxError("runtime_error", f"method {attr} takes no keyword arguments")
        if attr == "get" and isinstance(receiver, dict):
            if not 1 <= len(args) <= 2:
                raise SandboxError("runtime_error", "get() takes 1 or 2 arguments")
            try:
                return receiver.get(args[0], args[1] if len(args) == 2 else None)
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        if attr == "append" and isinstance(receiver, list):
            self._check_mutable(receiver)
            if len(args) != 1:
                raise SandboxError("runtime_error", "append() takes 1 argument")
            self._check_collection_size(len(receiver) + 1)
            receiver.append(args[0])
            return None
        try:
            if isinstance(receiver, dict) and attr in _DICT_METHODS:
                if args:
                    raise SandboxError("runtime_error", f"{attr}() takes no arguments")
                if attr == "keys":
                    return list(receiver.keys())
                if attr == "values":
                    return list(receiver.values())
                return list(receiver.items())
            if isinstance(receiver, str) and attr in _STR_METHODS:
                # attr is whitelisted above; receiver is a plain str.
                result = getattr(receiver, attr)(*args)
                if isinstance(result, str):
                    return self._check_string(result)
                if isinstance(result, list):
                    self._check_collection_size(len(result))
                return result
        except SandboxError:
            raise
        except (TypeError, ValueError) as exc:
            raise SandboxError("runtime_error", str(exc))
        raise SandboxError(
            "forbidden_attribute",
            f"method {attr!r} is not available on {type(receiver).__name__}",
        )

    def _call_builtin(self, name: str, args: list, kwargs: dict):
        # name comes from a _Builtin singleton, created only for
        # WHITELISTED_BUILTINS, so this dispatch cannot reach other methods.
        handler = getattr(self, f"_builtin_{name}", None)
        if handler is None:  # pragma: no cover - whitelist and handlers match
            raise SandboxError("undefined_name", f"builtin {name!r} is not available")
        return handler(args, kwargs)

    def _no_kwargs(self, name: str, kwargs: dict) -> None:
        if kwargs:
            raise SandboxError(
                "runtime_error", f"{name}() got unexpected keyword {next(iter(kwargs))!r}"
            )

    def _arity(self, name: str, args: list, low: int, high: int) -> None:
        if not low <= len(args) <= high:
            raise SandboxError(
                "runtime_error", f"{name}() takes {low}-{high} arguments, got {len(args)}"
            )

    def _key_function(self, kwargs: dict):
        key = kwargs.pop("key", None)
        if key is not None and not isinstance(key, (_UserFunction, _Builtin)):
            raise SandboxError(
                "runtime_error",
                "key must be a function defined in the sandbox or a whitelisted builtin",
            )
        return key

    def _apply_key(self, key, items: list) -> list:
        if key is None:
            return items
        if type(key) is _Builtin:
            return [self._call_builtin(key.name, [item], _EMPTY_KWARGS)
                    for item in items]
        return [self._call_user(key, (item,), _EMPTY_KWARGS) for item in items]

    def _builtin_len(self, args, kwargs):
        self._no_kwargs("len", kwargs)
        self._arity("len", args, 1, 1)
        value = args[0]
        if isinstance(value, (str, list, tuple, dict, set, range)):
            return len(value)
        raise SandboxError("runtime_error", f"{type(value).__name__} has no len()")

    def _builtin_sum(self, args, kwargs):
        self._no_kwargs("sum", kwargs)
        self._arity("sum", args, 1, 2)
        items = self._materialize(args[0], borrow=True)
        start = args[1] if len(args) == 2 else 0
        try:
            result = sum(items, start)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandboxError("runtime_error", str(exc))
        if type(result) is int:
            return self._check_int(result)
        if isinstance(result, (list, tuple, str)):
            if isinstance(result, str):
                self._check_string_len(len(result))
            else:
                self._check_collection_size(len(result))
        return result

    def _min_max(self, name, args, kwargs):
        key = self._key_function(kwargs)
        default_marker = object()
        default = kwargs.pop("default", default_marker)
        self._no_kwargs(name, kwargs)
        if not args:
            raise SandboxError("runtime_error", f"{name}() needs at least 1 argument")
        items = self._materialize(args[0], borrow=True) if len(args) == 1 else list(args)
        if not items:
            if default is not default_marker:
                return default
            raise SandboxError("runtime_error", f"{name}() of empty sequence")
        if key is None:
            try:
                return min(items) if name == "min" else max(items)
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        keys = self._apply_key(key, items)
        best = 0
        try:
            for i in range(1, len(items)):
                if name == "min":
                    if keys[i] < keys[best]:
                        best = i
                elif keys[i] > keys[best]:
                    best = i
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))
        return items[best]

    def _builtin_min(self, args, kwargs):
        return self._min_max("min", args, kwargs)

    def _builtin_max(self, args, kwargs):
        return self._min_max("max", args, kwargs)

    def _builtin_sorted(self, args, kwargs):
        key = self._key_function(kwargs)
        reverse = kwargs.pop("reverse", False)
        self._no_kwargs("sorted", kwargs)
        self._arity("sorted", args, 1, 1)
        items = self._materialize(args[0], borrow=True)
        if key is None:
            try:
                return sorted(items, reverse=bool(reverse))
            except TypeError as exc:
                raise SandboxError("runtime_error", str(exc))
        keys = self._apply_key(key, items)
        paired = list(zip(keys, items))
        try:
            paired.sort(key=itemgetter(0), reverse=bool(reverse))
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))
        return [entry[1] for entry in paired]

    def _builtin_abs(self, args, kwargs):
        self._no_kwargs("abs", kwargs)
        self._arity("abs", args, 1, 1)
        try:
            return self._check_int(abs(args[0]))
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))

    def _builtin_round(self, args, kwargs):
        self._no_kwargs("round", kwargs)
        self._arity("round", args, 1, 2)
        if len(args) == 2:
            ndigits = args[1]
            if not isinstance(ndigits, int) or isinstance(ndigits, bool) \
                    or abs(ndigits) > 1000:
                raise SandboxError("runtime_error", "round() ndigits out of range")
        try:
            return self._check_int(round(*args))
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandboxError("runtime_error", str(exc))

    def _builtin_int(self, args, kwargs):
        base = kwargs.pop("base", None)
        self._no_kwargs("int", kwargs)
        self._arity("int", args, 0, 2)
        if len(args) == 2:
            if base is not None:
                raise SandboxError("runtime_error", "int() got multiple values for base")
            base = args[1]
        if not args:
            return 0
        value = args[0]
        if isinstance(value, str) and len(value) > 4096:
            raise SandboxError("value_too_large", "string too long for int()")
        try:
            if base is not None:
                if not isinstance(value, str):
                    raise SandboxError("runtime_error", "int() with base needs a string")
                result = int(value, base)
            elif isinstance(value, float) and not math.isfinite(value):
                raise SandboxError("runtime_error", "cannot convert non-finite float to int")
            else:
                result = int(value)
        except SandboxError:
            raise
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandboxError("runtime_error", str(exc))
        return self._check_int(result)

    def _builtin_float(self, args, kwargs):
        self._no_kwargs("float", kwargs)
        self._arity("float", args, 0, 1)
        if not args:
            return 0.0
        value = args[0]
        if isinstance(value, str) and len(value) > 4096:
            raise SandboxError("value_too_large", "string too long for float()")
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise SandboxError("runtime_error", str(exc))

    def _builtin_str(self, args, kwargs):
        self._no_kwargs("str", kwargs)
        self._arity("str", args, 0, 1)
        if not args:
            return ""
        value = args[0]
        if isinstance(value, (list, tuple, dict, set)):
            value = _to_plain(value, allow_sets=True)
        return self._check_string(str(value))

    def _builtin_bool(self, args, kwargs):
        self._no_kwargs("bool", kwargs)
        self._arity("bool", args, 0, 1)
        return bool(args[0]) if args else False

    def _builtin_list(self, args, kwargs):
        self._no_kwargs("list", kwargs)
        self._arity("list", args, 0, 1)
        if not args:
            return []
        return self._materialize(args[0])

    def _builtin_tuple(self, args, kwargs):
        self._no_kwargs("tuple", kwargs)
        self._arity("tuple", args, 0, 1)
        if not args:
            return ()
        return tuple(self._materialize(args[0]))

    def _builtin_set(self, args, kwargs):
        self._no_kwargs("set", kwargs)
        self._arity("set", args, 0, 1)
        if not args:
            return set()
        try:
            return set(self._materialize(args[0]))
        except TypeError as exc:
            raise SandboxError("runtime_error", str(exc))

    def _builtin_dict(self, args, kwargs):
        self._arity("dict", args, 0, 1)
        result = {}
        if args:
            source = args[0]
            if isinstance(source, dict):
                result.update(source)
            else:
                for pair in self._materialize(source):
                    items = self._materialize(pair)
                    if len(items) != 2:
                        raise SandboxError(
                            "runtime_error", "dict() entries must be key/value pairs"
                        )
                    try:
                        result[items[0]] = items[1]
                    except TypeError as exc:
                        raise SandboxError("runtime_error", str(exc))
        result.update(kwargs)
        self._check_collection_size(len(result))
        return result

    def _builtin_range(self, args, kwargs):
        self._no_kwargs("range", kwargs)
        self._arity("range", args, 1, 3)
        for arg in args:
            if not isinstance(arg, int) or isinstance(arg, bool):
                raise SandboxError("runtime_error", "range() arguments must be integers")
        try:
            result = range(*args)
        except ValueError as exc:
            raise SandboxError("runtime_error", str(exc))
        if len(result) > _MAX_RANGE:
            raise SandboxError("value_too_large", "range too large")
        return result

    def _builtin_enumerate(self, args, kwargs):
        start = kwargs.pop("start", 0)
        self._no_kwargs("enumerate", kwargs)
        self._arity("enumerate", args, 1, 2)
        if len(args) == 2:
            start = args[1]
        if not isinstance(start, int) or isinstance(start, bool):
            raise SandboxError("runtime_error", "enumerate() start must be an integer")
        items = self._materialize(args[0])
        return [(start + i, item) for i, item in enumerate(items)]

    def _builtin_zip(self, args, kwargs):
        self._no_kwargs("zip", kwargs)
        if not args:
            return []
        columns = [self._materialize(arg) for arg in args]
        length = min(len(column) for column in columns)
        return [tuple(column[i] for column in columns) for i in range(length)]


# Expression handlers defined after _EXPR_HANDLERS in the class body.
_Interpreter._EXPR_HANDLERS[ast.Call] = _Interpreter._eval_call
_Interpreter._EXPR_HANDLERS[ast.ListComp] = _Interpreter._eval_comprehension
_Interpreter._EXPR_HANDLERS[ast.SetComp] = _Interpreter._eval_comprehension
_Interpreter._EXPR_HANDLERS[ast.DictComp] = _Interpreter._eval_comprehension
_Interpreter._EXPR_HANDLERS[ast.GeneratorExp] = _Interpreter._eval_comprehension


# --------------------------------------------------------------------------
# Result conversion
# --------------------------------------------------------------------------

def _to_plain(value, allow_sets: bool = False, _depth: int = 0, _seen=None):
    """Convert a sandbox value to a plain JSON-compatible value.

    Tuples/sets become lists (sets sorted by repr for determinism),
    frozen containers become plain ones, int dict keys become strings
    (JSON semantics). Functions, builtins, ranges, cycles, non-finite
    floats and other key types are rejected.
    """
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        if value.bit_length() > _MAX_INT_BITS:
            raise SandboxError("value_too_large", "integer too large for a result")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SandboxError("invalid_result", "result contains a non-finite float")
        return value
    if _depth > _MAX_RESULT_DEPTH:
        raise SandboxError("invalid_result", "result nested too deeply")
    if isinstance(value, dict):
        seen = _seen if _seen is not None else set()
        if id(value) in seen:
            raise SandboxError("invalid_result", "result contains a cycle")
        seen.add(id(value))
        try:
            out = {}
            for key, item in value.items():
                if isinstance(key, str):
                    plain_key = key
                elif isinstance(key, int) and not isinstance(key, bool):
                    plain_key = str(key)
                else:
                    raise SandboxError(
                        "invalid_result",
                        f"dict key of type {type(key).__name__} is not JSON-compatible",
                    )
                if plain_key in out:
                    raise SandboxError(
                        "invalid_result",
                        f"dict key {plain_key!r} duplicates another key after JSON conversion",
                    )
                out[plain_key] = _to_plain(item, allow_sets, _depth + 1, seen)
            return out
        finally:
            seen.discard(id(value))
    if isinstance(value, (list, tuple)):
        seen = _seen if _seen is not None else set()
        if id(value) in seen:
            raise SandboxError("invalid_result", "result contains a cycle")
        seen.add(id(value))
        try:
            return [_to_plain(item, allow_sets, _depth + 1, seen) for item in value]
        finally:
            seen.discard(id(value))
    if isinstance(value, set):
        items = [_to_plain(item, allow_sets, _depth + 1, _seen) for item in value]
        items.sort(key=repr)
        return items
    raise SandboxError(
        "invalid_result",
        f"result of type {type(value).__name__} is not JSON-compatible",
    )


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def run_function(source: str, rows, args: Optional[dict] = None,
                 limits: Optional[Limits] = None) -> SandboxResult:
    """Run one teleported function against ``rows``.

    ``source`` must be a single function definition whose first
    parameter receives ``rows``; remaining parameters are bound by name
    from ``args`` (JSON values). Returns the plain JSON-compatible
    result plus execution stats. Raises :class:`SandboxError` for any
    rejection or runtime failure.
    """
    limits = limits or Limits()
    args = dict(args or {})
    if not isinstance(source, str):
        raise SandboxError("invalid_source", "source must be a string")
    if len(source.encode("utf-8")) > limits.source_bytes:
        raise SandboxError(
            "source_too_large", f"source exceeds {limits.source_bytes} bytes"
        )
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise SandboxError("syntax_error", f"{exc.msg} (line {exc.lineno})")
    except (ValueError, MemoryError, RecursionError) as exc:
        raise SandboxError("syntax_error", str(exc))
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise SandboxError(
            "invalid_function",
            "source must be a single function definition, e.g. def f(rows): ...",
        )
    _validate(tree)
    func_node = tree.body[0]
    params = _params_of(func_node)
    if not params:
        raise SandboxError(
            "invalid_function", "function must take rows as its first parameter"
        )
    # Args must be plain JSON values; copy them so the function cannot
    # mutate the caller's structures.
    plain_args = {}
    for key, value in args.items():
        if not isinstance(key, str) or _is_dunder(key):
            raise SandboxError("invalid_args", f"invalid argument name {key!r}")
        plain_args[key] = _to_plain(value)

    interp = _Interpreter(limits)
    try:
        root_env = _Env()
        func = interp._make_function(func_node, root_env, is_lambda=False)
        # Bind the function's own name so it can call itself recursively.
        root_env.vars[func_node.name] = func
        call_args = {params[0]: rows}
        for key, value in plain_args.items():
            if key == params[0] or key not in params:
                raise SandboxError(
                    "unknown_arg", f"function has no parameter {key!r} for this argument"
                )
            call_args[key] = value
        # Bind by name through the normal call path: rows positional,
        # the rest as keywords so defaults apply.
        rest = {k: v for k, v in call_args.items() if k != params[0]}
        value = interp._call_user(func, [rows], rest)
    except SandboxError:
        raise
    except (_Break, _Continue):
        raise SandboxError("forbidden_syntax", "break/continue outside a loop")
    except RecursionError:
        raise SandboxError("recursion_depth_exceeded", "interpreter recursion limit hit")
    except MemoryError:
        raise SandboxError("value_too_large", "out of memory in sandbox")
    except Exception as exc:  # defensive: never leak host exceptions
        raise SandboxError("runtime_error", f"{type(exc).__name__}: {exc}")

    plain = _to_plain(value)
    encoded = json.dumps(plain, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > limits.result_bytes:
        raise SandboxError(
            "result_too_large",
            f"result is {len(encoded)} JSON bytes, limit is {limits.result_bytes}",
        )
    duration_ms = (time.monotonic() - interp.started) * 1000.0
    return SandboxResult(value=plain, steps=interp.steps, duration_ms=duration_ms)
