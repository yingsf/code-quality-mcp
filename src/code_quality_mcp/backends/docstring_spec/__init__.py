"""基于 Python 标准库 ast 与 tokenize 的《Python 注释与 Docstring 规范》确定性检查后端包"""

from code_quality_mcp.backends.docstring_spec.backend import DocstringSpecBackend

__all__ = ["DocstringSpecBackend"]
