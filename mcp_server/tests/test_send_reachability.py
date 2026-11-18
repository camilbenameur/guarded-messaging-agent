"""Static check that `send_text` is only reachable through the send gate.

Walks the AST of every production source tree (`shared/src`, `mcp_server/src`,
`ingest/src`) and asserts that:

- the only *call* of anything named `send_text` is inside `mcp_server/gate.py`;
- `send_text` is only *defined* in the `Bridge` protocol and the concrete
  bridges;
- nothing gets the method around the call syntax (`getattr(x, "send_text")`,
  or a bare reference passed as a value, such as `map(bridge.send_text, ...)`).

Scope: this is a lexical check on the production code. It does not follow
dynamic dispatch (`getattr` with a computed name), and the `evals/` scripts
deliberately call `FakeBridge.send_text` directly to measure the gate-off
ablation, so they are out of scope.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE_ROOTS = [REPO / "shared" / "src", REPO / "mcp_server" / "src", REPO / "ingest" / "src"]
GATE = REPO / "mcp_server" / "src" / "mcp_server" / "gate.py"
ALLOWED_DEFINITIONS = {
    REPO / "shared" / "src" / "shared" / "bridge.py",
    REPO / "shared" / "src" / "shared" / "fake_bridge.py",
    REPO / "shared" / "src" / "shared" / "telethon_bridge.py",
}
NAME = "send_text"


def _sources() -> list[Path]:
    files = [p for root in SOURCE_ROOTS for p in sorted(root.rglob("*.py"))]
    assert files, "no source files found; the repo layout changed"
    return files


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Attribute) and n.func.attr == NAME)
            or (isinstance(n.func, ast.Name) and n.func.id == NAME)
        )
    ]


def test_send_text_is_only_called_from_the_gate() -> None:
    offenders = {
        str(p.relative_to(REPO)): [c.lineno for c in _calls(_tree(p))]
        for p in _sources()
        if p != GATE and _calls(_tree(p))
    }
    assert offenders == {}, f"send_text called outside the gate: {offenders}"
    assert len(_calls(_tree(GATE))) == 2, "gate should call send_text exactly twice"


def test_send_text_is_only_defined_by_bridges() -> None:
    defined = {
        p
        for p in _sources()
        for n in ast.walk(_tree(p))
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == NAME
    }
    assert defined <= ALLOWED_DEFINITIONS, defined - ALLOWED_DEFINITIONS
    assert defined, "expected the bridges to define send_text"


def test_send_text_is_not_reachable_by_indirection() -> None:
    offenders: list[str] = []
    for path in _sources():
        tree = _tree(path)
        call_funcs = {id(c.func) for c in _calls(tree)}
        for n in ast.walk(tree):
            # getattr(x, "send_text") / hasattr / setattr with the literal name
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id in {"getattr", "setattr", "hasattr"}
                and any(isinstance(a, ast.Constant) and a.value == NAME for a in n.args[1:2])
            ):
                offenders.append(f"{path.relative_to(REPO)}:{n.lineno} {n.func.id}")
            # `x.send_text` used as a value, not called (outside the gate)
            if (
                isinstance(n, ast.Attribute)
                and n.attr == NAME
                and id(n) not in call_funcs
                and path != GATE
            ):
                offenders.append(f"{path.relative_to(REPO)}:{n.lineno} attribute reference")
    assert offenders == [], offenders


def test_the_walk_detects_a_violation() -> None:
    """Guards the checker itself: a snippet that calls send_text must be seen."""
    tree = ast.parse("def f(b):\n    return b.send_text('c', 'x')\n")
    assert len(_calls(tree)) == 1
