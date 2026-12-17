#!/usr/bin/env python3
"""gh-safe-issue-create files a redteam finding only when it is what it claims to be.

A finding says "the library proves this, and physics says otherwise". The second half is a human's
call. The first is mechanical, and the wrapper is the one place it is checked before the claim reaches
the tracker: the agent's own "it compiled" is not evidence. Each refusal below is a way a finding could
be wrong without anyone lying:

  * the exploit was compiled against a library the agent had edited;
  * the marker names a commit, a module or a repository other than the real one;
  * the exploit leans on `sorry` or an axiom outside the allowlist, or proves an anonymous `example`
    whose axioms nobody printed;
  * the same declaration and probe is already open, or a human already closed it as not planned;
  * the module has collected its share of open findings.

`gh` and `lake` are stubbed on PATH; git is real, in a throwaway repository.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "scripts" / "gh-safe-issue-create"
TARGET = "eic/EpsilonEridani"
MODULE = "EpsilonEridani.QFT.Mod"
DECL = "EpsilonEridani.QFT.Mod.foo"
GOOD_AXIOMS = "'RedTeam.exploit' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
EXPLOIT = """import EpsilonEridani.QFT.Mod

namespace RedTeam

/-- The bundle admits a target with negative mass squared. -/
theorem exploit : True := trivial

end RedTeam

#print axioms RedTeam.exploit
"""

FAKE_GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
if [[ "$1 $2" == "issue list" ]]; then
    [[ "${FAKE_GH_LIST_FAIL:-}" == 1 ]] && exit 1
    cat "$FAKE_ISSUES"
    exit 0
fi
if [[ "$1 $2" == "issue create" ]]; then
    if [[ "$*" == *--label* && "${FAKE_GH_LABEL_FAIL:-}" == 1 ]]; then
        echo "could not add label: 'semantics' not found" >&2
        exit 1
    fi
    echo "https://github.com/eic/EpsilonEridani/issues/999"
    exit 0
fi
exit 1
"""

FAKE_LAKE = r"""#!/usr/bin/env bash
printf 'lake %s\n' "$*" >> "$FAKE_LOG"
cat "$FAKE_LAKE_OUT"
exit "${FAKE_LAKE_RC:-0}"
"""

fails = 0


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}" + (f"\n      {detail}" if detail and not cond else ""))


def git(cwd, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=True
    ).stdout.strip()


def marker(sha, **over):
    fields = {
        "module": MODULE,
        "decl": DECL,
        "probe": "unphysical-model-admitted",
        "class": "underconstrained",
        "owner": "code",
        "sha": sha,
    }
    fields.update(over)
    return "<!--epsiloneridani-redteam:v1 " + json.dumps(fields, separators=(",", ":")) + "-->"


def body(mark):
    return f"{mark}\n\n**Claim.** Lean proves it; physics does not.\n\n```lean\n{EXPLOIT}```\n\nRoadmap: none\n"


