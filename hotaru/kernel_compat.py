from __future__ import annotations

import ast
import re
from typing import Any, cast

from .microkernel import CONTROL, LIMIT, VERSION, check, token


def foreign(source: str) -> bool:
    return bool(re.search(r"(?m)^class\s+\w+\s*\(\s*loader\.Module\s*\)", source))


def literal(node: ast.expr) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"Expected a literal at line {node.lineno}") from exc


def dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return dotted(node.value) + "." + node.attr
    return ""


def expression(code: str) -> ast.expr:
    return ast.parse(code, mode="eval").body


class Command(ast.NodeTransformer):
    def __init__(self, msg: str) -> None:
        self.msg = msg
        self.locals: set[str] = set()
        self.state = False

    def generic_visit(self, node: ast.AST) -> ast.AST:
        if not isinstance(node, (
            ast.Expr, ast.Assign, ast.AugAssign, ast.Return, ast.If, ast.Pass, ast.Await,
            ast.Constant, ast.JoinedStr, ast.FormattedValue, ast.Subscript, ast.Slice,
            ast.Compare, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.IfExp, ast.List,
            ast.Tuple, ast.Dict, ast.operator, ast.boolop, ast.cmpop, ast.unaryop, ast.Load,
        )):
            raise ValueError(f"Unsupported command syntax: {type(node).__name__}")
        return super().generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if isinstance(node.ctx, ast.Store):
            check(node.id not in {"self", self.msg, "ctx", "invocation", "loader", "utils", "texts", "escape"}, "Reserved variable")
            self.locals.add(node.id)
        check(node.id in self.locals and not node.id.startswith("_"), f"Unknown name {node.id}")
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.expr:
        attrs = {"id": "ctx.message_id", "chat_id": "ctx.chat_id", "sender_id": "ctx.message.from_id", "out": "ctx.message.out"}
        check(isinstance(node.ctx, ast.Load) and dotted(node.value) == self.msg and node.attr in attrs, f"Unsupported attribute at line {node.lineno}")
        return expression(attrs[node.attr])

    def visit_Call(self, node: ast.Call) -> ast.expr:
        name = dotted(node.func)
        args = node.args
        check(not node.keywords, f"Unsupported keyword arguments at line {node.lineno}")
        if name in ("utils.answer", "utils.get_args_raw", "utils.get_args", "utils.get_chat_id"):
            check(args and dotted(args[0]) == self.msg, "Expected command message")
            args = args[1:]
            if name != "utils.answer":
                check(not args, "Unexpected utility argument")
                return expression({"utils.get_args_raw": "invocation.raw_args", "utils.get_args": "list(invocation.args)", "utils.get_chat_id": "ctx.chat_id"}[name])
        methods = {
            "utils.answer": "ctx.respond", self.msg + ".edit": "ctx.edit",
            self.msg + ".respond": "ctx.send", self.msg + ".reply": "ctx.send",
            "self.strings": "texts.__getitem__", "self.get": "ctx.state.get",
            "self.set": "ctx.state.set", "utils.escape_html": "escape",
        }
        if name in methods:
            if name in ("self.get", "self.set"):
                self.state = True
                check(len(args) in ((1, 2) if name == "self.get" else (2,)), name)
            else:
                check(len(args) == 1, name)
            node.func = expression(methods[name])
        elif isinstance(node.func, ast.Attribute) and node.func.attr in ("format", "split", "strip", "join", "replace", "lower", "upper", "startswith", "endswith", "isdigit", "casefold"):
            node.func.value = self.visit(node.func.value)
        else:
            check(name in ("len", "int", "str", "bool", "float", "round", "min", "max"), f"Unsupported call {name} at line {node.lineno}")
        node.args = [self.visit(arg) for arg in args]
        return node


