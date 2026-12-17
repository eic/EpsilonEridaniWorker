"""epsiloneridani_worker.redteam — the `redteam` work unit's bookkeeping: which module to audit, what is
already reported against it, and the local ledger of audits done.

A redteam round audits ONE merged module of EpsilonEridani for statements that Lean proves and physics
rejects, and files what it finds as issues (never a PR). The agent's instructions are
prompts/redteam.md; the only write it has is scripts/gh-safe-issue-create, which recompiles the exploit
before anything is posted. Everything here is the part that needs no model: pure functions over a file
listing, a list of issues and a JSON ledger, so the selection can be tested without GitHub.

Two records exist and they are deliberately different. A FINDING is public: an issue whose body carries
the `epsiloneridani-redteam` marker, which every worker can read. An AUDIT THAT FOUND NOTHING leaves no
mark on GitHub at all, so it is recorded only in this worker's ledger. The ledger therefore rotates one
operator's fleet through the library and limits its daily spend; it does not stop a second operator
auditing the same module, which costs compute and nothing else (and a second model reading the same
definitions is not obviously waste)."""

from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from .constants import EPSILONERIDANI, REDTEAM_DAILY_CAP, REDTEAM_MODULE_ENV
from .github import GitHub, GitHubError

# The library root: only modules under it are audited (the lakefile globs `EpsilonEridani.*`).
LIB_ROOT = "EpsilonEridani"

# The machine-readable identity of a finding. Written by the agent, checked by gh-safe-issue-create
# (which is the authority on its fields), and read back here to tell a later round what is already
# filed. One line, so it survives a body that is edited around it.
MARKER_RE = re.compile(r"<!--epsiloneridani-redteam:v1 (\{[^\n]*?\})-->")

# Every finding's title starts with this. Title search is the one GitHub issue search this worker
# already relies on (ensure_stuck_issue), and it does not depend on labels the filer may lack the
# permission to apply.
TITLE_PREFIX = "Semantics: "
# The most issues one listing of the findings reads; gh-safe-issue-create uses the same number.
LIST_LIMIT = 1000

PROBES = (
    "unphysical-model-admitted",
    "physical-model-excluded",
    "inconsistent-hypotheses",
    "content-in-hypotheses",
    "junk-value",
    "wrong-value",
    "broken-symmetry",
    "incompatible-composition",
)
CLASSES = ("wrong", "vacuous", "underconstrained", "junk")
OWNERS = ("code", "roadmap")

_MODULE_RE = re.compile(rf"{LIB_ROOT}(\.[A-Za-z_][A-Za-z0-9_']*)+")


def module_of_path(path: str) -> str | None:
    """`EpsilonEridani/QFT/X.lean` -> `EpsilonEridani.QFT.X`; None for anything that is not a library
    module (the root file, a non-Lean file, a path outside the library, a name Lean could not import)."""
    if not path.startswith(LIB_ROOT + "/") or not path.endswith(".lean"):
        return None
    module = path[: -len(".lean")].replace("/", ".")
    return module if _MODULE_RE.fullmatch(module) else None


def path_of_module(module: str) -> str:
    return module.replace(".", "/") + ".lean"


def modules_in_scope(paths: list[str], scope: str = "") -> list[str]:
    """The library modules among `paths` that `scope` selects, sorted.

    `scope` is one dial with two uses: an exact module name pins the round to it, and a dotted prefix
    (`EpsilonEridani.QFT.Scattering.DIS`) confines the rotation to that subtree. Empty selects the whole
    library. A prefix matches whole name components only, so `EpsilonEridani.QFT.Jet` does not select
    `EpsilonEridani.QFT.Jets.*`.

    A name can be both: `EpsilonEridani/QFT/Foo.lean` beside `EpsilonEridani/QFT/Foo/Basic.lean`. Then the
    module wins, because a pin that the rotation can step off is not a pin. A trailing dot
    (`EpsilonEridani.QFT.Foo.`) asks for the subtree instead, the module itself included."""
    mods = sorted({m for m in (module_of_path(p) for p in paths) if m})
    raw = scope.strip()
    name = raw.rstrip(".")
    if not name:
        return mods
    if name in mods and not raw.endswith("."):
        return [name]
    return [m for m in mods if m == name or m.startswith(name + ".")]


