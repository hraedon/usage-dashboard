from __future__ import annotations

from usage_dashboard.server.api import (
    EXPOSURE_EXTERNAL,
    EXPOSURE_INTERNAL_ONLY,
    EXPOSURE_KEY,
    PUBLIC_PREFIXES,
    create_app,
)
from usage_dashboard.server.db import Database

# The public host is the bearer-protected surface. /dashboard is deliberately
# unauthenticated (the private-network phone view) and must never be reachable
# on it: a bare `/` prefix would expose it. The contract: every route declared
# external is covered by PUBLIC_PREFIXES, and no unauthenticated or
# internal-only route is. The live routes are held to the same list in the
# homelab repo (scripts/check-usage-dashboard-routes.py), where they are
# deployed from. See plans/003-versioned-api-and-ingress-contract.md.


def _covered_by(path: str, prefixes: set[str]) -> bool:
    """True if an Ingress `Prefix` rule routes *path*.

    k8s Prefix matching is path-ELEMENT-wise, not string-wise: `/api` matches
    `/api` and `/api/v1/readings`, but must NOT match a hypothetical `/apikeys`.
    Comparing with `str.startswith` alone would wrongly report that covered and
    let a genuinely unrouted endpoint pass.
    """
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


# Routes are read from the app's OpenAPI schema, NOT from `app.routes`.
#
# This is load-bearing. Until 2026-08-07 the guard walked `app.routes` and
# matched `isinstance(route, APIRoute)`. That works on fastapi 0.136, but from
# 0.141 `include_router` leaves an opaque `_IncludedRouter` in `app.routes`
# instead of flattened `APIRoute`s — so the walk found NOTHING, both contract
# assertions passed over empty sets, and the guard silently became a no-op on
# the exact version CI and production run. A security guard that reports
# "nothing wrong" because it can no longer see anything is worse than no guard.
#
# The schema is the stable public contract across versions: `security` marks an
# authenticated operation and `openapi_extra` surfaces the x-exposure
# declaration. `_MINIMUM_AUTHED` below is the anti-vacuity floor — if
# introspection breaks again, discovery returns less than the routes we know
# exist and every test fails loudly instead of passing on emptiness.
_MINIMUM_AUTHED = {"/readings", "/refresh", "/history", "/schedule"}


def _assert_discovery_works(authed: set[str]) -> None:
    missing = _MINIMUM_AUTHED - authed
    assert not missing, (
        f"route discovery is broken: expected at least {sorted(_MINIMUM_AUTHED)} "
        f"to be found as authenticated, but {sorted(missing)} were not seen. "
        f"This is an introspection failure, NOT a clean app — do not 'fix' it "
        f"by relaxing the check. See the note above about fastapi 0.141."
    )


def _exposure_split(app, *, require_discovery: bool = True) -> tuple[set[str], set[str], set[str]]:
    """(declared-external, declared-internal-only, undeclared-but-authed).

    Exposure is read from the route's own declaration, never inferred from
    whether it is authenticated. An authenticated route that declares nothing
    lands in the third set and fails the contract — adding a route must force
    the decision, not inherit one.
    """
    external: set[str] = set()
    internal: set[str] = set()
    undeclared: set[str] = set()
    for path, authed, declared in _operations(app):
        if not authed:
            continue
        if declared == EXPOSURE_EXTERNAL:
            external.add(path)
        elif declared == EXPOSURE_INTERNAL_ONLY:
            internal.add(path)
        else:
            undeclared.add(path)
    if require_discovery:
        _assert_discovery_works(external | internal | undeclared)
    return external, internal, undeclared


def _operations(app) -> list[tuple[str, bool, str | None]]:
    """(path, is_authenticated, declared_exposure) for every documented op.

    ``security`` on an operation is FastAPI's own rendering of the bearer
    dependency, so this tracks the real dependency graph without depending on
    a particular version's route-object layout.
    """
    ops: list[tuple[str, bool, str | None]] = []
    for path, methods in (app.openapi().get("paths") or {}).items():
        for operation in methods.values():
            if not isinstance(operation, dict):
                continue
            ops.append((path, bool(operation.get("security")), operation.get(EXPOSURE_KEY)))
    return ops


def _auth_split(app, *, require_discovery: bool = True) -> tuple[set[str], set[str]]:
    authed = {p for p, a, _ in _operations(app) if a}
    unauthed = {p for p, a, _ in _operations(app) if not a} - authed
    if require_discovery:
        _assert_discovery_works(authed)
    return authed, unauthed


