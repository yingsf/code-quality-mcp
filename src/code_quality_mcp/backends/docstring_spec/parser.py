"""Python 源码 AST Docstring 节点与词法注释提取器

解析模块、类与函数作用域的原始 Docstring、真实参数签名、直接生成器标记以及全部行注释词元。
"""

from __future__ import annotations

import ast
import io
import tokenize
from dataclasses import dataclass
from typing import TypeAlias

AstScopeNode: TypeAlias = ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class ExtractedDocstring:
    """从 AST 作用域节点提取的原始 Docstring 与关联函数签名元数据"""

    kind: str
    qualname: str
    raw_text: str
    start_line: int
    end_line: int
    is_function: bool = False
    is_generator: bool = False
    valid_param_names: frozenset[str] = frozenset()
    receiver_names: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CommentTokenInfo:
    """从 tokenize 词法流提取的单条井号注释位置与文本"""

    line: int
    col: int
    end_col: int
    text: str


@dataclass(frozen=True, slots=True)
class ParsedPythonFile:
    """单文件 AST 与词法解析聚合结果"""

    docstrings: tuple[ExtractedDocstring, ...]
    comments: tuple[CommentTokenInfo, ...]


def _has_direct_yield(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """判断函数当前作用域（不穿透内部嵌套函数或类）是否包含 yield 或 yield from"""
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return False


def _has_decorator_named(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    target_names: frozenset[str],
) -> bool:
    for dec in func_node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id in target_names:
            return True
        if isinstance(dec, ast.Attribute) and dec.attr in target_names:
            return True
    return False


def _extract_function_params(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    in_class: bool,
) -> tuple[frozenset[str], frozenset[str]]:
    """提取函数签名允许写入 Args 的参数名集合与禁止写入的接收者参数（self/cls）"""
    positional = [arg.arg for arg in (*func_node.args.posonlyargs, *func_node.args.args)]
    receivers: set[str] = set()

    is_static = _has_decorator_named(func_node, frozenset({"staticmethod"}))
    if in_class and not is_static and positional and positional[0] in {"self", "cls"}:
        receivers.add(positional[0])
        positional = positional[1:]

    valid: set[str] = set(positional)
    for kw_arg in func_node.args.kwonlyargs:
        valid.add(kw_arg.arg)
    if func_node.args.vararg is not None:
        valid.add(func_node.args.vararg.arg)
    if func_node.args.kwarg is not None:
        valid.add(func_node.args.kwarg.arg)

    return frozenset(valid), frozenset(receivers)


def _extract_docstring_expr(node: AstScopeNode) -> tuple[str, int, int] | None:
    if not node.body:
        return None
    first_stmt = node.body[0]
    if not isinstance(first_stmt, ast.Expr):
        return None
    val = first_stmt.value
    if isinstance(val, ast.Constant) and isinstance(val.value, str):
        start = first_stmt.lineno
        end = first_stmt.end_lineno or start
        return val.value, start, end
    return None


class _DocstringVisitor(ast.NodeVisitor):
    """遍历模块 AST 收集全部模块、类与函数 Docstring 元信息"""

    def __init__(self) -> None:
        self.items: list[ExtractedDocstring] = []
        self._scope_stack: list[tuple[str, bool]] = []

    def _qualname(self, name: str) -> str:
        prefix = [part for part, _ in self._scope_stack]
        return ".".join([*prefix, name]) if prefix else name

    def visit_Module(self, node: ast.Module) -> None:
        doc_info = _extract_docstring_expr(node)
        if doc_info is not None:
            raw_text, start, end = doc_info
            self.items.append(
                ExtractedDocstring(
                    kind="module",
                    qualname="<module>",
                    raw_text=raw_text,
                    start_line=start,
                    end_line=end,
                )
            )
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qname = self._qualname(node.name)
        doc_info = _extract_docstring_expr(node)
        if doc_info is not None:
            raw_text, start, end = doc_info
            self.items.append(
                ExtractedDocstring(
                    kind="class",
                    qualname=qname,
                    raw_text=raw_text,
                    start_line=start,
                    end_line=end,
                )
            )
        self._scope_stack.append((node.name, True))
        self.generic_visit(node)
        self._scope_stack.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qname = self._qualname(node.name)
        in_class = bool(self._scope_stack and self._scope_stack[-1][1])
        doc_info = _extract_docstring_expr(node)
        if doc_info is not None:
            raw_text, start, end = doc_info
            valid_params, receivers = _extract_function_params(node, in_class=in_class)
            self.items.append(
                ExtractedDocstring(
                    kind="function",
                    qualname=qname,
                    raw_text=raw_text,
                    start_line=start,
                    end_line=end,
                    is_function=True,
                    is_generator=_has_direct_yield(node),
                    valid_param_names=valid_params,
                    receiver_names=receivers,
                )
            )
        self._scope_stack.append((node.name, False))
        self.generic_visit(node)
        self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)


def parse_python_source(source_text: str) -> ParsedPythonFile | None:
    """解析单个 Python 文本，语法错误时返回 None 交由语法分析后端处理"""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return None

    visitor = _DocstringVisitor()
    visitor.visit(tree)

    comments: list[CommentTokenInfo] = []
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source_text).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT:
                comments.append(
                    CommentTokenInfo(
                        line=tok.start[0],
                        col=tok.start[1] + 1,
                        end_col=tok.end[1] + 1,
                        text=tok.string,
                    )
                )
    except tokenize.TokenError:
        pass

    return ParsedPythonFile(
        docstrings=tuple(visitor.items),
        comments=tuple(comments),
    )