def scope() -> str:
    return os.environ.get(REDTEAM_MODULE_ENV, "").strip()


def claim_key(module: str) -> str:
    """The cooperative claim held while a module is being audited (coordination contract §3). Module
    names are already ref-safe apart from `'`, which Lean allows in an identifier and git does not
    want in a ref."""
    return "audit/" + module.replace("'", "-")


class Ledger:
    """This worker's audits, newest per module: `{module: {"sha", "ts", "filed"}}` plus the timestamps
    of every audit in `runs`, which is what the daily cap counts.

    A missing or unreadable file is an empty ledger, never an error: losing it costs a repeated audit,
    and refusing to run until someone repairs a cache file would cost every later round."""

    def __init__(self, path: Path):
        self.path = path
        self.audits: dict[str, dict] = {}
        self.runs: list[float] = []
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            audits = data.get("audits")
            if isinstance(audits, dict):
                self.audits = {str(k): v for k, v in audits.items() if isinstance(v, dict)}
            runs = data.get("runs")
            if isinstance(runs, list):
                self.runs = [float(t) for t in runs if isinstance(t, (int, float))]

    def today_count(self, now: float | None = None) -> int:
        """Audits started since 00:00 UTC, the same day boundary the review cap uses."""
        day = datetime.fromtimestamp(time.time() if now is None else now, UTC).date()
        return sum(1 for t in self.runs if datetime.fromtimestamp(t, UTC).date() == day)

    def start(self, now: float | None = None) -> None:
        """Count a round against today's cap BEFORE the agent runs, as the bump and lint-repair budgets
        are charged up front: a round that dies mid-audit spent the quota all the same."""
        now = time.time() if now is None else now
        # Keep two days: enough to answer "how many today" across a UTC midnight, and bounded.
        self.runs = [t for t in self.runs if now - t < 2 * 86400] + [now]
        self._save()

    def record(self, module: str, sha: str, filed: int, now: float | None = None) -> None:
        self.audits[module] = {"sha": sha, "ts": time.time() if now is None else now, "filed": filed}
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"audits": self.audits, "runs": self.runs}, indent=1, sort_keys=True))
        tmp.replace(self.path)


def ledger_path(state: Path) -> Path:
    return state / "redteam-audits.json"


def order_candidates(modules: list[str], ledger: Ledger, rng: random.Random | None = None) -> list[str]:
    """The order in which to try `modules`: never-audited ones first, shuffled, then the audited ones
    oldest audit first.

    Shuffled rather than sorted for the same reason the branch-writing stages are spread: workers that
    start together would otherwise all reach for the alphabetically first module and spend a claim
    round-trip finding out. The audited tail is ordered, not shuffled, because there the ledger knows
    something a coin does not."""
    rng = rng or random.Random()
    fresh = [m for m in modules if m not in ledger.audits]
    rng.shuffle(fresh)
    seen = sorted((m for m in modules if m in ledger.audits), key=lambda m: ledger.audits[m].get("ts") or 0)
    return fresh + seen


def parse_marker(body: str) -> dict | None:
    """The finding marker in an issue body, or None. Only the shape is checked here; the wrapper that
    filed it is the authority on the values."""
    m = MARKER_RE.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("module", "decl", "probe")):
        return None
    return data


