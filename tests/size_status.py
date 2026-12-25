#!/usr/bin/env python3
"""PRInfo's reading of the `size` commit status.

EpsilonEridani's pr-build posts `size` before it builds: red when the diff, or a newly added .lean file, is
over the size limits. Such a head can never merge, yet its build is green and its reviews may all
approve, so before the worker read this status no stage owned the PR (EpsilonEridani#255 sat approved and
unmergeable for weeks). The rules this locks in:

  - only a failing `size` STATUS sets size_failed; a green, pending or absent one does not, and a
    red `build` or `scope` status says nothing about size;
  - size_reason is the status description, and it survives the GraphQL query the survey makes;
  - size_fixable (what fix-ci picks up) is the new-file case alone: an over-large diff needs an
    authoring decision, so it waits for its author;
  - a red `size` never changes the build signal.

Exit 0 = all cases agree; 1 = a mismatch.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import epsiloneridani_worker as tc
from epsiloneridani_worker import github

NEW_FILE = "new-file-length: EpsilonEridani/A/B.lean (1079 lines) exceeds 1000 lines; split it into modules"
DIFF = "diff-size: +2500/-3 lines across 4 files exceeds the 2000 cap; split into smaller PRs"
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"[{'OK ' if ok else 'XX '}] {name}: got {got!r} want {want!r}")


def status(context, state, description=None):
    return {"__typename": "StatusContext", "context": context, "state": state, "description": description}


def pr(*rollup):
    return tc.PRInfo.from_json({"number": 1, "statusCheckRollup": list(rollup)})


def size(p):
    return (p.size_failed, p.size_fixable, p.size_reason)


GREEN = status("build", "SUCCESS")
check("no size status", size(pr(GREEN)), (False, False, ""))
check("empty rollup", size(pr()), (False, False, ""))
check("green size", size(pr(GREEN, status("size", "SUCCESS", "within limits"))), (False, False, ""))
check("pending size", size(pr(GREEN, status("size", "PENDING"))), (False, False, ""))
check("over-long new file", size(pr(GREEN, status("size", "FAILURE", NEW_FILE))), (True, True, NEW_FILE))
check("over-large diff is not fix-ci's", size(pr(GREEN, status("size", "FAILURE", DIFF))), (True, False, DIFF))
check("a red size with no description", size(pr(GREEN, status("size", "FAILURE"))), (True, False, ""))
check("an errored size status", size(pr(GREEN, status("size", "ERROR", NEW_FILE))), (True, True, NEW_FILE))
check("red scope alone is not size", size(pr(GREEN, status("scope", "FAILURE", NEW_FILE))), (False, False, ""))
check("red build alone is not size", size(pr(status("build", "FAILURE", NEW_FILE))), (False, False, ""))
check(
    "a check run named size is ignored",
    size(pr(GREEN, {"__typename": "CheckRun", "name": "size", "conclusion": "FAILURE"})),
    (False, False, ""),
)
p = pr(GREEN, status("size", "FAILURE", NEW_FILE))
check("a red size leaves the build signal alone", (p.build_success, p.build_failed), (True, False))

# The description has to arrive through the survey's own query, or size_fixable is never true.
check("the open-PR query asks for the description", "description" in github._OPEN_PRS_QUERY, True)
node = {
    "number": 2,
    "body": "",
    "commits": {
        "nodes": [
            {
                "commit": {
                    "status": {
                        "contexts": [
                            {"context": "build", "state": "SUCCESS", "createdAt": "2026-09-09T02:34:16Z"},
                            {"context": "size", "state": "FAILURE", "description": NEW_FILE, "createdAt": None},
                        ]
                    }
                }
            }
        ]
    },
}
check(
    "through the GraphQL shape", size(tc.PRInfo.from_json(github._pr_json_from_graphql(node))), (True, True, NEW_FILE)
)

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} case mismatch(es)")
sys.exit(1 if fails else 0)
