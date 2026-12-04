"""Strong AST egress guard: only ``privacy/gateway.py`` may build HTTP clients (ADR-02)."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "video_scribe"
GATEWAY_REL = "privacy/gateway.py"

# All Track 1C HTTP egress points have migrated to ``privacy/gateway.py``.
_PENDING_TRACK_1C_HTTPX_MIGRATION: frozenset[str] = frozenset()

_NETWORK_MODULES: tuple[str, ...] = (
    "http.client",
    "httpcore",
    "urllib.request",
    "urllib3",
    "requests",
    "aiohttp",
)
_FORBIDDEN_AGPL_MODULES: tuple[str, ...] = (
    "fitz",
    "pymupdf",
)
_HTTPX_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options", "request", "stream"}
)
_SOCKET_NAMES: frozenset[str] = frozenset({"sock", "socket", "conn", "connection"})


@dataclass(frozen=True)
class EgressViolation:
    path: str
    lineno: int
    kind: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.lineno}: [{self.kind}] {self.detail}"


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    current: ast.AST | None = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _module_matches(module: str, forbidden: str) -> bool:
    return module == forbidden or module.startswith(forbidden + ".")


def _forbidden_module(module: str) -> str | None:
    for forbidden in _NETWORK_MODULES:
        if _module_matches(module, forbidden):
            return forbidden
    return None


def _forbidden_agpl_module(module: str) -> str | None:
    lowered = module.lower()
    for forbidden in _FORBIDDEN_AGPL_MODULES:
        if _module_matches(lowered, forbidden):
            return forbidden
    return None


def _collect_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                aliases[local] = alias.name if alias.asname else alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                aliases[local] = f"{node.module}.{alias.name}"
    return aliases


def _resolve(name: str, aliases: dict[str, str]) -> str:
    head, _, tail = name.partition(".")
    resolved = aliases.get(head)
    if resolved is None:
        return name
    return f"{resolved}.{tail}" if tail else resolved


_GETATTR_COMBOS: frozenset[tuple[str, str]] = frozenset(
    {
        ("urllib", "request"),
        ("http", "client"),
        ("socket", "socket"),
        ("socket", "create_connection"),
        ("socket", "connect"),
        ("importlib", "import_module"),
        ("builtins", "__import__"),
    }
)


def _dangerous_getattr(target: str, attribute: str) -> str | None:
    """Return a violation kind when ``getattr`` can recover a forbidden callable."""
    if _module_matches(target, "httpx"):
        return "dynamic-attribute"
    forbidden = _forbidden_module(target)
    if forbidden:
        return "dynamic-attribute"
    if (target, attribute) in _GETATTR_COMBOS:
        return "dynamic-attribute"
    return None


def scan_source(
    source: str,
    *,
    path: str = "<memory>",
    allow_httpx_clients: bool = False,
    allow_httpx_import: bool | None = None,
) -> list[EgressViolation]:
    """Return every forbidden egress construct found in ``source``."""
    if allow_httpx_import is None:
        allow_httpx_import = allow_httpx_clients
    tree = ast.parse(source, filename=path)
    aliases = _collect_aliases(tree)
    violations: list[EgressViolation] = []

    def report(node: ast.AST, kind: str, detail: str) -> None:
        violations.append(
            EgressViolation(path, getattr(node, "lineno", 0), kind, detail)
        )

    for node in ast.walk(tree):
        module_names: list[str] = []
        if isinstance(node, ast.Import):
            module_names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            module_names = [node.module]
            if node.module == "urllib" and any(
                alias.name == "request" for alias in node.names
            ):
                report(node, "network-module", "from urllib import request")
            if node.module == "http" and any(
                alias.name == "client" for alias in node.names
            ):
                report(node, "network-module", "from http import client")
        for module in module_names:
            forbidden = _forbidden_module(module)
            agpl = _forbidden_agpl_module(module)
            if forbidden:
                report(node, "network-module", f"imports {forbidden}")
            elif agpl:
                report(node, "agpl-module", f"imports forbidden AGPL module {agpl}")
            elif _module_matches(module, "httpx") and not allow_httpx_import:
                report(node, "network-module", "imports httpx outside the gateway")

        # Aliased module access (``import urllib as u; u.request.urlopen(...)``)
        # and the lazy form ``h.client`` must be caught even without a call.
        if isinstance(node, ast.Attribute):
            dotted = _dotted(node)
            if dotted is not None:
                resolved_attr = _resolve(dotted, aliases)
                forbidden_attr = _forbidden_module(resolved_attr)
                is_httpx = _module_matches(resolved_attr, "httpx")
                if forbidden_attr:
                    report(
                        node,
                        "network-module",
                        f"accesses {forbidden_attr}",
                    )
                elif is_httpx and not allow_httpx_import:
                    report(node, "network-module", "accesses httpx outside the gateway")

        if isinstance(node, ast.Call):
            resolved = _dotted(node.func)
            if resolved is not None:
                resolved = _resolve(resolved, aliases)
                if resolved in {"httpx.Client", "httpx.AsyncClient"}:
                    if not allow_httpx_clients:
                        report(node, "httpx-client", f"constructs {resolved}")
                elif resolved.startswith("httpx."):
                    method = resolved.split(".", 1)[1]
                    if method in _HTTPX_METHODS:
                        report(node, "httpx-module-call", f"calls {resolved}")
                elif _forbidden_module(resolved):
                    report(
                        node,
                        "network-module",
                        f"calls {_forbidden_module(resolved)}",
                    )
                elif resolved in {"socket.create_connection", "socket.socket"}:
                    report(node, "socket-bypass", f"calls {resolved}")
                elif resolved in {"asyncio.open_connection"}:
                    report(node, "socket-bypass", f"calls {resolved}")
                elif resolved in {"importlib.import_module", "__import__"}:
                    candidates = list(node.args)
                    candidates.extend(
                        keyword.value
                        for keyword in node.keywords
                        if keyword.arg in {None, "name"}
                    )
                    if not candidates:
                        report(node, "dynamic-import", "dynamic import without a name")
                    target_node = candidates[0]
                    if not (
                        isinstance(target_node, ast.Constant)
                        and isinstance(target_node.value, str)
                    ):
                        report(
                            node,
                            "dynamic-import",
                            "dynamic import with a non-constant module name",
                        )
                    else:
                        target = target_node.value
                        bad = (
                            _forbidden_module(target)
                            or _forbidden_agpl_module(target)
                            or ("httpx" if _module_matches(target, "httpx") else None)
                        )
                        if bad:
                            kind = (
                                "agpl-module"
                                if _forbidden_agpl_module(target)
                                else "dynamic-import"
                            )
                            report(
                                node,
                                kind,
                                f"dynamically loads {bad}",
                            )
                elif resolved in {"getattr", "builtins.getattr"}:
                    target_name = (
                        _dotted(node.args[0]) if node.args else None
                    )
                    target = (
                        _resolve(target_name, aliases)
                        if target_name is not None
                        else None
                    )
                    if (
                        len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[1].value, str)
                    ):
                        if target is not None:
                            kind = _dangerous_getattr(target, node.args[1].value)
                            if kind is not None:
                                report(
                                    node,
                                    kind,
                                    f"getattr({target}, {node.args[1].value!r}) "
                                    "recovers a forbidden egress callable",
                                )
                    elif target is not None and (
                        _module_matches(target, "httpx")
                        or _forbidden_module(target)
                        or target in {"urllib", "http", "socket", "importlib", "builtins"}
                    ):
                        report(
                            node,
                            "dynamic-attribute",
                            "getattr with a non-constant attribute name on a "
                            "network-capable module",
                        )
            if isinstance(node.func, ast.Attribute) and node.func.attr == "connect":
                receiver = node.func.value
                receiver_name = _dotted(receiver)
                if receiver_name is not None and _resolve(receiver_name, aliases) in {
                    "socket.socket",
                    "socket.create_connection",
                }:
                    report(node, "socket-bypass", f"calls {receiver_name}.connect")
                elif isinstance(receiver, ast.Name) and receiver.id.lower() in _SOCKET_NAMES:
                    report(node, "socket-bypass", f"calls {receiver.id}.connect")
                elif (
                    isinstance(receiver, ast.Call)
                    and _dotted(receiver.func) is not None
                    and _resolve(_dotted(receiver.func) or "", aliases) == "socket.socket"
                ):
                    report(node, "socket-bypass", "calls socket.socket(...).connect")

    return violations


def scan_repository(root: Path = SRC_ROOT) -> list[EgressViolation]:
    """Scan every module under ``root`` with gateway/pending allowances applied."""
    violations: list[EgressViolation] = []
    for file_path in sorted(root.rglob("*.py")):
        rel = file_path.relative_to(root).as_posix()
        is_gateway = rel == GATEWAY_REL
        is_pending = rel in _PENDING_TRACK_1C_HTTPX_MIGRATION
        violations.extend(
            scan_source(
                file_path.read_text(encoding="utf-8"),
                path=rel,
                allow_httpx_clients=is_gateway or is_pending,
                allow_httpx_import=is_gateway or is_pending,
            )
        )
    return violations


def test_repository_has_zero_egress_violations():
    violations = scan_repository()
    assert violations == [], "\n".join(str(v) for v in violations)


def test_only_the_gateway_and_pending_files_import_httpx():
    httpx_importers = set()
    for file_path in SRC_ROOT.rglob("*.py"):
        rel = file_path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(_module_matches(name, "httpx") for name in names):
                httpx_importers.add(rel)
    assert httpx_importers == _PENDING_TRACK_1C_HTTPX_MIGRATION | {GATEWAY_REL}


@pytest.mark.parametrize(
    ("snippet", "kind"),
    [
        ("import httpx\nhttpx.Client()", "httpx-client"),
        ("import httpx as x\nx.AsyncClient()", "httpx-client"),
        ("from httpx import Client as C\nC()", "httpx-client"),
        ("import httpx\nhttpx.post('https://x.invalid')", "httpx-module-call"),
        ("import urllib.request", "network-module"),
        ("from urllib import request", "network-module"),
        ("import http.client", "network-module"),
        ("import httpcore", "network-module"),
        ("import requests", "network-module"),
        ("import aiohttp", "network-module"),
        ("import urllib3", "network-module"),
        ("import socket\nsocket.create_connection(('x', 1))", "socket-bypass"),
        ("import socket\ns = socket.socket()\ns.connect(('x', 1))", "socket-bypass"),
        ("import socket\nsocket.socket().connect(('x', 1))", "socket-bypass"),
        ("import asyncio\nasyncio.open_connection('x', 1)", "socket-bypass"),
        ("import importlib\nimportlib.import_module('urllib.request')", "dynamic-import"),
        ("import importlib as il\nil.import_module('requests')", "dynamic-import"),
        ("__import__('httpx')", "dynamic-import"),
        ("__import__('aiohttp.client')", "dynamic-import"),
        ("import urllib as u\nu.request.urlopen('https://x.invalid')", "network-module"),
        ("import http as h\nh.client.HTTPSConnection('x.invalid')", "network-module"),
        ("import urllib\nurllib.request.urlopen('https://x.invalid')", "network-module"),
        ("import httpx\ngetattr(httpx, 'post')('https://x.invalid')", "dynamic-attribute"),
        ("import urllib.request\ngetattr(urllib.request, 'urlopen')", "dynamic-attribute"),
        ("import socket\ngetattr(socket, 'create_connection')", "dynamic-attribute"),
        ("import importlib\nname = 'httpx'\nimportlib.import_module(name)", "dynamic-import"),
        ("import importlib\nimportlib.import_module(name='httpx')", "dynamic-import"),
        ("__import__(name='aiohttp.client')", "dynamic-import"),
        (
            "import importlib\nmodules = ('httpx',)\n"
            "importlib.import_module(*modules)",
            "dynamic-import",
        ),
        ("import builtins\ngetattr(builtins, '__import__')('httpx')", "dynamic-attribute"),
    ],
)
def test_scanner_catches_bypass_classes(snippet: str, kind: str):
    violations = scan_source(snippet, path="src/video_scribe/rogue.py")
    assert any(v.kind == kind for v in violations), violations


@pytest.mark.parametrize(
    "snippet",
    [
        "import urllib.parse\nurllib.parse.urlsplit('https://x.invalid')",
        "from urllib import parse\nparse.quote('x')",
        "import http\nhttp.HTTPStatus.OK",
        "from http import HTTPStatus\nHTTPStatus.OK",
    ],
)
def test_scanner_allows_legitimate_urllib_and_http_usage(snippet: str):
    assert scan_source(snippet, path="src/video_scribe/legit.py") == []


def test_pending_allowance_is_httpx_client_only():
    allowed = scan_source(
        "import httpx\nhttpx.Client()\nhttpx.AsyncClient()",
        path="recognition/openai_vlm.py",
        allow_httpx_clients=True,
        allow_httpx_import=True,
    )
    assert allowed == []
    still_blocked = scan_source(
        "import httpx\nhttpx.post('https://x.invalid')",
        path="recognition/openai_vlm.py",
        allow_httpx_clients=True,
        allow_httpx_import=True,
    )
    assert [v.kind for v in still_blocked] == ["httpx-module-call"]


def test_gateway_itself_is_clean():
    gateway = SRC_ROOT / GATEWAY_REL
    assert gateway.is_file()
    source = gateway.read_text(encoding="utf-8")
    assert "httpx.Client(" in source
    assert "httpx.AsyncClient(" in source
    assert (
        scan_source(
            source,
            path=GATEWAY_REL,
            allow_httpx_clients=True,
            allow_httpx_import=True,
        )
        == []
    )


def test_pending_files_exist_and_are_distinct():
    assert _PENDING_TRACK_1C_HTTPX_MIGRATION == frozenset()


@pytest.mark.parametrize(
    "snippet",
    [
        "import fitz",
        "from fitz import open as pdf_open",
        "import pymupdf",
        "import importlib\nimportlib.import_module('fitz')",
        "__import__('pymupdf')",
    ],
)
def test_scanner_catches_agpl_pymupdf_imports(snippet: str):
    violations = scan_source(snippet, path="src/video_scribe/privacy/adapters/pdf.py")
    assert any(v.kind == "agpl-module" for v in violations), violations


def test_pyproject_forbids_agpl_pymupdf():
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "pymupdf" not in pyproject_text
    assert '"fitz' not in pyproject_text
    assert "'fitz" not in pyproject_text