def translate(source: str) -> str:
    check(len(source.encode()) <= LIMIT, "Compatibility source exceeds 192 KiB")
    tree = ast.parse(source)
    module: ast.ClassDef | None = None
    version = "1.0.0"
    for item in tree.body:
        if isinstance(item, ast.ImportFrom):
            check(item.module in (None, "hikka", "heroku", "telethon.tl.types") and all(
                a.name in (("Message",) if item.module == "telethon.tl.types" else ("loader", "utils")) and not a.asname for a in item.names
            ), f"Unsupported import at line {item.lineno}")
        elif isinstance(item, ast.ClassDef):
            check(module is None and [dotted(base) for base in item.bases] == ["loader.Module"] and not item.keywords, "Expected one loader.Module")
            check(all(dotted(d) == "loader.tds" for d in item.decorator_list), "Unsupported class decorator")
            module = item
        elif isinstance(item, ast.Assign) and len(item.targets) == 1 and dotted(item.targets[0]) == "__version__":
            raw = literal(item.value)
            version = token(".".join(map(str, cast(tuple[Any, ...], raw))) if isinstance(raw, tuple) else raw, VERSION)
        elif not (isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, str)):
            raise ValueError(f"Unsupported module statement at line {item.lineno}")
    if module is None:
        raise ValueError("Missing loader.Module")
    texts: dict[str, dict[str, str]] = {}
    commands: list[str] = []
    aliases: dict[str, str] = {}
    handlers: list[str] = []
    state = False
    for part in module.body:
        if isinstance(part, ast.Expr) and isinstance(part.value, ast.Constant) and isinstance(part.value.value, str):
            continue
        if isinstance(part, ast.Assign) and len(part.targets) == 1:
            key = token(dotted(part.targets[0]), r"strings(?:_[a-z]{2})?")[8:]
            table = literal(part.value)
            check(isinstance(table, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in cast(dict[object, object], table).items()), "Expected string translations")
            texts[key] = table
            continue
        if not isinstance(part, ast.AsyncFunctionDef):
            raise ValueError(f"Unsupported class member at line {part.lineno}")
        params = part.args
        check(len(params.args) == 2 and params.args[0].arg == "self" and not (params.defaults or params.kwonlyargs or params.posonlyargs or params.vararg or params.kwarg), "Expected (self, message)")
        name = token(part.name.removesuffix("cmd").lower())
        check(name not in commands and name not in CONTROL, f"Reserved or duplicate command {name}")
        declared = part.name.endswith("cmd")
        for deco in part.decorator_list:
            if dotted(deco) == "loader.owner":
                continue
            check(dotted(deco.func if isinstance(deco, ast.Call) else deco) == "loader.command", f"Unsupported decorator on {name}")
            declared = True
            if isinstance(deco, ast.Call):
                check(not deco.args, "Unsupported decorator arguments")
                for kw in deco.keywords:
                    check(kw.arg in ("alias", "aliases", "ru_doc", "en_doc"), "Unsupported command option")
                    val = literal(kw.value)
                    if kw.arg in ("alias", "aliases"):
                        for alias in cast(list[object], val) if isinstance(val, list) else [val]:
                            key = token(alias)
                            check(key not in aliases and key not in CONTROL, f"Invalid alias {key}")
                            aliases[key] = name
        check(declared, f"Unsupported handler {name}")
        commands.append(name)
        visitor = Command(params.args[1].arg)
        body = [visitor.visit(stmt) for stmt in part.body]
        state |= visitor.state
        handlers.append(f"async def command_{name}(ctx, invocation):\n    texts = dict(_strings.get('', {{}}))\n    texts.update(_strings.get(ctx.i18n.language, {{}}))")
        for stmt in body:
            code: str = getattr(ast, "unparse")(ast.fix_missing_locations(stmt))
            handlers.append("\n".join("    " + line for line in code.splitlines()))
    check(0 < len(commands) <= 64 and not set(commands).intersection(aliases), "Invalid command list")
    ident = token(module.name.removesuffix("Mod").lower())
    manifest: dict[str, Any] = {
        "id": ident, "version": version, "name": texts.get("", {}).get("name", ident),
        "commands": commands, "aliases": aliases, "capabilities": ["state"] if state else [],
        "source": {"format": "compat.loader@1", "suffix": ".py", "text": source},
    }
    return "\n".join([f"HOTARU = {manifest!r}", "from html import escape", f"_strings = {texts!r}", *handlers, ""])
