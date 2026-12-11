import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXPORT_DIRS = ("app/bench", "app/webui", "app/signal_quality", "app/devices", "app/sync", "app/eventlog")


def test_no_export_module_imports_app_tasks():
    offenders = []
    for d in EXPORT_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                offenders += [f"{path.relative_to(ROOT)}: {n}" for n in names if n.split(".")[:2] == ["app", "tasks"]]
    assert offenders == []
