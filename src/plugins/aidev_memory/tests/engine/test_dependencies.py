"""引擎在未安装业务框架的环境也应能加载和运行。"""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "aidev_memory" / "engine"


def test_no_host_or_business_dependencies():
    forbidden = {"service", "aidev", "aidev_agent", "django", "celery", "httpx", "pymilvus", "redis", "ninja", "jwt"}
    for file in [*ROOT.rglob("*.py"), *(ROOT.parent / "contracts").rglob("*.py")]:
        code = file.read_text(encoding="utf-8")
        tree = ast.parse(code)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, file
            if isinstance(node, ast.Import):
                assert not {alias.name.split(".")[0] for alias in node.names} & forbidden, file
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert not any(isinstance(child, (ast.Import, ast.ImportFrom)) for child in ast.walk(node)), file
        for term in (
            "PlatformScene",
            "auth_track",
            "agent_code",
            "space_id",
            "bk_app_code",
            '"workbench:',
            '"preview:',
            "X-Memory-",
            "memory-realtime",
            "memory-governance",
            "platform_internal",
            "paas_agent",
            '"memory_save"',
        ):
            assert term not in code, (file, term)


def test_budget_logic_stays_in_algorithm_package():
    tree = ast.parse((ROOT / "retrieval" / "byte_budget.py").read_text(encoding="utf-8"))
    assert any(isinstance(n, ast.ImportFrom) and n.module == "aidev_memory.packages.byte_budget" for n in tree.body)
    assert not any(
        isinstance(n, ast.FunctionDef)
        and n.name in {"utf8_bytes", "json_bytes", "result_budget", "truncate_utf8", "fit_text_fields"}
        for n in tree.body
    )