def findings(issues: list[dict]) -> list[dict]:
    """The issues that are redteam findings, each as `{number, state, title, marker}`.

    `state` is `open`, `closed`, or `closed as not planned`. The last is how a human says "this is not
    a finding" in a way the next round can read: gh-safe-issue-create refuses to file the same
    declaration and probe again."""
    out = []
    for it in issues:
        title = str(it.get("title") or "")
        marker = parse_marker(str(it.get("body") or ""))
        if marker is None or not title.startswith(TITLE_PREFIX):
            continue
        state = str(it.get("state") or "open").lower()
        if state == "closed" and str(it.get("stateReason") or "").upper() == "NOT_PLANNED":
            state = "closed as not planned"
        out.append({"number": it.get("number"), "state": state, "title": title, "marker": marker})
    return out


def known_block(found: list[dict], module: str) -> str:
    """`__KNOWN__` for the prompt: the findings already filed against `module`, open and closed.

    Closed ones are listed too, and say so: a finding a human closed as not-a-finding is exactly what a
    later round must not file again. The titles are other agents' words, so each line is built from the
    marker's fields and quotes the title as data; a title is cut to one line so it cannot grow a
    paragraph of its own in the prompt."""
    lines = []
    for f in found:
        mk = f["marker"]
        if mk.get("module") != module:
            continue
        title = " ".join(f["title"].split())[:160]
        lines.append(f'  - #{f["number"]} ({f["state"]}) `{mk.get("decl")}`, probe `{mk.get("probe")}`: "{title}"')
    return "\n".join(lines) if lines else "  none"


def list_library(gh: GitHub, repo: str = EPSILONERIDANI, branch: str = "main") -> tuple[str, list[str]]:
    """`(commit sha, file paths)` of `branch`, in two API calls and without a checkout, so a bubble
    round (whose clone lives inside the container) selects the same way a host round does.

    Raises GitHubError rather than returning an empty listing: "GitHub did not answer" must never read
    as "the library has no modules"."""
    head = gh.api_jq(f"repos/{repo}/commits/{branch}", '.sha + " " + .commit.tree.sha')
    parts = (head or "").split()
    if len(parts) != 2:
        raise GitHubError(f"could not read the head of {repo}@{branch}")
    sha, tree = parts
    listing = gh.api_jq(
        f"repos/{repo}/git/trees/{tree}?recursive=1",
        '(.truncated | tostring), (.tree[] | select(.type == "blob") | .path)',
    )
    if listing is None:
        raise GitHubError(f"could not list the tree of {repo}@{sha[:12]}")
    lines = listing.splitlines()
    if not lines or lines[0] != "false":
        # GitHub truncates past 100k entries. Auditing an arbitrary subset would silently never reach
        # the rest of the library; better to stop and have the listing replaced by something paged.
        raise GitHubError(f"the tree listing of {repo}@{sha[:12]} is truncated")
    return sha, lines[1:]


def marker_issues(gh: GitHub, repo: str = EPSILONERIDANI) -> list[dict]:
    """Every finding filed in `repo`, open or closed. Raises GitHubError on failure, and when the
    answer is as long as the listing may be: a full page is not known to be the whole list, and what
    lies past its end could be the finding a human already refused."""
    issues = gh.issue_search(
        repo,
        f'in:title "{TITLE_PREFIX.strip()}"',
        ["number", "title", "state", "stateReason", "body"],
        limit=LIST_LIMIT,
    )
    if len(issues) >= LIST_LIMIT:
        raise GitHubError(f"the list of findings in {repo} reached {LIST_LIMIT} issues and may be cut short")
    return findings(issues)


def survey_note(ledger: Ledger, now: float | None = None) -> tuple[bool, str, int]:
    """`(actionable, note, used)` for the survey row: a local read, no API call.

    The stage is opt-in, so the note says so; an operator reading the dashboard should not wonder why a
    kind that is "ready" never runs in an unrestricted loop."""
    used = ledger.today_count(now)
    where = scope() or "whole library"
    note = f"{where}  ({used}/{REDTEAM_DAILY_CAP} audits today; only with --only redteam)"
    return used < REDTEAM_DAILY_CAP, note, used