class TestIngressContract:
    def _app(self, tmp_path):
        db = Database(str(tmp_path / "ingress_contract.db"))
        db.initialize()
        return create_app("ingress-contract-key", db)

    def test_every_authenticated_route_is_routed_externally(self, tmp_path):
        app = self._app(tmp_path)
        external, _internal, _undeclared = _exposure_split(app)
        missing = {p for p in external if not _covered_by(p, set(PUBLIC_PREFIXES))}
        assert not missing, (
            f"external routes not covered by PUBLIC_PREFIXES: {sorted(missing)} "
            f"— the Pi fleet would 404 on these"
        )

    def test_no_unauthenticated_route_is_routed_externally(self, tmp_path):
        app = self._app(tmp_path)
        _authed, unauthed = _auth_split(app)
        leaked = {p for p in unauthed if _covered_by(p, set(PUBLIC_PREFIXES))}
        assert not leaked, (
            f"unauthenticated routes covered by PUBLIC_PREFIXES: "
            f"{sorted(leaked)} — /dashboard is the "
            f"private-network phone view and must stay off the public host"
        )


class TestPrefixCoverage:
    """Direct tests for `_covered_by`.

    The contract tests above exercise it only through the real route set, which
    happens not to contain a path that shares a string prefix with an ingress
    rule — so a regression to plain `str.startswith` passes them all. These
    pin the element-wise semantics k8s actually implements.
    """

    def test_prefix_covers_itself_and_descendants(self):
        assert _covered_by("/api", {"/api"})
        assert _covered_by("/api/v1/readings", {"/api"})
        assert _covered_by("/readings", {"/readings"})

    def test_prefix_does_not_cover_a_string_prefix_sibling(self):
        # The regression that matters: `/api` must NOT route `/apikeys`.
        # k8s Prefix matching is path-element-wise; `str.startswith` is not.
        assert not _covered_by("/apikeys", {"/api"})
        assert not _covered_by("/readings-internal", {"/readings"})
        assert not _covered_by("/apiv1/readings", {"/api"})

    def test_trailing_slash_on_the_rule_is_equivalent(self):
        assert _covered_by("/api/v1/readings", {"/api/"})
        assert not _covered_by("/apikeys", {"/api/"})

    def test_uncovered_path_with_no_matching_rule(self):
        assert not _covered_by("/dashboard", {"/api", "/readings"})
        assert not _covered_by("/api/v1/readings", set())


class TestExposureIsDeclaredNotInferred:
    """Plan 003 WP-3, open question 1 — settled 2026-08-07 in favour of
    declaring exposure per route.

    Inferring "authenticated => external" is default-allow: with one `/api`
    Prefix on the external ingress, a new authed route is public the instant it
    exists. `/history` was exposed that way without a decision. These tests make
    the declaration mandatory and make an internal-only route's exposure fail.
    """

    def _app(self, tmp_path):
        db = Database(str(tmp_path / "exposure.db"))
        db.initialize()
        return create_app("exposure-key", db)

    def test_every_authenticated_route_declares_its_exposure(self, tmp_path):
        _ext, _int, undeclared = _exposure_split(self._app(tmp_path))
        assert not undeclared, (
            f"authenticated routes with no exposure declaration: "
            f"{sorted(undeclared)} — add **EXTERNAL or **INTERNAL_ONLY. Exposure "
            f"must be a decision, not a default."
        )

    def test_declared_internal_only_routes_are_not_externally_covered(self, tmp_path):
        _ext, internal, _und = _exposure_split(self._app(tmp_path))
        leaked = {p for p in internal if _covered_by(p, set(PUBLIC_PREFIXES))}
        assert not leaked, (
            f"routes declared internal-only but reachable on the external "
            f"ingress: {sorted(leaked)}"
        )

    def test_the_guard_rejects_an_undeclared_authed_route(self):
        # Synthetic app: the mechanism must fail on an undeclared route even
        # though the real app currently has none, so the check cannot rot into
        # a no-op that passes because the codebase happens to be clean.
        from fastapi import Depends, FastAPI

        from usage_dashboard.server.api import _make_auth_dependency
        app = FastAPI()
        auth = _make_auth_dependency("k")

        @app.get("/api/v1/undeclared")
        async def undeclared_route(_u: str = Depends(auth)) -> dict[str, str]:
            return {}

        _ext, _int, undeclared = _exposure_split(app, require_discovery=False)
        assert undeclared == {"/api/v1/undeclared"}

    def test_the_guard_flags_an_internal_only_route_left_under_api(self):
        # The failure this design exists to prevent: someone adds an admin
        # endpoint, marks it internal-only, but mounts it under /api — which
        # the external ingress routes wholesale.
        from fastapi import Depends, FastAPI

        from usage_dashboard.server.api import INTERNAL_ONLY, _make_auth_dependency
        app = FastAPI()
        auth = _make_auth_dependency("k")

        @app.get("/api/v1/admin/reset", **INTERNAL_ONLY)
        async def admin_reset(_u: str = Depends(auth)) -> dict[str, str]:
            return {}

        _ext, internal, _und = _exposure_split(app, require_discovery=False)
        assert internal == {"/api/v1/admin/reset"}
        assert _covered_by("/api/v1/admin/reset", {"/api"}), (
            "an internal-only route under /api IS externally covered — this is "
            "exactly what the contract test must reject"
        )