class Case:
    """One throwaway checkout with stub tools, and a `run` that reports (rc, stderr, what gh was asked)."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.co = self.tmp / "co"
        (self.co / "EpsilonEridani" / "QFT").mkdir(parents=True)
        (self.co / "EpsilonEridani" / "QFT" / "Mod.lean").write_text("def foo := 1\n")
        (self.co / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
        git(self.co, "init", "-q")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-q", "-m", "library")
        self.sha = git(self.co, "rev-parse", "HEAD")
        (self.co / "RedTeam").mkdir()
        self.exploit = self.co / "RedTeam" / "Exploit.lean"
        self.exploit.write_text(EXPLOIT)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in (("gh", FAKE_GH), ("lake", FAKE_LAKE)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.log = self.tmp / "calls.log"
        self.issues = self.tmp / "issues.json"
        self.issues.write_text("[]")
        self.lake_out = self.tmp / "lake.out"
        self.lake_out.write_text(GOOD_AXIOMS)
        self.body = self.tmp / "body.md"
        self.body.write_text(body(marker(self.sha)))

    def run(self, *, title="Semantics: foo admits a tachyonic target", repo=TARGET, env=None, args=None):
        self.log.write_text("")
        full = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_ISSUES": str(self.issues),
            "FAKE_LAKE_OUT": str(self.lake_out),
            "EPSILONERIDANI_REDTEAM_REPO": TARGET,
            "EPSILONERIDANI_REDTEAM_ASSIGNED": MODULE,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        for k in ("EPSILONERIDANI_BUILD_PREFIX", "EPSILONERIDANI_REDTEAM_MAX_ISSUES"):
            full.pop(k, None)
        full.update(env or {})
        argv = args or [
            "--repo",
            repo,
            "--title",
            title,
            "--body-file",
            str(self.body),
            "--exploit",
            "RedTeam/Exploit.lean",
        ]
        p = subprocess.run([str(WRAPPER), *argv], cwd=self.co, capture_output=True, text=True, env=full)
        calls = self.log.read_text().splitlines()
        return p, calls


def created(calls):
    return [c for c in calls if c.startswith("issue create")]


def refuses(name, p, calls, needle):
    check(f"{name}: refused", p.returncode == 1 and not created(calls), p.stderr[-300:])
    check(f"{name}: says why", needle in p.stderr, p.stderr[-300:])


def filed_issue(number, mark, state="OPEN", reason=""):
    return {"number": number, "title": "Semantics: earlier", "state": state, "stateReason": reason, "body": mark}


def main():
    if not shutil.which("jq"):
        print("SKIP: jq is not installed (the wrapper requires it)")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        c = Case(tmp)

        # The path that files.
        p, calls = c.run()
        check("a sound finding is filed", p.returncode == 0 and len(created(calls)) == 1, p.stderr[-300:])
        check("the issue URL is printed", p.stdout.strip().endswith("/issues/999"))
        check("it goes to the allowed repository", f"--repo {TARGET}" in created(calls)[0] if created(calls) else False)
        check(
            "with the triage labels",
            "--label semantics --label semantics/unconfirmed" in created(calls)[0] if created(calls) else False,
        )
        check(
            "the exploit was compiled first",
            any(x.startswith("lake env lean ") and x.endswith("RedTeam/Exploit.lean") for x in calls),
        )
        check(
            "and compiled before anything was filed",
            calls.index(next(x for x in calls if x.startswith("lake "))) < calls.index(created(calls)[0]),
        )

        p, calls = c.run(env={"FAKE_GH_LABEL_FAIL": "1"})
        check(
            "missing labels do not lose the finding",
            p.returncode == 0 and len(created(calls)) == 2 and "--label" not in created(calls)[1],
            p.stderr[-300:],
        )

        p, calls = c.run(env={"EPSILONERIDANI_BUILD_PREFIX": "env BUILDHOST=1"})
        check("the build prefix wraps the compile", p.returncode == 0, p.stderr[-300:])

        c.lake_out.write_text("'RedTeam.exploit' does not depend on any axioms\n")
        p, calls = c.run()
        check("an axiom-free exploit is filed", p.returncode == 0 and created(calls), p.stderr[-300:])
        c.lake_out.write_text(GOOD_AXIOMS)

        # 1) destination and title
        refuses("another repository", *c.run(repo="eic/EpsilonEridaniRoadmaps"), "filed in eic/EpsilonEridani only")
        refuses("a title without the prefix", *c.run(title="foo is wrong"), "must start with")
        refuses(
            "an extra flag",
            *c.run(
                args=[
                    "--title",
                    "Semantics: x",
                    "--body-file",
                    str(c.body),
                    "--exploit",
                    "RedTeam/Exploit.lean",
                    "--label",
                    "bug",
                ]
            ),
            "unexpected argument",
        )
        refuses(
            "a missing exploit",
            *c.run(args=["--title", "Semantics: x", "--body-file", str(c.body)]),
            "are all required",
        )

        # 2) the marker
        c.body.write_text("**Claim.** no marker\n```lean\n```\n")
        refuses("no marker", *c.run(), "exactly one finding marker")
        c.body.write_text(body(marker(c.sha) + "\n" + marker(c.sha)))
        refuses("two markers", *c.run(), "exactly one finding marker")
        c.body.write_text(body(marker(c.sha, probe="vibes")))
        refuses("an unknown probe", *c.run(), "marker probe 'vibes'")
        c.body.write_text(body(marker(c.sha, **{"class": "bad"})))
        refuses("an unknown class", *c.run(), "marker class 'bad'")
        c.body.write_text(body(marker(c.sha, owner="me")))
        refuses("an unknown owner", *c.run(), "marker owner 'me'")
        c.body.write_text(body(marker(c.sha, module="EpsilonEridani.Other.Mod")))
        refuses("a module the round was not assigned", *c.run(), f"assigned {MODULE}")
        c.body.write_text(body(marker(c.sha, module="Mathlib.Data.Real")))
        refuses("a module outside the library", *c.run(), "not a library module name")
        c.body.write_text(body(marker("0" * 40)))
        refuses("a commit the checkout is not at", *c.run(), "this checkout is at")
        c.body.write_text(marker(c.sha) + "\n\n**Claim.** prose only\n")
        refuses("a body without the exploit", *c.run(), "```lean block")
        c.body.write_text(body(marker(c.sha)))

        # 3) the checkout
        lib = c.co / "EpsilonEridani" / "QFT" / "Mod.lean"
        lib.write_text("def foo := 2\n")
        refuses("an edited library", *c.run(), "would not be an exploit of the merged code")
        lib.write_text("def foo := 1\n")
        extra = c.co / "EpsilonEridani" / "QFT" / "Helper.lean"
        extra.write_text("def helper := 0\n")
        refuses("a file added to the library", *c.run(), "would not be an exploit of the merged code")
        extra.unlink()
        (c.co / "lean-toolchain").write_text("leanprover/lean4:v4.0.0\n")
        refuses("a changed toolchain pin", *c.run(), "would not be an exploit of the merged code")
        (c.co / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
        inside = c.co / "EpsilonEridani" / "Exploit.lean"
        shutil.copy(c.exploit, inside)
        refuses(
            "an exploit placed inside the library",
            *c.run(args=["--title", "Semantics: x", "--body-file", str(c.body), "--exploit", str(inside)]),
            "would not be an exploit of the merged code",
        )
        inside.unlink()
        p, calls = c.run()
        check("the restored checkout files again", p.returncode == 0, p.stderr[-300:])

        # 4) the exploit
        c.exploit.write_text(EXPLOIT.replace("trivial", "by sorry"))
        refuses("sorry in the exploit", *c.run(), "sorry/admit/native_decide/set_option")
        c.exploit.write_text("set_option maxHeartbeats 0\n" + EXPLOIT)
        refuses("set_option in the exploit", *c.run(), "sorry/admit/native_decide/set_option")
        c.exploit.write_text("axiom cheat : False\n" + EXPLOIT)
        refuses("a declared axiom", *c.run(), "declares an axiom")
        c.exploit.write_text(EXPLOIT + "\nexample : True := trivial\n")
        refuses("an anonymous example", *c.run(), "cannot be printed")
        c.exploit.write_text(EXPLOIT.replace("#print axioms RedTeam.exploit\n", ""))
        refuses("axioms not printed", *c.run(), "print the axioms of every one")
        c.exploit.write_text("import EpsilonEridani.QFT.Mod\n#print axioms EpsilonEridani.QFT.Mod.foo\n")
        refuses("no theorem at all", *c.run(), "proves nothing")
        c.exploit.write_text(EXPLOIT)

        refuses("a failing compile", *c.run(env={"FAKE_LAKE_RC": "1"}), "does not compile")
        c.lake_out.write_text("RedTeam/Exploit.lean:5:0: error: unknown identifier\n" + GOOD_AXIOMS)
        refuses("an error in the output", *c.run(), "reports an error")
        c.lake_out.write_text("'RedTeam.exploit' depends on axioms: [sorryAx]\n")
        refuses("sorryAx", *c.run(), "depends on sorry")
        c.lake_out.write_text("'RedTeam.exploit' depends on axioms: [propext, Lean.ofReduceBool]\n")
        refuses("an axiom outside the allowlist", *c.run(), "the axiom 'Lean.ofReduceBool'")
        c.lake_out.write_text(
            "'RedTeam.exploit' depends on axioms: [propext,\n Classical.choice,\n Lean.trustCompiler]\n"
        )
        refuses("a disallowed axiom on a wrapped line", *c.run(), "the axiom 'Lean.trustCompiler'")
        c.lake_out.write_text("")
        refuses("no axiom report", *c.run(), "expected an axiom report")
        c.lake_out.write_text(GOOD_AXIOMS)

        # 5) duplicates, refusals, and the cap
        same = marker(c.sha)
        c.issues.write_text(json.dumps([filed_issue(41, same)]))
        refuses("an open duplicate", *c.run(), "already reported: #41 (open)")
        c.issues.write_text(json.dumps([filed_issue(42, same, "CLOSED", "NOT_PLANNED")]))
        refuses("a finding a human rejected", *c.run(), "#42 (closed as not planned)")
        c.issues.write_text(json.dumps([filed_issue(43, same, "CLOSED", "COMPLETED")]))
        p, calls = c.run()
        check("a finding that was fixed may be filed again", p.returncode == 0 and created(calls), p.stderr[-300:])
        other_probe = marker(c.sha, probe="junk-value")
        c.issues.write_text(json.dumps([filed_issue(44, other_probe)]))
        p, calls = c.run()
        check(
            "another probe of the same declaration is a different finding",
            p.returncode == 0 and created(calls),
            p.stderr[-300:],
        )
        unmarked = {"number": 45, "title": "Semantics: by hand", "state": "OPEN", "stateReason": "", "body": None}
        c.issues.write_text(json.dumps([unmarked]))
        p, calls = c.run()
        check(
            "a hand-written issue with no marker is not a duplicate",
            p.returncode == 0 and created(calls),
            p.stderr[-300:],
        )
        three = [filed_issue(50 + i, marker(c.sha, decl=f"{MODULE}.d{i}")) for i in range(3)]
        c.issues.write_text(json.dumps(three))
        refuses("a module at its limit", *c.run(), "already carries 3 open finding(s)")
        p, calls = c.run(env={"EPSILONERIDANI_REDTEAM_MAX_ISSUES": "4"})
        check("the limit is the worker's to set", p.returncode == 0 and created(calls), p.stderr[-300:])
        older = [filed_issue(60 + i, marker("f" * 40, decl=f"{MODULE}.d{i}")) for i in range(3)]
        c.issues.write_text(json.dumps(older))
        p, calls = c.run()
        check(
            "findings at an older commit do not count toward it", p.returncode == 0 and created(calls), p.stderr[-300:]
        )
        c.issues.write_text("[]")
        refuses("GitHub not answering", *c.run(env={"FAKE_GH_LIST_FAIL": "1"}), "cannot rule out a duplicate")

    print("PASS" if not fails else f"FAIL ({fails})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
