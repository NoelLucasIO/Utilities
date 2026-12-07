"""Every third-party module the server imports is pinned in requirements.txt, constraints.txt
locks the whole installed set, and the base image is pinned by digest."""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDED_BY = {"starlette": "mcp"}  # declared dependency of a pinned package


def third_party_imports():
    found = set()
    for f in (ROOT / "vsp1o_mcp").glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return {m for m in found if m not in sys.stdlib_module_names and m != "vsp1o_mcp"}


def pins(name):
    out = {}
    for line in (ROOT / name).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            n, sep, ver = line.partition("==")
            assert sep, f"{name}: not pinned with ==: {line}"
            out[n.lower().replace("_", "-")] = ver
    return out


def test_runtime_imports_are_pinned():
    pinned = pins("requirements.txt")
    missing = [m for m in third_party_imports() if m.lower() not in pinned and PROVIDED_BY.get(m) not in pinned]
    assert not missing, f"imported but not in requirements.txt: {missing}"


def test_constraints_lock_everything_installed():
    cons = pins("constraints.txt")
    for name, ver in pins("requirements.txt").items():
        assert cons.get(name) == ver, f"{name} differs between requirements and constraints"
    assert {"starlette", "pydantic", "anyio", "cryptography", "jmespath", "urllib3"} <= set(cons)


def test_base_image_pinned_by_digest():
    text = (ROOT / "Containerfile").read_text()
    assert re.search(r"ARG BASE=\S+@sha256:[0-9a-f]{64}", text) and "-c constraints.txt" in text
