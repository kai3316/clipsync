"""Hold the HTTP route inventory and wire shapes to their implementation."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_CONTRACT = _ROOT / "contracts" / "http-v1.json"
_ROUTES = _ROOT / "internal" / "web" / "routes.py"
_SERVER = _ROOT / "internal" / "web" / "server.py"
_MOBILE = _ROOT / "internal" / "web" / "static" / "mobile.html"
_API_DIR = _ROOT / "internal" / "web" / "api"
_SERVER_OWNED = {
    ("GET", "/api/download"),
    ("GET", "/api/chat/download"),
    ("POST", "/api/upload"),
}
_BODY_UTILITIES = {"_body", "_body_dict", "_json_body", "_parse_multipart"}
# `_bounded_field` is the favourites API's length-checked string reader; it
# reads one named field out of the decoded body exactly like `_string` does,
# so the contract extraction has to treat it as a field utility too.
_FIELD_UTILITIES = {"_str_field", "_string", "_bounded_field"}
_QUERY_UTILITIES = {"_query_param"}
_NO_BODY_HELPERS = (
    _BODY_UTILITIES
    | _FIELD_UTILITIES
    | _QUERY_UTILITIES
    | {
        "_json_response",
        "loads",
        "dumps",
        "isinstance",
    }
)


@dataclass
class Facts:
    query: set[str] = field(default_factory=set)
    body: set[str] = field(default_factory=set)
    headers: set[str] = field(default_factory=set)
    response: set[str] = field(default_factory=set)
    dynamic_body: bool = False
    dynamic_query: bool = False
    dynamic_response: bool = False
    stream: bool = False
    no_content: bool = False

    def merge_request(self, other: Facts) -> None:
        self.query.update(other.query)
        self.body.update(other.body)
        self.headers.update(other.headers)
        self.dynamic_query |= other.dynamic_query
        self.dynamic_body |= other.dynamic_body

    def merge_response(self, other: Facts) -> None:
        self.response.update(other.response)
        self.dynamic_response |= other.dynamic_response
        self.stream |= other.stream
        self.no_content |= other.no_content

    def as_contract(self) -> dict:
        result = {
            "query": sorted(self.query),
            "body": sorted(self.body),
            "response": sorted(self.response),
        }
        if self.headers:
            result["headers"] = sorted(self.headers)
        if self.dynamic_body:
            result["dynamic_body"] = True
        if self.dynamic_query:
            result["dynamic_query"] = True
        if self.dynamic_response:
            result["dynamic_response"] = True
        if self.stream:
            result["stream"] = True
        if self.no_content:
            result["no_content"] = True
        return result


class Module:
    def __init__(self, name: str, path: Path):
        self.name = name
        self.path = path
        self.tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        self.functions = {
            node.name: node
            for node in self.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.functions.setdefault(method.name, method)
        self.imports: dict[str, tuple[str, str | None]] = {}
        for node in self.tree.body:
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if not node.module.startswith("internal.web.api"):
                continue
            module_name = node.module
            if module_name == "internal.web.api":
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    imported_name = module_name + f".{alias.name}"
                    self.imports[alias.asname or alias.name] = (imported_name, None)
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                self.imports[local] = (
                    module_name,
                    None if alias.name == "*" else alias.name,
                )


def _modules() -> dict[str, Module]:
    paths = [_ROUTES, _SERVER, *sorted(_API_DIR.glob("*.py"))]
    result = {}
    for path in paths:
        relative = path.relative_to(_ROOT).with_suffix("")
        name = ".".join(relative.parts)
        result[name] = Module(name, path)
    return result


def _strings(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        values: set[str] = set()
        for element in node.elts:
            if not isinstance(element, ast.Constant) or not isinstance(element.value, str):
                raise AssertionError(f"non-literal route in {ast.dump(node)}")
            values.add(element.value)
        return values
    raise AssertionError(f"dynamic route condition cannot be checked: {ast.dump(node)}")


def _route_test(test: ast.AST) -> tuple[set[str], set[str]]:
    if isinstance(test, ast.BoolOp):
        methods: set[str] = set()
        paths: set[str] = set()
        children = [_route_test(value) for value in test.values]
        for child_methods, child_paths in children:
            methods.update(child_methods)
            paths.update(child_paths)
        if (
            isinstance(test.op, ast.Or)
            and len(methods) > 1
            and len(paths) > 1
            and any(child_methods and child_paths for child_methods, child_paths in children)
        ):
            raise AssertionError(f"ambiguous HTTP route condition: {ast.unparse(test)}")
        return methods, paths
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return set(), set()
    if not isinstance(test.left, ast.Name) or test.left.id not in {"method", "path"}:
        return set(), set()
    operator = test.ops[0]
    if not isinstance(operator, (ast.Eq, ast.In)):
        raise AssertionError(f"unsupported route comparison: {ast.dump(test)}")
    values = _strings(test.comparators[0])
    return (values, set()) if test.left.id == "method" else (set(), values)


def _route_branches(module: Module, function: str, initial_method: str | None = None):
    found: list[tuple[str, str, list[ast.stmt]]] = []

    def walk(statements: list[ast.stmt], method: str | None) -> None:
        for statement in statements:
            if isinstance(statement, ast.If):
                methods, paths = _route_test(statement.test)
                prefix_guard = (
                    isinstance(statement.test, ast.Call)
                    and isinstance(statement.test.func, ast.Attribute)
                    and statement.test.func.attr == "startswith"
                    and _root_name(statement.test.func.value) == "path"
                )
                if not methods and not paths and not prefix_guard:
                    if _uses_name(statement.test, {"method", "path"}):
                        raise AssertionError(
                            f"uncheckable HTTP route condition: {ast.unparse(statement.test)}"
                        )
                branch_methods = methods or ({method} if method else set())
                if paths:
                    for branch_method in branch_methods:
                        for path in paths:
                            if path.startswith("/api/"):
                                found.append((branch_method, path, statement.body))
                else:
                    for branch_method in branch_methods:
                        walk(statement.body, branch_method)
                walk(statement.orelse, method)
                continue
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(statement, ast.Match) and _uses_name(statement, {"method", "path"}):
                raise AssertionError("match-based HTTP routing is not statically checkable")
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.stmt):
                    walk([child], method)
                elif isinstance(child, ast.ExceptHandler):
                    walk(child.body, method)
                elif isinstance(child, ast.match_case):
                    walk(child.body, method)

    walk(module.functions[function].body, initial_method)
    return found


def _target(function: ast.AST) -> str | None:
    if isinstance(function, ast.Name):
        return function.id
    if isinstance(function, ast.Attribute):
        return function.attr
    return None


def _root_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.BoolOp) and node.values:
        return _root_name(node.values[0])
    return None


def _uses_name(node: ast.AST, names: set[str]) -> bool:
    return any(isinstance(child, ast.Name) and child.id in names for child in ast.walk(node))


def _is_body_parse(node: ast.AST, body_vars: set[str]) -> bool:
    if isinstance(node, ast.IfExp):
        return _is_body_parse(node.body, body_vars) or _is_body_parse(node.orelse, body_vars)
    if not isinstance(node, ast.Call):
        return False
    name = _target(node.func)
    if name in _BODY_UTILITIES:
        return bool(node.args) and _uses_name(node.args[0], body_vars)
    return name == "loads" and _uses_name(node, body_vars)


def _assigned_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in node.elts:
            names.update(_assigned_names(element))
        return names
    return set()


def _expr_inputs(
    expression: ast.AST, body_vars: set[str], query_vars: set[str]
) -> tuple[set[str], set[str]]:
    if isinstance(expression, ast.Name):
        return (
            {expression.id} if expression.id in body_vars else set(),
            {expression.id} if expression.id in query_vars else set(),
        )
    if isinstance(expression, ast.IfExp):
        body = _expr_inputs(expression.body, body_vars, query_vars)
        other = _expr_inputs(expression.orelse, body_vars, query_vars)
        return body[0] | other[0], body[1] | other[1]
    if isinstance(expression, ast.BoolOp):
        body: set[str] = set()
        query: set[str] = set()
        for value in expression.values:
            child_body, child_query = _expr_inputs(value, body_vars, query_vars)
            body.update(child_body)
            query.update(child_query)
        return body, query
    if _is_body_parse(expression, body_vars):
        return {"<body>"}, set()
    return set(), set()


def _input_variables(
    statements: list[ast.stmt], initial_body: set[str], initial_query: set[str]
) -> tuple[set[str], set[str]]:
    body_vars = set(initial_body)
    query_vars = set(initial_query)
    assignments = [
        node
        for node in ast.walk(ast.Module(body=statements, type_ignores=[]))
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
    ]
    changed = True
    while changed:
        changed = False
        for node in assignments:
            value = node.value
            if isinstance(value, ast.Tuple) and any(
                isinstance(target, (ast.Tuple, ast.List))
                for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            ):
                continue
            child_body, child_query = _expr_inputs(value, body_vars, query_vars)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names = _assigned_names(target)
                if not names <= body_vars and child_body:
                    body_vars.update(names)
                    changed = True
                if not names <= query_vars and child_query:
                    query_vars.update(names)
                    changed = True
    body_vars.discard("<body>")
    query_vars.discard("<query>")
    return body_vars, query_vars


def _assignments(statements: list[ast.stmt]) -> dict[str, list[ast.AST]]:
    result: dict[str, list[ast.AST]] = {}
    for node in ast.walk(ast.Module(body=statements, type_ignores=[])):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if isinstance(value, ast.Tuple) and any(
            isinstance(target, (ast.Tuple, ast.List)) for target in targets
        ):
            for target in targets:
                if isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == len(
                    value.elts
                ):
                    for name_node, item in zip(target.elts, value.elts):
                        if isinstance(name_node, ast.Name):
                            result.setdefault(name_node.id, []).append(item)
        else:
            for target in targets:
                for name in _assigned_names(target):
                    result.setdefault(name, []).append(value)
    return result


def _resolve_call(module: Module, call: ast.Call, modules: dict[str, Module]):
    if isinstance(call.func, ast.Name):
        name = call.func.id
        if name in module.functions:
            return module, name
        imported = module.imports.get(name)
        if imported and imported[1] and imported[0] in modules:
            return modules[imported[0]], imported[1]
        return None
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        imported = module.imports.get(call.func.value.id)
        if imported and imported[1] is None and imported[0] in modules:
            target_module = modules[imported[0]]
            if call.func.attr in target_module.functions:
                return target_module, call.func.attr
    return None


def _function_args(function: ast.FunctionDef) -> list[str]:
    return [argument.arg for argument in function.args.posonlyargs + function.args.args]


def _map_helper_inputs(
    module: Module,
    call: ast.Call,
    modules: dict[str, Module],
    body_vars: set[str],
    query_vars: set[str],
):
    resolved = _resolve_call(module, call, modules)
    if resolved is None:
        return None
    target_module, name = resolved
    function = target_module.functions[name]
    arguments = _function_args(function)
    helper_body: set[str] = set()
    helper_query: set[str] = set()
    for index, argument in enumerate(call.args):
        if index >= len(arguments):
            break
        if _root_name(argument) in body_vars or _is_body_parse(argument, body_vars):
            helper_body.add(arguments[index])
        if _root_name(argument) in query_vars:
            helper_query.add(arguments[index])
    for keyword in call.keywords:
        if keyword.arg in arguments:
            if _root_name(keyword.value) in body_vars or _is_body_parse(keyword.value, body_vars):
                helper_body.add(keyword.arg)
            if _root_name(keyword.value) in query_vars:
                helper_query.add(keyword.arg)
    return target_module, name, helper_body, helper_query


def _stored_keys(statements: list[ast.stmt], name: str) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(ast.Module(body=statements, type_ignores=[])):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == name
                and isinstance(target.slice, ast.Constant)
                and isinstance(target.slice.value, str)
            ):
                keys.add(target.slice.value)
    return keys


def _response_expr(
    module: Module,
    expression: ast.AST,
    statements: list[ast.stmt],
    modules: dict[str, Module],
    stack: tuple[tuple[str, str], ...],
) -> Facts:
    facts = Facts()
    if isinstance(expression, ast.Tuple):
        if not expression.elts:
            return facts
        return _response_expr(module, expression.elts[0], statements, modules, stack)
    if isinstance(expression, (ast.IfExp, ast.BoolOp)):
        values = (
            [expression.body, expression.orelse]
            if isinstance(expression, ast.IfExp)
            else expression.values
        )
        for value in values:
            facts.merge_response(_response_expr(module, value, statements, modules, stack))
        return facts
    if isinstance(expression, ast.Dict):
        facts.response.update(
            key.value
            for key in expression.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        )
        return facts
    if isinstance(expression, ast.Name):
        for value in _assignments(statements).get(expression.id, []):
            facts.merge_response(_response_expr(module, value, statements, modules, stack))
        facts.response.update(_stored_keys(statements, expression.id))
        return facts
    if isinstance(expression, ast.Call):
        name = _target(expression.func)
        if name in {"_json_response", "_send_json"} and expression.args:
            return _response_expr(module, expression.args[0], statements, modules, stack)
        mapped = _map_helper_inputs(module, expression, modules, set(), set())
        if mapped is not None:
            target_module, function, _, _ = mapped
            key = (target_module.name, function)
            if key not in stack:
                facts.merge_response(
                    _analyze_function(target_module, function, modules, stack=stack)
                )
            return facts
        facts.dynamic_response = True
        return facts
    if isinstance(expression, ast.Constant) and expression.value is None:
        return facts
    facts.dynamic_response = True
    return facts


def _analyze_function(
    module: Module,
    name: str,
    modules: dict[str, Module],
    *,
    body_vars: set[str] | None = None,
    query_vars: set[str] | None = None,
    stack: tuple[tuple[str, str], ...] = (),
) -> Facts:
    key = (module.name, name)
    if key in stack:
        return Facts()
    function = module.functions[name]
    arguments = _function_args(function)
    body_vars = set(body_vars or ())
    query_vars = set(query_vars or ())
    if "body" in arguments:
        body_vars.add("body")
    if "query_params" in arguments:
        query_vars.add("query_params")
    facts = _analyze_nodes(
        module,
        function.body,
        modules,
        body_vars=body_vars,
        query_vars=query_vars,
        stack=(*stack, key),
    )
    if name == "_require_fields":
        facts.dynamic_body = False
    return facts


def _analyze_nodes(
    module: Module,
    statements: list[ast.stmt],
    modules: dict[str, Module],
    *,
    body_vars: set[str] | None = None,
    query_vars: set[str] | None = None,
    stack: tuple[tuple[str, str], ...] = (),
) -> Facts:
    facts = Facts()
    body_vars, query_vars = _input_variables(
        statements,
        set(body_vars) if body_vars is not None else {"body"},
        set(query_vars) if query_vars is not None else {"query_params"},
    )
    nodes = list(ast.walk(ast.Module(body=statements, type_ignores=[])))

    for node in nodes:
        if isinstance(node, ast.Call):
            name = _target(node.func)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "headers"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                facts.headers.add(node.args[0].value)
            if name == "send_response" and node.args:
                if isinstance(node.args[0], ast.Constant) and node.args[0].value == 204:
                    facts.no_content = True
            if (
                name == "send_header"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "Content-Length"
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "0"
            ):
                facts.no_content = True
            if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                key = node.args[0]
                owner = node.func.value
                owner_name = _root_name(owner)
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if owner_name in body_vars or _is_body_parse(owner, body_vars):
                        facts.body.add(key.value)
                    elif owner_name in query_vars:
                        facts.query.add(key.value)
                elif owner_name in body_vars:
                    facts.dynamic_body = True
                elif owner_name in query_vars:
                    facts.dynamic_query = True
            if name in _FIELD_UTILITIES and len(node.args) >= 2:
                if _root_name(node.args[0]) in body_vars and isinstance(node.args[1], ast.Constant):
                    if isinstance(node.args[1].value, str):
                        facts.body.add(node.args[1].value)
            if name == "_require_fields" and node.args and _root_name(node.args[0]) in body_vars:
                for argument in node.args[1:]:
                    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                        facts.body.add(argument.value)
            if name == "_query_param" and len(node.args) >= 2:
                if _root_name(node.args[0]) in query_vars and isinstance(
                    node.args[1], ast.Constant
                ):
                    if isinstance(node.args[1].value, str):
                        facts.query.add(node.args[1].value)
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"items", "keys"}:
                if _root_name(node.func.value) in body_vars:
                    facts.dynamic_body = True
            if name not in _NO_BODY_HELPERS:
                mapped = _map_helper_inputs(module, node, modules, body_vars, query_vars)
                if mapped is not None:
                    target_module, function, helper_body, helper_query = mapped
                    if helper_body or helper_query:
                        helper = _analyze_function(
                            target_module,
                            function,
                            modules,
                            body_vars=helper_body,
                            query_vars=helper_query,
                            stack=stack,
                        )
                        facts.merge_request(helper)
                elif any(
                    _root_name(argument) in body_vars or _is_body_parse(argument, body_vars)
                    for argument in [*node.args, *(keyword.value for keyword in node.keywords)]
                ):
                    if not (
                        isinstance(node.func, ast.Attribute)
                        and _root_name(node.func.value) in body_vars
                    ):
                        if name not in {"json.dumps", "str", "len", "bool"}:
                            facts.dynamic_body = True
            if name == "_send_json" and node.args:
                facts.merge_response(
                    _response_expr(module, node.args[0], statements, modules, stack)
                )
            if name == "_send_file":
                facts.stream = True

        if isinstance(node, ast.Subscript):
            owner_name = _root_name(node.value)
            if owner_name in body_vars or owner_name in query_vars:
                if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                    if owner_name in body_vars:
                        facts.body.add(node.slice.value)
                    else:
                        facts.query.add(node.slice.value)
                elif owner_name in body_vars:
                    facts.dynamic_body = True
                else:
                    facts.dynamic_query = True
        if isinstance(node, ast.Compare):
            for operator, comparator in zip(node.ops, node.comparators):
                if not isinstance(operator, ast.In):
                    continue
                if isinstance(comparator, ast.Name) and comparator.id in body_vars:
                    if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
                        facts.body.add(node.left.value)
                    else:
                        facts.dynamic_body = True
                elif isinstance(comparator, ast.Name) and comparator.id in query_vars:
                    if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
                        facts.query.add(node.left.value)
                    else:
                        facts.dynamic_query = True

        if isinstance(node, ast.Return) and node.value is not None:
            facts.merge_response(_response_expr(module, node.value, statements, modules, stack))
    return facts


def _derive_routes() -> dict[str, Facts]:
    modules = _modules()
    routes: dict[str, Facts] = {}

    def add(method: str, path: str, facts: Facts) -> None:
        key = f"{method} {path}"
        if key in routes:
            raise AssertionError(f"duplicate HTTP route: {key}")
        routes[key] = facts

    for method, path, statements in _route_branches(modules["internal.web.routes"], "_dispatch"):
        if (method, path) in _SERVER_OWNED:
            continue
        add(method, path, _analyze_nodes(modules["internal.web.routes"], statements, modules))

    # The /api/aiconfig/* REST surface was never bound in production (every
    # route answered 503) and has been removed from routes.py, this contract
    # and the api package; the AI-config feature lives on the sidecar RPC
    # (`ai.*`), not HTTP.  Only the self-contained modules that are actually
    # dispatched remain in this extraction.
    for name in ("internetpair", "internetdelivery"):
        module = modules[f"internal.web.api.{name}"]
        for method, path, statements in _route_branches(module, "handle"):
            add(method, path, _analyze_nodes(module, statements, modules))

    server = modules["internal.web.server"]
    handlers = {name for name in server.functions if name.startswith("do_")}
    assert handlers == {
        "do_GET",
        "do_POST",
        "do_DELETE",
        "do_PATCH",
        "do_PUT",
        "do_OPTIONS",
    }, f"unaccounted HTTP method handlers: {sorted(handlers)}"
    for method, function in (
        ("GET", "do_GET"),
        ("POST", "do_POST"),
        ("DELETE", "do_DELETE"),
        ("PATCH", "do_PATCH"),
        ("PUT", "do_PUT"),
    ):
        for route_method, path, statements in _route_branches(server, function, method):
            if route_method != method:
                raise AssertionError(f"server method mismatch for {path}")
            add(method, path, _analyze_nodes(server, statements, modules))
    add(
        "OPTIONS",
        "*",
        _analyze_nodes(server, server.functions["do_OPTIONS"].body, modules),
    )
    return routes


def _mobile_calls() -> tuple[set[tuple[str, str]], set[str]]:
    text = _MOBILE.read_text(encoding="utf-8")
    literal_paths = {
        match.split("?", 1)[0].split("#", 1)[0]
        for match in re.findall(r"['\"](/api/[^'\"\s]+)", text)
    }
    exact: set[tuple[str, str]] = set()
    for helper, method in (("getJson", "GET"), ("apiUrl", "GET")):
        pattern = rf"{helper}\(\s*(['\"])(/api/[^'\"]+)\1"
        for match in re.finditer(pattern, text):
            exact.add((method, match.group(2).split("?", 1)[0]))
    pattern = (
        r"apiFetch\(([^,]+),\s*\{\s*method:\s*"
        r"(['\"])(GET|POST|DELETE|PATCH|PUT)\2"
    )
    fetch_calls = list(re.finditer(pattern, text, re.DOTALL))
    assert len(fetch_calls) == len(re.findall(r"\bapiFetch\(", text)) - 1, (
        "every mobile apiFetch call must expose its method statically"
    )
    for match in fetch_calls:
        for path in re.findall(r"['\"](/api/[^'\"]+)['\"]", match.group(1)):
            path = path.split("?", 1)[0]
            if not path.endswith("/"):
                exact.add((match.group(3), path))
    xhr_pattern = (
        r"\.open\(\s*(['\"])(GET|POST|PUT|PATCH|DELETE)\1\s*,\s*"
        r"HOST\s*\+\s*(['\"])(/api/[^'\"]+)\3"
    )
    for match in re.finditer(xhr_pattern, text):
        exact.add((match.group(2), match.group(4).split("?", 1)[0]))

    dynamic_prefixes = {
        "/api/chat/": "data-invite-action",
        "/api/chat/file/": "data-file-action",
        "/api/transfer/": "data-act",
    }
    for prefix, attribute in dynamic_prefixes.items():
        values = re.findall(rf'{re.escape(attribute)}="([^"]+)"', text)
        if not values:
            raise AssertionError(f"mobile dynamic route {prefix!r} has no enumerated actions")
        for value in values:
            path = "/api/transfer/cancel-all" if value == "cancelall" else prefix + value
            exact.add(("POST", path))
        literal_paths.discard(prefix)
    return exact, literal_paths


def _load_contract() -> dict:
    contract = json.loads(_CONTRACT.read_text(encoding="utf-8"))
    assert set(contract) == {"version", "routes"}
    assert contract["version"] == 1
    assert isinstance(contract["routes"], dict) and contract["routes"]
    allowed = {
        "query",
        "body",
        "headers",
        "response",
        "dynamic_query",
        "dynamic_body",
        "dynamic_response",
        "stream",
        "no_content",
    }
    for route, entry in contract["routes"].items():
        assert re.fullmatch(r"(GET|POST|DELETE|PATCH|PUT) /api/\S*|OPTIONS \*", route), route
        assert set(entry) <= allowed, route
        for name in ("query", "body", "response"):
            values = entry[name]
            assert isinstance(values, list) and values == sorted(set(values)), (route, name)
            assert all(isinstance(value, str) and value for value in values), (route, name)
        headers = entry.get("headers", [])
        assert isinstance(headers, list) and headers == sorted(set(headers)), route
        assert all(isinstance(value, str) and value for value in headers), route
        for name in (
            "dynamic_query",
            "dynamic_body",
            "dynamic_response",
            "stream",
            "no_content",
        ):
            assert isinstance(entry.get(name, False), bool), (route, name)
    return contract["routes"]


def test_http_contract_matches_every_route_and_wire_shape():
    expected = _load_contract()
    actual = _derive_routes()
    assert set(actual) == set(expected), (
        f"missing from contract: {sorted(set(actual) - set(expected))}; "
        f"not implemented: {sorted(set(expected) - set(actual))}"
    )
    for route, facts in actual.items():
        entry = expected[route]
        assert entry["query"] == sorted(facts.query), f"{route} query parameters changed"
        assert entry["body"] == sorted(facts.body), f"{route} body fields changed"
        assert entry.get("headers", []) == sorted(facts.headers), f"{route} headers changed"
        assert entry["response"] == sorted(facts.response), f"{route} response fields changed"
        assert entry.get("dynamic_query", False) is facts.dynamic_query, (
            f"{route} query is no longer statically checkable"
        )
        assert entry.get("dynamic_body", False) is facts.dynamic_body, (
            f"{route} body is no longer statically checkable"
        )
        assert entry.get("dynamic_response", False) is facts.dynamic_response, (
            f"{route} response is no longer statically checkable"
        )
        assert entry.get("stream", False) is facts.stream, f"{route} streaming contract changed"
        assert entry.get("no_content", False) is facts.no_content, (
            f"{route} no-content contract changed"
        )
        if not facts.dynamic_response and not facts.stream and not facts.no_content:
            assert facts.response, f"{route} has no checkable JSON response shape"


def test_mobile_http_calls_use_contracted_routes():
    routes = _load_contract()
    exact, literal_paths = _mobile_calls()
    contracted_paths = {route.split(" ", 1)[1] for route in routes}
    for method, path in exact:
        assert f"{method} {path}" in routes, f"mobile calls uncontracted route: {method} {path}"
    assert literal_paths <= contracted_paths, (
        f"mobile references uncontracted paths: {sorted(literal_paths - contracted_paths)}"
    )
