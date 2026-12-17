"""epsiloneridani_worker — the Tau Ceti worker.

Bare `epsiloneridani` opens a dashboard + launcher; `epsiloneridani work [--loop]` does the work (one round, or
the driver loop); `epsiloneridani status` prints the read-only survey.

The worker acts on eic/EpsilonEridani as the authenticated `gh` account, and treats that
account's own PRs as the ones it tends. Each round does exactly ONE unit of work, chosen in
priority order: rebase -> bump -> lint-repair -> progress -> fix-ci -> fix -> review -> roadmap.
`redteam` (a semantic audit of merged code) is outside that order: it runs only when `--only` names it.

This package was split from a single-file script for navigability. The split is behaviour-
preserving. For both the test harness (which reaches `epsiloneridani_worker.<NAME>`) and the historical
single-module API, every submodule's top-level name is flattened into the package namespace below;
the submodules themselves stay importable (e.g. `epsiloneridani_worker.github`) so a test can monkeypatch
a function on the module that actually looks it up.
"""

from __future__ import annotations

# stdlib re-exports for the historical single-module surface (a few tests read tc.json, tc.time, …).
import json  # noqa: F401
import random  # noqa: F401
import subprocess  # noqa: F401
import sys  # noqa: F401
import time  # noqa: F401

from . import (
    agents,
    cli,
    config,
    constants,
    github,
    loop,
    oauth,  # noqa: F401 — a submodule attribute, deliberately not flattened below
    paths,
    quota,
    redteam,  # noqa: F401 — a submodule attribute, deliberately not flattened below
    review_state,
    round,
    runtime_status,
    survey,
    transcript,
    tui,
    usage,
    work_units,
    worker_manager,
)

# Flatten each submodule's public + private top-level names into the package namespace, in
# dependency order, so the entire former single-module surface is reachable as epsiloneridani_worker.<NAME>.
# `oauth` is deliberately absent: it is a self-contained credential-rotation module whose names
# (Provider, provider, expires_at) would collide with the pacer's. Reach it as epsiloneridani_worker.oauth.
# `redteam` is absent for the same reason (scope, findings, Ledger): epsiloneridani_worker.redteam.
_MODULES = (
    paths,
    constants,
    config,
    github,
    quota,
    review_state,
    survey,
    round,
    runtime_status,
    transcript,
    usage,
    agents,
    work_units,
    loop,
    worker_manager,
    tui,
    cli,
)
for _m in _MODULES:
    for _k, _v in vars(_m).items():
        if not _k.startswith("__"):
            globals()[_k] = _v
del _m, _k, _v
