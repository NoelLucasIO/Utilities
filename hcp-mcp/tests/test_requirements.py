"""Every third-party module the server imports is pinned in requirements.txt (the image installs
only that file; dev-only packages like respx can pull in deps that hide a gap)."""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# import name -> distribution name, where they differ
DIST = {"mcp": "mcp", "uvicorn": "uvicorn", "httpx": "httpx", "starlette": "starlette"}
PROVIDED_BY = {"starlette": "mcp"}  # declared dependency of a pinned package


def third_party_imports():
    found = set()
    for f in (ROOT / "hcp_mcp").glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return {m for m in found if m not in sys.stdlib_module_names and m != "hcp_mcp"}


def test_runtime_imports_are_pinned():
    pinned = {re.split(r"[=<>~\[ ]", line.strip())[0].lower()
              for line in (ROOT / "requirements.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")}
    missing = [m for m in third_party_imports()
               if DIST.get(m, m).lower() not in pinned and PROVIDED_BY.get(m) not in pinned]
    assert not missing, f"imported but not in requirements.txt: {missing}"


def test_constraints_lock_everything_installed():
    """constraints.txt pins the full installed set (direct + transitive) with ==, so a given tag
    always builds the same image; it must agree with requirements.txt."""
    cons = {}
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, sep, ver = line.partition("==")
            assert sep, f"not pinned with ==: {line}"
            cons[name.lower().replace("_", "-")] = ver
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, ver = line.strip().partition("==")
            assert cons.get(name.lower()) == ver, f"{name} differs between requirements and constraints"
    assert {"httpx2", "starlette", "pydantic", "anyio"} <= set(cons)


def test_base_image_pinned_by_digest():
    text = (ROOT / "Containerfile").read_text()
    assert re.search(r"ARG BASE=\S+@sha256:[0-9a-f]{64}", text) and "-c constraints.txt" in text
