"""支持通过 python -m code_quality_mcp 启动命令行入口"""

from code_quality_mcp.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
