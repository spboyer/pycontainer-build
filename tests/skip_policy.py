"""Audit pytest skips without executing their conditions or test bodies."""

import ast
import re
import tokenize
from io import StringIO
from pathlib import Path

import pytest

_MARKS = {"skip", "skipif", "xfail"}
_CALLS = {"skip", "xfail", "importorskip"}
_ISSUE = re.compile(r"(?<![\w/#])#[1-9]\d*\b|https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*\b")


def _issue(reason: str) -> bool:
    return bool(_ISSUE.search(reason))


def _conditional(expression: ast.AST, *, pytest_expression: bool = False) -> bool:
    if pytest_expression and isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        try:
            expression = ast.parse(expression.value, mode="eval").body
        except SyntaxError:
            return False
    if isinstance(expression, ast.BoolOp):
        fixed = [_literal_truth(value) for value in expression.values]
        if (isinstance(expression.op, ast.And) and False in fixed) or (
            isinstance(expression.op, ast.Or) and True in fixed
        ):
            return False
        return any(_conditional(value) for value in expression.values)
    if isinstance(expression, ast.UnaryOp) and isinstance(expression.op, ast.Not):
        return _conditional(expression.operand)
    return any(isinstance(node, ast.Name) for node in ast.walk(expression))


def _literal_truth(expression: ast.AST) -> bool | None:
    try:
        return bool(ast.literal_eval(expression))
    except (ValueError, SyntaxError):
        return None


def _argument(call: ast.Call, keyword: str, position: int) -> ast.expr | None:
    return next(
        (arg.value for arg in call.keywords if arg.arg == keyword),
        call.args[position] if len(call.args) > position else None,
    )


def _reason(expression: ast.expr | None) -> str:
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return expression.value.strip()
    if isinstance(expression, ast.JoinedStr):
        parts = [
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else ""
            for part in expression.values
        ]
        if any(part.strip() for part in parts):
            return "\0".join(parts)
    return ""


def _pytest_calls(tree: ast.AST):
    modules = {"pytest"}
    imported = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "pytest")
        elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
            imported.update((alias.asname or alias.name, alias.name) for alias in node.names)
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Name):
            yield call, imported.get(func.id, "")
        elif isinstance(func, ast.Attribute):
            base = func.value
            if isinstance(base, ast.Name):
                if base.id in modules:
                    yield call, func.attr
                elif imported.get(base.id) == "mark":
                    yield call, f"mark.{func.attr}"
            elif (
                isinstance(base, ast.Attribute)
                and base.attr == "mark"
                and isinstance(base.value, ast.Name)
                and base.value.id in modules
            ):
                yield call, f"mark.{func.attr}"


def imperative_violations(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    issue_comments = {
        token.start[0]
        for token in tokenize.generate_tokens(StringIO(source).readline)
        if token.type == tokenize.COMMENT and _issue(token.string)
    }

    def guarded(node: ast.AST) -> bool:
        while node in parents:
            parent = parents[node]
            if isinstance(parent, (ast.If, ast.IfExp, ast.While)) and node is not parent.test and _conditional(parent.test):
                return True
            if isinstance(parent, ast.BoolOp) and node in parent.values[1:]:
                before = parent.values[:parent.values.index(node)]
                if _conditional(ast.BoolOp(op=parent.op, values=before)):
                    return True
            if isinstance(parent, ast.match_case) and node in parent.body:
                # A non-catch-all pattern or an explicit guard can reject a match.
                catch_all = isinstance(parent.pattern, ast.MatchAs) and parent.pattern.pattern is None
                if not catch_all or (parent.guard is not None and _conditional(parent.guard)):
                    return True
                match = parents[parent]
                if isinstance(match, ast.Match) and match.cases[0] is not parent:
                    return True
            if isinstance(parent, ast.ExceptHandler) and parent.type is not None and node is not parent.type:
                return True
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                break
            node = parent
        return False

    violations = []
    for call, name in _pytest_calls(tree):
        if name not in _CALLS:
            continue
        reason = _reason(_argument(call, "reason", 2 if name == "importorskip" else 0))
        if not reason:
            if name == "importorskip" and any(
                line in issue_comments for line in range(call.lineno - 1, (call.end_lineno or call.lineno) + 1)
            ):
                continue
            violations.append((call.lineno, f"pytest.{name} needs a nonempty reason."))
        elif name != "importorskip" and not (_issue(reason) or guarded(call)):
            violations.append((call.lineno, f"pytest.{name} needs a runtime guard or issue reference."))
    return sorted(violations)


def _constant_marks(path: Path, location: str):
    # Once pytest has loaded marks, a literal True and a platform check may
    # both be booleans. Use source to distinguish them without evaluating code.
    with tokenize.open(path) as source:
        tree = ast.parse(source.read(), filename=str(path))
    for call, name in _pytest_calls(tree):
        if name not in {"mark.skipif", "mark.xfail"}:
            continue
        reason = _reason(_argument(call, "reason", len(call.args)))
        condition = _argument(call, "condition", 0)
        conditions = [condition] if any(arg.arg == "condition" for arg in call.keywords) else call.args
        if reason and not _issue(reason) and conditions and not any(
            node is not None and _conditional(node, pytest_expression=True) for node in conditions
        ):
            yield f"{location}:{call.lineno}: {name.removeprefix('mark.')} needs a runtime condition or issue reference."


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    violations = set()
    files = {}
    for item in items:
        file, line, _ = item.location
        if item.path.suffix == ".py":
            files[item.path] = file
        location = f"{file}:{line + 1}" if line is not None else file
        for mark in item.iter_markers():
            if mark.name not in _MARKS:
                continue
            reason = mark.kwargs.get("reason", mark.args[0] if mark.name == "skip" and mark.args else None)
            if not isinstance(reason, str) or not reason.strip():
                violations.add(f"{location}: {mark.name} needs a nonempty reason.")
                continue
            conditions = [mark.kwargs["condition"]] if "condition" in mark.kwargs else mark.args
            if not _issue(reason) and (
                mark.name == "skip"
                or not any(
                    _conditional(ast.Constant(value), pytest_expression=True)
                    if isinstance(value, str)
                    else isinstance(value, bool)
                    for value in conditions
                )
            ):
                violations.add(f"{location}: {mark.name} needs a runtime condition or issue reference.")
    for path, file in files.items():
        violations.update(_constant_marks(path, file))
    if violations:
        raise pytest.UsageError("Unactionable skip/xfail reasons:\n" + "\n".join(sorted(violations)))
