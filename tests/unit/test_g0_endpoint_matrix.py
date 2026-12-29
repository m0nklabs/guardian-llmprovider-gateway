"""G0-01 guard: the endpoint/auth matrix must match the registered routes.

``docs/G0_ENDPOINT_AUTH_MATRIX.md`` is the reviewed baseline for
``docs/ROADMAP.md`` G0-01. A matrix is only worth having if it cannot drift away
from the code, so this module collects the routes of both FastAPI apps the way
the application registers them and compares that set with the documented rows.

Since G1-01 the matrix also carries the enforced **Scope** of every route, and
the enforcement declaration is code (``app/proxy/scopes.py:ROUTE_SCOPES``). The
guard keeps all three in sync: documented row, registered route and required
scope. A protected route without a declaration is denied at runtime, so a
missing entry is a production incident, not a documentation nit.

Nothing leaves the process: the two app objects are imported (the same ones
``tests/unit/test_main.py`` and ``tests/unit/test_server.py`` already import),
routes are read from ``app.routes``, and the matrix is parsed as text. No server
is started, no network or model call is made.

Failure messages name the offending routes, because the useful answer to a red
build here is "add or delete these rows", not "something changed".
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
from pathlib import Path

import pytest
import starlette.routing

from app import main as dashboard_module
from app.proxy import scopes as scope_module
from app.proxy import server as proxy_module

REPO_ROOT = Path(__file__).resolve().parents[2]
MATRIX_PATH = REPO_ROOT / "docs" / "G0_ENDPOINT_AUTH_MATRIX.md"
TESTS_DIR = REPO_ROOT / "tests"

PRIVILEGE_CLASSES = {"public", "client", "operator", "admin", "capture-export", "notices-read"}
MOUNT_METHOD = "MOUNT"
WEBSOCKET_METHOD = "WEBSOCKET"
OTHER_METHOD = "OTHER"
HEAD_METHOD = "HEAD"

#: ``| 1 | proxy | GET | `/healthz` | `app/proxy/server.py:1200` | none | public | none |``
#: The line is optional only for framework-owned handlers; repo code stays pinned
#: (enforced in ``test_every_row_is_classified_and_code_linked``).
_HANDLER_RE = re.compile(r"^`?(?P<file>[A-Za-z0-9_./-]+\.py)(?::(?P<line>\d+))?`?$")
_BACKTICKED_RE = re.compile(r"`([^`]+)`")
_TOTAL_RE = re.compile(
    r"Route count:\s*(?P<total>\d+)\s*—\s*(?P<proxy>\d+)\s*proxy,\s*(?P<dashboard>\d+)\s*dashboard"
)
_UNCOVERED_HEADER_RE = re.compile(r"(?P<count>\d+) of the (?P<total>\d+) routes")


# ── Route collection ───────────────────────────────────────────────────


def _method_less_kind(route) -> str:
    """Classify a route object that has no ``methods`` set.

    Only a real ``Mount`` is a mount. Anything else (``WebSocketRoute`` today,
    a future route type tomorrow) gets its own kind so that it surfaces as an
    undocumented route instead of being silently filed as ``MOUNT``.
    """
    if isinstance(route, starlette.routing.Mount):
        return MOUNT_METHOD
    if isinstance(route, starlette.routing.WebSocketRoute):
        return WEBSOCKET_METHOD
    return OTHER_METHOD


def _collect_routes(application) -> dict[tuple[str, str], object]:
    """Return ``{(METHOD, path): route}`` for one app.

    ``HEAD`` is folded into ``GET`` because Starlette adds it to every ``GET``
    route — but only where the route also serves ``GET``: a HEAD-only route is
    its own entry, otherwise it would never appear in the matrix or the counts.
    Method-less routes are classified by ``_method_less_kind``: a ``Mount``
    becomes one ``MOUNT`` entry, a WebSocket route becomes ``WEBSOCKET`` and an
    unknown method-less route becomes ``OTHER``.
    """
    collected: dict[tuple[str, str], object] = {}
    for route in application.routes:
        path = getattr(route, "path", None)
        if not path:
            continue
        methods = getattr(route, "methods", None)
        if not methods:
            collected[(_method_less_kind(route), path)] = route
            continue
        verbs = set(methods)
        if HEAD_METHOD in verbs and "GET" in verbs:
            verbs.discard(HEAD_METHOD)
        for method in verbs:
            collected[(method, path)] = route
    return collected


@pytest.fixture(scope="module")
def dashboard_app():
    """The dashboard app with its production route set.

    ``app/main.py`` mounts ``/static`` only when the working directory is the
    repo root. The mount is part of the production surface, so restore it
    through the app's own helper instead of letting the guard depend on the
    invocation directory.
    """
    application = dashboard_module.app
    static_dir = REPO_ROOT / "app" / "ui" / "static"
    if not any(getattr(route, "path", None) == "/static" for route in application.routes):
        dashboard_module._configure_static_mount(application, static_dir)
    return application


@pytest.fixture(scope="module")
def collected(dashboard_app) -> dict[tuple[str, str], object]:
    """``{(surface, method, path): route}`` for both apps."""
    routes: dict[tuple[str, str, str], object] = {}
    for surface, application in (
        ("proxy", proxy_module.app),
        ("dashboard", dashboard_app),
    ):
        for (method, path), route in _collect_routes(application).items():
            routes[(surface, method, path)] = route
    return routes


# ── Matrix parsing ─────────────────────────────────────────────────────


def _matrix_text() -> str:
    assert MATRIX_PATH.is_file(), f"endpoint matrix is missing: {MATRIX_PATH}"
    return MATRIX_PATH.read_text(encoding="utf-8")


def _parse_rows(text: str) -> list[dict[str, str]]:
    """Parse the numbered table rows of the matrix.

    The header row (``#``) and the ``|---|`` separator are skipped; every data
    row carries exactly the nine documented columns.
    """
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.startswith("| "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 9 or not cells[0].isdigit():
            continue
        rows.append(
            {
                "index": cells[0],
                "surface": cells[1],
                "method": cells[2],
                "path": cells[3].strip("`"),
                "handler": cells[4],
                "auth": cells[5],
                "privilege": cells[6],
                "scope": cells[7],
                "tests": cells[8],
            }
        )
    return rows


def _documented_keys(rows: list[dict[str, str]]) -> dict[tuple[str, str, str], str]:
    """``{(surface, method, path): row index}``, asserting no duplicate rows."""
    documented: dict[tuple[str, str, str], str] = {}
    duplicates: list[str] = []
    for row in rows:
        key = (row["surface"], row["method"], row["path"])
        if key in documented:
            duplicates.append(f"{row['method']} {row['path']} (rows {documented[key]} and {row['index']})")
        documented[key] = row["index"]
    assert not duplicates, "the endpoint matrix documents these routes more than once:\n  " + "\n  ".join(
        sorted(duplicates)
    )
    return documented


def _format_keys(keys) -> str:
    return "\n  ".join(f"{surface:9s} {method:6s} {path}" for surface, method, path in sorted(keys))


def _test_refs(cell: str) -> list[str]:
    """Return the test node ids referenced in a covering-tests cell."""
    return [token for token in _BACKTICKED_RE.findall(cell) if token.startswith("tests/")]


def _known_test_nodes() -> set[str]:
    """Every ``file::Class::test`` path defined under ``tests/``."""
    nodes: set[str] = set()
    for path in sorted(TESTS_DIR.rglob("test_*.py")):
        module = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def walk(node: ast.AST, prefix: str = "") -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nodes.add(f"{module}::{prefix}{child.name}")
                    walk(child, f"{prefix}{child.name}.")
                elif isinstance(child, ast.ClassDef):
                    walk(child, f"{prefix}{child.name}::")

        walk(tree)
    return nodes


# ── Handler references ─────────────────────────────────────────────────


def _doc_relative(path: str) -> str:
    """Normalize a source path the way the matrix writes it."""
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        parts = resolved.parts
        if "site-packages" in parts:
            return "/".join(parts[parts.index("site-packages") + 1 :])
        return resolved.as_posix()


def _handler_span(endpoint) -> tuple[str, int, int]:
    """Return ``(documented file, first line, last line)`` of an endpoint."""
    source_file = inspect.getsourcefile(endpoint)
    assert source_file, f"cannot resolve the source file of {endpoint!r}"
    source_lines, first_line = inspect.getsourcelines(endpoint)
    return _doc_relative(source_file), first_line, first_line + len(source_lines) - 1


def _installed_module_file(relative: str) -> bool:
    """True when ``<package>/<file>.py`` resolves inside an installed package.

    Framework handlers are documented without a line number, so the row stays
    valid across a dependency bump; this check keeps the module reference real.
    """
    parts = Path(relative).parts
    if len(parts) < 2:
        return False
    try:
        package = importlib.import_module(parts[0])
    except ImportError:
        return False
    origin = getattr(package, "__file__", None)
    if not origin:
        return False
    return Path(origin).parent.joinpath(*parts[1:]).is_file()


# ── Tests ──────────────────────────────────────────────────────────────


def test_documented_routes_match_registered_routes(collected):
    """The matrix documents exactly the routes the two apps register."""
    rows = _parse_rows(_matrix_text())
    documented = _documented_keys(rows)

    undocumented = set(collected) - set(documented)
    stale = set(documented) - set(collected)

    problems: list[str] = []
    if undocumented:
        problems.append(
            f"{len(undocumented)} registered route(s) are missing from "
            f"docs/G0_ENDPOINT_AUTH_MATRIX.md:\n  {_format_keys(undocumented)}"
        )
    if stale:
        problems.append(
            f"{len(stale)} documented route(s) are no longer registered and must be "
            f"removed from docs/G0_ENDPOINT_AUTH_MATRIX.md:\n  {_format_keys(stale)}"
        )
    assert not problems, "endpoint matrix out of date\n" + "\n".join(problems)


def test_documented_route_counts_match(collected):
    """The stated per-app route counts match the collected routes."""
    match = _TOTAL_RE.search(_matrix_text())
    assert match, (
        "docs/G0_ENDPOINT_AUTH_MATRIX.md must state the route count as "
        "'Route count: <total> — <n> proxy, <n> dashboard'"
    )
    rows = _parse_rows(_matrix_text())
    for surface in ("proxy", "dashboard"):
        collected_count = sum(1 for key in collected if key[0] == surface)
        documented_count = sum(1 for row in rows if row["surface"] == surface)
        assert documented_count == collected_count, (
            f"{surface}: matrix has {documented_count} row(s) but the app registers "
            f"{collected_count} route(s)"
        )
        assert int(match.group(surface)) == collected_count, (
            f"{surface}: the stated count ({match.group(surface)}) does not match the "
            f"{collected_count} registered route(s)"
        )
    assert int(match.group("total")) == len(collected), (
        f"stated total {match.group('total')} != {len(collected)} collected route(s)"
    )


def test_every_row_is_classified_and_code_linked(collected):
    """Every row carries a privilege class, an auth value and a real handler."""
    problems: list[str] = []
    for row in _parse_rows(_matrix_text()):
        key = (row["surface"], row["method"], row["path"])
        label = f"{row['method']} {row['path']} ({row['surface']})"

        if row["privilege"] not in PRIVILEGE_CLASSES:
            problems.append(f"{label}: privilege {row['privilege']!r} is not one of {sorted(PRIVILEGE_CLASSES)}")
        if row["scope"] not in PRIVILEGE_CLASSES:
            problems.append(f"{label}: scope {row['scope']!r} is not one of {sorted(PRIVILEGE_CLASSES)}")
        elif row["scope"] != row["privilege"]:
            problems.append(
                f"{label}: scope {row['scope']!r} and privilege {row['privilege']!r} disagree — "
                "the enforced scope IS the privilege class (docs/decisions/G1-01-privilege-scopes.md)"
            )
        if (row["auth"] == "none") != (row["privilege"] == "public"):
            problems.append(
                f"{label}: auth {row['auth']!r} and privilege {row['privilege']!r} disagree — "
                "only public routes may skip the auth dependency"
            )
        if key not in collected:
            continue  # reported by the set comparison above

        match = _HANDLER_RE.match(row["handler"])
        if not match:
            problems.append(f"{label}: handler {row['handler']!r} is not a 'file.py[:line]' reference")
            continue

        documented_file = match.group("file")
        documented_line = match.group("line")

        if documented_line is None:
            # Module-only linkage is reserved for framework code, so a dependency
            # bump cannot turn this guard red over upstream line churn.
            if (REPO_ROOT / documented_file).exists():
                problems.append(
                    f"{label}: repo handler {documented_file} must be pinned to a line "
                    "('file.py:line'); module-only references are for framework code"
                )
            elif not _installed_module_file(documented_file):
                problems.append(
                    f"{label}: handler module {documented_file} does not resolve in any installed package"
                )
            continue

        route = collected[key]
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            target = REPO_ROOT / documented_file
            if not target.is_file():
                problems.append(f"{label}: handler file {documented_file} does not exist")
            continue

        expected_file, first_line, last_line = _handler_span(endpoint)
        documented_line = int(documented_line)
        if documented_file != expected_file:
            problems.append(
                f"{label}: matrix points at {documented_file} but the registered "
                f"handler lives in {expected_file}"
            )
        elif not first_line <= documented_line <= last_line:
            problems.append(
                f"{label}: matrix points at line {documented_line} but the registered "
                f"handler spans {expected_file}:{first_line}-{last_line} — update the row"
            )

    assert not problems, "endpoint matrix rows are incomplete or stale:\n  " + "\n  ".join(problems)


def test_referenced_tests_exist():
    """Every covering-test node id resolves to a test that exists in the tree."""
    known = _known_test_nodes()
    problems: list[str] = []
    for row in _parse_rows(_matrix_text()):
        label = f"{row['method']} {row['path']} ({row['surface']})"
        for ref in _test_refs(row["tests"]):
            if ref not in known:
                problems.append(f"{label}: {ref} does not resolve to a test in the tree")
    assert not problems, "the endpoint matrix cites tests that do not exist:\n  " + "\n  ".join(problems)


def test_uncovered_section_matches_none_rows():
    """The 'Uncovered routes' list is exactly the set of rows without a test."""
    text = _matrix_text()
    rows = _parse_rows(text)
    untested = {
        f"{row['method']} {row['path']} ({row['surface']})" for row in rows if not _test_refs(row["tests"])
    }

    section = text.split("## Uncovered routes", 1)
    assert len(section) == 2, "docs/G0_ENDPOINT_AUTH_MATRIX.md lost its '## Uncovered routes' section"
    body = section[1].split("\n## ", 1)[0]

    listed: set[str] = set()
    for line in body.splitlines():
        if not line.startswith("- "):
            continue
        tokens = _BACKTICKED_RE.findall(line)
        if len(tokens) < 2:
            continue
        listed.add(f"{tokens[0]} {tokens[1]} ({line.rsplit('— ', 1)[-1].strip()})")

    assert listed == untested, (
        "the 'Uncovered routes' list and the 'none' cells disagree\n"
        f"  only listed: {sorted(listed - untested)}\n"
        f"  only 'none':  {sorted(untested - listed)}"
    )

    header = _UNCOVERED_HEADER_RE.search(body)
    assert header, "the 'Uncovered routes' section must open with '<count> of the <total> routes'"
    assert int(header.group("count")) == len(untested), (
        f"section states {header.group('count')} uncovered route(s) but {len(untested)} rows have no test"
    )
    assert int(header.group("total")) == len(rows), (
        f"section states {header.group('total')} routes but the matrix has {len(rows)} rows"
    )


def test_collect_routes_classifies_method_less_routes():
    """A ``Mount`` is ``MOUNT``; a WebSocket route must not pose as one."""
    from starlette.applications import Starlette
    from starlette.routing import Mount, Route, WebSocketRoute

    async def home(request):  # pragma: no cover - never invoked
        return None

    async def socket(websocket):  # pragma: no cover - never invoked
        return None

    synthetic = Starlette(
        routes=[
            Route("/home", home),
            WebSocketRoute("/ws", socket),
            Mount("/static", app=Starlette(routes=[])),
        ]
    )

    assert set(_collect_routes(synthetic)) == {
        ("GET", "/home"),
        (WEBSOCKET_METHOD, "/ws"),
        (MOUNT_METHOD, "/static"),
    }


def test_collect_routes_keeps_head_only_routes():
    """HEAD folds into GET only when GET exists; a HEAD-only route stays visible.

    Dropping ``HEAD`` unconditionally would let ``@app.head("/probe")`` exist
    without ever appearing in the matrix or the route counts.
    """
    from starlette.applications import Starlette
    from starlette.routing import Route

    async def home(request):  # pragma: no cover - never invoked
        return None

    async def probe(request):  # pragma: no cover - never invoked
        return None

    synthetic = Starlette(
        routes=[
            Route("/home", home),
            Route("/probe", probe, methods=["HEAD"]),
        ]
    )

    assert set(_collect_routes(synthetic)) == {("GET", "/home"), ("HEAD", "/probe")}


def test_delegate_only_routes_are_counted_separately():
    """The prose must keep the delegate-only (``†``) routes apart from ``none``.

    Those rows do have a test, so they never appear in the 'no listed test'
    count — but that test never invokes the handler, so they still lack
    route-level coverage. The document states both numbers; this pins the
    delegate-only one so the G1 backlog cannot silently shrink.
    """
    rows = _parse_rows(_matrix_text())
    delegate_only = [row for row in rows if "†" in row["tests"]]
    assert len(delegate_only) == 4, (
        "expected 4 delegate-only rows (speech routes, /api/config/reload, "
        f"/v1/models/{{id}}/endpoints); found {len(delegate_only)}: "
        f"{[(row['method'], row['path']) for row in delegate_only]}"
    )
    text = _matrix_text()
    stated = re.search(r"\*\*(\d+) app-owned routes are covered only at delegate level\*\*", text)
    assert stated, (
        "docs/G0_ENDPOINT_AUTH_MATRIX.md must state "
        "'**<n> app-owned routes are covered only at delegate level**'"
    )
    assert int(stated.group(1)) == len(delegate_only), (
        f"document states {stated.group(1)} delegate-only route(s) but {len(delegate_only)} rows carry '†'"
    )


# ── G1-01: the enforced scope must match the documented column ─────────


def test_scope_column_matches_the_code_declaration():
    """Every documented scope equals ``scopes.ROUTE_SCOPES[(method, path)]``.

    This is the single-declaration guard: the matrix is reviewed prose, the
    table is what the runtime reads. Disagreement means either the doc or the
    enforcement changed alone — both are bugs.
    """
    documented = {(row["method"], row["path"]): row for row in _parse_rows(_matrix_text())}
    declared = scope_module.ROUTE_SCOPES

    problems: list[str] = []
    for key in sorted(set(documented) | set(declared)):
        row = documented.get(key)
        scope = declared.get(key)
        label = f"{key[0]} {key[1]}"
        if row is None:
            problems.append(f"{label}: declared in app/proxy/scopes.py but missing from the matrix")
        elif scope is None:
            problems.append(f"{label}: documented but not declared in app/proxy/scopes.py")
        elif row["scope"] != scope.value:
            problems.append(
                f"{label}: matrix scope {row['scope']!r} != code scope {scope.value!r}"
            )
    assert not problems, "documented scopes and code declarations disagree:\n  " + "\n  ".join(problems)


def test_scope_declaration_is_public_iff_no_auth_dependency(collected):
    """Public routes take no auth dependency; every other route is protected.

    ``verify_api_key`` resolves the scope of the *matched* route, so the two
    sets must agree exactly: a protected route declared ``public`` would skip
    authorization, and an unauthenticated route declared non-public could never
    satisfy its own requirement.
    """
    declared = scope_module.ROUTE_SCOPES
    problems: list[str] = []
    for (surface, method, path), route in collected.items():
        scope = declared.get((method, path))
        if scope is None:
            continue  # reported by test_scope_column_matches_the_code_declaration
        authenticated = _route_has_auth_dependency(route)
        if scope == scope_module.Scope.PUBLIC and authenticated:
            problems.append(f"{surface} {method} {path}: declared public but the route requires a key")
        elif scope != scope_module.Scope.PUBLIC and not authenticated:
            problems.append(f"{surface} {method} {path}: declared {scope.value!r} but the route takes no auth dependency")
    assert not problems, "route authentication and declared scope disagree:\n  " + "\n  ".join(problems)


_AUTH_DEPENDENCY_NAMES = ("verify_api_key", "verify_websocket_api_key")


def _route_has_auth_dependency(route) -> bool:
    """True when an auth dependency appears anywhere in the route's dependants."""
    stack = [getattr(route, "dependant", None)]
    while stack:
        dependant = stack.pop()
        if dependant is None:
            continue
        call = getattr(dependant, "call", None)
        if getattr(call, "__name__", "") in _AUTH_DEPENDENCY_NAMES:
            return True
        stack.extend(getattr(dependant, "dependencies", []) or [])
    return False


def test_shared_routes_agree_across_surfaces():
    """A route identity served by both apps has exactly one requirement.

    ``ROUTE_SCOPES`` is keyed by ``(method, path)``, so a pair that exists on
    both the proxy and the dashboard surfaces gets one declaration. The matrix
    documents both rows; they must not disagree, otherwise one surface would be
    enforced against the other's privilege.
    """
    by_identity: dict[tuple[str, str], list[dict[str, str]]] = {}
    for row in _parse_rows(_matrix_text()):
        by_identity.setdefault((row["method"], row["path"]), []).append(row)

    problems: list[str] = []
    for (method, path), rows in sorted(by_identity.items()):
        scopes_in_rows = {row["scope"] for row in rows}
        if len(scopes_in_rows) > 1:
            problems.append(
                f"{method} {path}: documented scopes disagree across surfaces: {sorted(scopes_in_rows)}"
            )
        if len(scopes_in_rows) == 1 and scopes_in_rows.pop() != scope_module.ROUTE_SCOPES[(method, path)].value:
            problems.append(f"{method} {path}: shared rows disagree with the code declaration")
    assert not problems, "shared route identities disagree:\n  " + "\n  ".join(problems)
