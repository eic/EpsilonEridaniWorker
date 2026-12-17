#!/usr/bin/env python3
"""gh-safe-issue-create files a redteam finding only when it is what it claims to be.

A finding says "the library proves this, and physics says otherwise". The second half is a human's
call. The first is mechanical, and the wrapper is the one place it is checked before the claim reaches
the tracker: the agent's own "it compiled" is not evidence. Each refusal below is a way a finding could
be wrong without anyone lying:

  * the exploit was compiled against a library the agent had edited, committed to, or built and
    then reverted;
  * the marker names a commit, a module or a repository other than the real one;
  * the proof shown in the issue is not the file that was compiled;
  * a theorem in the exploit leans on `sorry` or an axiom outside the allowlist, whatever the file's
    own `#print axioms` lines happen to name;
  * the same declaration and probe is already open, or a human already closed it as not planned, or
    another round filed it at the same moment;
  * the module has collected its share of open findings.

`gh` and `lake` are stubbed on PATH; git is real, in a throwaway repository. The stub `lake` answers
with a canned report, so the part of the wrapper that only Lean can exercise (the axiom check it
appends to the exploit) runs in section 6, against a real toolchain, when
$EPSILONERIDANI_TEST_LEAN_BIN names a directory holding `lean` and `lake`; it is skipped otherwise.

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
# What the stub `lake env lean` prints: the exploit's own `#print axioms` line, then the wrapper's
# appended check, one line per declaration and a closing count. @TAG@ becomes the run's random tag.
OWN_PRINT = "'RedTeam.exploit' depends on axioms: [propext, Classical.choice, Quot.sound]\n"


def report(*decls, own=OWN_PRINT):
    return own + "".join(f"@TAG@ {d}\n" for d in decls) + f"@TAG@ end {len(decls)}\n"


GOOD_AXIOMS = report("theorem RedTeam.exploit [propext, Classical.choice, Quot.sound]")
EXPLOIT = """import EpsilonEridani.QFT.Mod

namespace RedTeam

/-- The bundle admits a target with negative mass squared. -/
theorem exploit : True := trivial

end RedTeam

#print axioms RedTeam.exploit
"""

FAKE_GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
if [[ "$1" == api ]]; then
    [[ "${FAKE_GH_COMPARE:-ahead}" == fail ]] && exit 1
    echo "${FAKE_GH_COMPARE:-ahead}"
    exit 0
fi
if [[ "$1 $2" == "issue list" ]]; then
    if [[ "$*" == *--search* ]]; then
        [[ "${FAKE_GH_LIST_FAIL:-}" == 1 ]] && exit 1
        cat "$FAKE_ISSUES"
    else
        [[ "${FAKE_GH_RECENT_FAIL:-}" == 1 ]] && exit 1
        cat "$FAKE_RECENT"
    fi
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
if [[ "$1 $2" == "issue close" ]]; then
    exit "${FAKE_GH_CLOSE_RC:-0}"
fi
exit 1
"""

FAKE_LAKE = r"""#!/usr/bin/env bash
printf 'lake %s\n' "$*" >> "$FAKE_LOG"
if [[ "$1" == build ]]; then
    exit "${FAKE_LAKE_BUILD_RC:-0}"
fi
file="${!#}"
cp "$file" "$FAKE_COMPILED"
tag="$(grep -oE 'REDTEAM-[0-9]+' "$file" | head -n 1)"
sed "s/@TAG@/$tag/g" "$FAKE_LAKE_OUT"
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


def body(mark, exploit=EXPLOIT):
    return f"{mark}\n\n**Claim.** Lean proves it; physics does not.\n\n```lean\n{exploit}```\n\nRoadmap: none\n"


class Case:
    """One throwaway checkout with stub tools, and a `run` that reports (rc, stderr, what gh was asked)."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.co = self.tmp / "co"
        (self.co / "EpsilonEridani" / "QFT").mkdir(parents=True)
        (self.co / "EpsilonEridani" / "QFT" / "Mod.lean").write_text("def foo := 1\n")
        (self.co / "EpsilonEridani.lean").write_text("import EpsilonEridani.QFT.Mod\n")
        (self.co / "README.md").write_text("the library\n")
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
        self.recent = self.tmp / "recent.json"
        self.recent.write_text("[]")
        self.compiled = self.tmp / "compiled.lean"
        self.lake_out = self.tmp / "lake.out"
        self.lake_out.write_text(GOOD_AXIOMS)
        self.body = self.tmp / "body.md"
        self.body.write_text(body(marker(self.sha)))

    def set_exploit(self, text=EXPLOIT):
        """The exploit file and the issue body that shows it, kept in step as the wrapper requires."""
        self.exploit.write_text(text)
        self.body.write_text(body(marker(self.sha), text))

    def run(self, *, title="Semantics: foo admits a tachyonic target", repo=TARGET, env=None, args=None):
        self.log.write_text("")
        full = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_ISSUES": str(self.issues),
            "FAKE_RECENT": str(self.recent),
            "FAKE_COMPILED": str(self.compiled),
            "FAKE_LAKE_OUT": str(self.lake_out),
            "EPSILONERIDANI_REDTEAM_REPO": TARGET,
            "EPSILONERIDANI_REDTEAM_ASSIGNED": MODULE,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        for k in ("EPSILONERIDANI_BUILD_PREFIX", "EPSILONERIDANI_REDTEAM_MAX_ISSUES", "EPSILONERIDANI_REDTEAM_SHA"):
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


REAL_LIB = """namespace EpsilonEridani.QFT.Mod

def foo : Nat := 1

/-- Stands in for anything unsound a theorem could inherit from an import. -/
axiom unsound : False

end EpsilonEridani.QFT.Mod
"""
REAL_SOUND = """import EpsilonEridani.QFT.Mod

namespace RedTeam

theorem ok : EpsilonEridani.QFT.Mod.foo = 1 := rfl

theorem em (p : Prop) : p ∨ ¬ p := Classical.em p

end RedTeam

#print axioms RedTeam.ok
#print axioms RedTeam.em
"""
# Two theorems and two `#print axioms` lines, both naming the first: the second, behind an attribute
# so that no line of the file starts with `theorem`, is the one that uses the unsound import.
REAL_UNNAMED = """import EpsilonEridani.QFT.Mod

namespace RedTeam

theorem ok : EpsilonEridani.QFT.Mod.foo = 1 := rfl

@[simp] theorem second : False := EpsilonEridani.QFT.Mod.unsound

end RedTeam

#print axioms RedTeam.ok
#print axioms RedTeam.ok
"""
REAL_STALE = """import EpsilonEridani.QFT.Mod

namespace RedTeam

theorem stale : EpsilonEridani.QFT.Mod.foo = 2 := rfl

end RedTeam

#print axioms RedTeam.stale
"""


def real_lean():
    """Section 6: the same wrapper against a real `lake` and `lean`, on a library of one module."""
    bindir = os.environ.get("EPSILONERIDANI_TEST_LEAN_BIN", "")
    print("6) a real toolchain")
    if not bindir or not (Path(bindir) / "lake").exists():
        print("[OK ] skipped without $EPSILONERIDANI_TEST_LEAN_BIN")
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        co = tmp / "co"
        (co / "EpsilonEridani" / "QFT").mkdir(parents=True)
        lib = co / "EpsilonEridani" / "QFT" / "Mod.lean"
        lib.write_text(REAL_LIB)
        (co / "EpsilonEridani.lean").write_text("import EpsilonEridani.QFT.Mod\n")
        (co / "lakefile.toml").write_text('name = "EpsilonEridani"\n\n[[lean_lib]]\nname = "EpsilonEridani"\n')
        (co / ".gitignore").write_text(".lake\n")
        path = f"{bindir}{os.pathsep}{os.environ['PATH']}"
        lake = {**os.environ, "PATH": path}

        def build():
            return subprocess.run(["lake", "build", "EpsilonEridani"], cwd=co, env=lake, capture_output=True, text=True)

        b = build()  # also writes the manifest, which a real checkout has tracked
        check("the one-module library builds", b.returncode == 0, (b.stdout + b.stderr)[-400:])
        git(co, "init", "-q")
        git(co, "add", "-A")
        git(co, "commit", "-q", "-m", "library")
        sha = git(co, "rev-parse", "HEAD")
        (co / "RedTeam").mkdir()
        exploit = co / "RedTeam" / "Exploit.lean"
        bin_ = tmp / "bin"
        bin_.mkdir()
        (bin_ / "gh").write_text(FAKE_GH)
        (bin_ / "gh").chmod(0o755)
        log, issues, recent, bodyf = tmp / "calls.log", tmp / "issues.json", tmp / "recent.json", tmp / "body.md"
        issues.write_text("[]")
        recent.write_text("[]")

        def run(text):
            exploit.write_text(text)
            bodyf.write_text(body(marker(sha), text))
            log.write_text("")
            env = {
                **os.environ,
                "PATH": f"{bin_}{os.pathsep}{path}",
                "FAKE_LOG": str(log),
                "FAKE_ISSUES": str(issues),
                "FAKE_RECENT": str(recent),
                "EPSILONERIDANI_REDTEAM_REPO": TARGET,
                "EPSILONERIDANI_REDTEAM_ASSIGNED": MODULE,
                "EPSILONERIDANI_REDTEAM_SHA": sha,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
            }
            env.pop("EPSILONERIDANI_BUILD_PREFIX", None)
            argv = ["--title", "Semantics: foo", "--body-file", str(bodyf), "--exploit", "RedTeam/Exploit.lean"]
            p = subprocess.run([str(WRAPPER), *argv], cwd=co, capture_output=True, text=True, env=env)
            return p, log.read_text().splitlines()

        p, calls = run(REAL_SOUND)
        check("real: a sound exploit is filed", p.returncode == 0 and created(calls), p.stderr[-600:])
        # Lean lists `second` and the lemma `@[simp]` derives from it in no fixed order; either names it.
        p, calls = run(REAL_UNNAMED)
        refuses(
            "real: a theorem the file's own axiom lines never named",
            p,
            calls,
            "in the exploit depends on the axiom 'EpsilonEridani.QFT.Mod.unsound'",
        )
        check("real: and the theorem is named", "'RedTeam.second" in p.stderr, p.stderr[-300:])
        # Edit the library, build it, put the source back: the status is clean and HEAD has not moved,
        # but the compiled library still says foo = 2. Only rebuilding the import shows it.
        lib.write_text(REAL_LIB.replace(":= 1", ":= 2"))
        b = build()
        check("real: the edited library builds", b.returncode == 0, (b.stdout + b.stderr)[-400:])
        lib.write_text(REAL_LIB)
        refuses("real: an exploit of a library that was built and then reverted", *run(REAL_STALE), "does not compile")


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
        compiles = [x for x in calls if x.startswith("lake env lean ")]
        builds = [x for x in calls if x.startswith("lake build ")]
        check("the exploit's imports are rebuilt first", builds == ["lake build EpsilonEridani.QFT.Mod"], builds)
        check("then the exploit is compiled, once", len(compiles) == 1 and "/RedTeam/" in compiles[0], compiles)
        check(
            "in that order, and before anything is filed",
            calls.index(builds[0]) < calls.index(compiles[0]) < calls.index(created(calls)[0]),
        )
        compiled = c.compiled.read_text()
        check(
            "what is compiled is the exploit, unchanged, on its own lines",
            compiled.startswith("import Lean.Elab.Command " + EXPLOIT),
            compiled[:200],
        )
        check("followed by the wrapper's own axiom check", "Lean.collectAxioms" in compiled.replace(EXPLOIT, ""))
        check("which is not left behind", not list((c.co / "RedTeam").glob(".redteam-check-*")))
        check(
            "GitHub was asked whether HEAD is on main", any(x.startswith(f"api repos/{TARGET}/compare/") for x in calls)
        )

        p, calls = c.run(env={"FAKE_GH_LABEL_FAIL": "1"})
        check(
            "missing labels do not lose the finding",
            p.returncode == 0 and len(created(calls)) == 2 and "--label" not in created(calls)[1],
            p.stderr[-300:],
        )

        p, calls = c.run(env={"EPSILONERIDANI_BUILD_PREFIX": "env BUILDHOST=1"})
        check("the build prefix wraps the compile", p.returncode == 0, p.stderr[-300:])
        # A quoted word is one word, as it is where the worker renders the prefix into the prompt. Split
        # on blanks instead, `env` would be asked to run a program called `words'`.
        p, calls = c.run(env={"EPSILONERIDANI_BUILD_PREFIX": "env 'BUILDHOST=two words' X=1"})
        check("a quoted word in the prefix stays one word", p.returncode == 0 and created(calls), p.stderr[-300:])
        refuses(
            "a prefix that is not a shell word list",
            *c.run(env={"EPSILONERIDANI_BUILD_PREFIX": "env 'unterminated"}),
            "not a valid shell word list",
        )

        c.lake_out.write_text(
            report("theorem RedTeam.exploit []", own="'RedTeam.exploit' does not depend on any axioms\n")
        )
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
        # The file compiled proves `True`; the body shows a different, more interesting proof.
        c.body.write_text(body(marker(c.sha), EXPLOIT.replace("True := trivial", "False := library_is_broken")))
        refuses("a body showing another proof than the one compiled", *c.run(), "is the file being compiled")
        c.body.write_text(body(marker(c.sha), EXPLOIT.split("namespace")[0]))
        refuses("a body showing only part of the file", *c.run(), "is the file being compiled")
        c.body.write_text(body(marker(c.sha), EXPLOIT.replace("\n\n", "  \n\n") + "\n\n"))
        p, calls = c.run()
        check("trailing blanks are not a difference", p.returncode == 0 and created(calls), p.stderr[-300:])
        c.body.write_text(body(marker(c.sha)) + "\nA second block, for illustration:\n\n```lean\n#check 1\n```\n")
        p, calls = c.run()
        check("other code blocks may sit beside it", p.returncode == 0 and created(calls), p.stderr[-300:])
        c.body.write_text(body(marker(c.sha)))

        # 3) the checkout
        dirty = "would not be an exploit of the merged code"
        lib = c.co / "EpsilonEridani" / "QFT" / "Mod.lean"
        lib.write_text("def foo := 2\n")
        refuses("an edited library", *c.run(), dirty)
        lib.write_text("def foo := 1\n")
        root = c.co / "EpsilonEridani.lean"
        root.write_text("import EpsilonEridani.QFT.Mod\ndef smuggled := 0\n")
        refuses("an edited root module", *c.run(), dirty)
        root.write_text("import EpsilonEridani.QFT.Mod\n")
        (c.co / "README.md").write_text("edited\n")
        refuses("any tracked file edited", *c.run(), dirty)
        (c.co / "README.md").write_text("the library\n")
        extra = c.co / "EpsilonEridani" / "QFT" / "Helper.lean"
        extra.write_text("def helper := 0\n")
        refuses("a file added to the library", *c.run(), dirty)
        extra.unlink()
        (c.co / "lean-toolchain").write_text("leanprover/lean4:v4.0.0\n")
        refuses("a changed toolchain pin", *c.run(), dirty)
        (c.co / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
        (c.co / "lakefile.toml").write_text("name = 'x'\n")
        refuses("a lakefile added", *c.run(), dirty)
        (c.co / "lakefile.toml").unlink()
        inside = c.co / "EpsilonEridani" / "Exploit.lean"
        shutil.copy(c.exploit, inside)
        refuses(
            "an exploit placed inside the library",
            *c.run(args=["--title", "Semantics: x", "--body-file", str(c.body), "--exploit", str(inside)]),
            dirty,
        )
        inside.unlink()
        p, calls = c.run()
        check("the restored checkout files again", p.returncode == 0, p.stderr[-300:])

        # A commit made in the checkout: the marker can name it and the status is clean, so neither
        # shows that it was never merged. The worker's own record of the commit does, and GitHub does.
        lib.write_text("def foo := 2\n")
        git(c.co, "commit", "-q", "-am", "an edit, committed")
        local = git(c.co, "rev-parse", "HEAD")
        c.body.write_text(body(marker(local)))
        refuses(
            "a local commit, against the commit the worker checked out",
            *c.run(env={"EPSILONERIDANI_REDTEAM_SHA": c.sha}),
            f"this round audits {c.sha}",
        )
        refuses(
            "a local commit, GitHub not knowing it",
            *c.run(env={"FAKE_GH_COMPARE": "fail"}),
            "cannot confirm with GitHub",
        )
        refuses("a commit off main", *c.run(env={"FAKE_GH_COMPARE": "diverged"}), "is not on eic/EpsilonEridani's main")
        git(c.co, "reset", "-q", "--hard", c.sha)
        c.body.write_text(body(marker(c.sha)))
        p, calls = c.run(env={"EPSILONERIDANI_REDTEAM_SHA": c.sha})
        check(
            "the commit the worker checked out is filed against", p.returncode == 0 and created(calls), p.stderr[-300:]
        )
        check("with no question to GitHub about it", not any(x.startswith("api ") for x in calls), calls)
        p, calls = c.run(env={"FAKE_GH_COMPARE": "identical"})
        check("main's own head is on main", p.returncode == 0 and created(calls), p.stderr[-300:])

        # 4) the exploit
        c.set_exploit(EXPLOIT.replace("trivial", "by sorry"))
        refuses("sorry in the exploit", *c.run(), "sorry/admit/native_decide/set_option")
        c.set_exploit("set_option maxHeartbeats 0\n" + EXPLOIT)
        refuses("set_option in the exploit", *c.run(), "sorry/admit/native_decide/set_option")
        c.set_exploit("axiom cheat : False\n" + EXPLOIT)
        refuses("a declared axiom", *c.run(), "declares an axiom")
        c.set_exploit(EXPLOIT + "\nexample : True := trivial\n")
        refuses("an anonymous example", *c.run(), "name each statement")
        c.set_exploit(EXPLOIT.replace("import EpsilonEridani.QFT.Mod\n", "import Mathlib\n"))
        refuses("an exploit that imports nothing from the library", *c.run(), "imports nothing from the library")
        c.set_exploit("import EpsilonEridani.QFT.Mod\nimport EpsilonEridani\n" + EXPLOIT.split("\n", 1)[1])
        p, calls = c.run()
        check(
            "every library import is rebuilt",
            "lake build EpsilonEridani EpsilonEridani.QFT.Mod" in calls and p.returncode == 0,
            [x for x in calls if x.startswith("lake build")],
        )
        c.set_exploit()

        refuses("a library that does not build", *c.run(env={"FAKE_LAKE_BUILD_RC": "1"}), "does not build at")
        refuses("a failing compile", *c.run(env={"FAKE_LAKE_RC": "1"}), "does not compile")
        c.lake_out.write_text("RedTeam/Exploit.lean:5:0: error: unknown identifier\n" + GOOD_AXIOMS)
        refuses("an error in the output", *c.run(), "reports an error")
        c.lake_out.write_text(report("theorem RedTeam.exploit [sorryAx]"))
        refuses("sorryAx", *c.run(), "depends on sorry")
        c.lake_out.write_text(report("theorem RedTeam.exploit [propext, Lean.ofReduceBool]"))
        refuses("an axiom outside the allowlist", *c.run(), "depends on the axiom 'Lean.ofReduceBool'")
        # The file prints the axioms of its first theorem, twice. A count of `#print axioms` lines is
        # satisfied; the second theorem is the one that leans on something it should not.
        c.lake_out.write_text(
            report(
                "theorem RedTeam.exploit [propext, Classical.choice, Quot.sound]",
                "theorem RedTeam.second [propext, EpsilonEridani.QFT.Mod.unsound]",
                own=OWN_PRINT * 2,
            )
        )
        refuses(
            "a theorem the file's own axiom lines never named",
            *c.run(),
            "'RedTeam.second' in the exploit depends on the axiom 'EpsilonEridani.QFT.Mod.unsound'",
        )
        c.lake_out.write_text(
            report(
                "theorem RedTeam.exploit [RedTeam.exploit._native.ax]",
                "axiom RedTeam.exploit._native.ax [RedTeam.exploit._native.ax]",
            )
        )
        refuses("an axiom a tactic declared", *c.run(), "declares the axiom 'RedTeam.exploit._native.ax'")
        c.lake_out.write_text(report("other RedTeam.aDef []"))
        refuses("no theorem at all", *c.run(), "proves nothing")
        c.lake_out.write_text(OWN_PRINT)
        refuses("no report from Lean", *c.run(), "did not report the axioms")
        c.lake_out.write_text(OWN_PRINT + "REDTEAM-1 theorem RedTeam.exploit []\nREDTEAM-1 end 1\n")
        refuses("a report the exploit printed for itself", *c.run(), "did not report the axioms")
        c.lake_out.write_text(GOOD_AXIOMS.rsplit("@TAG@ end", 1)[0])
        refuses("a report cut short", *c.run(), "did not report the axioms")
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
        # A full page is not known to be the whole list: an older refusal could be past its end.
        c.issues.write_text(
            json.dumps(
                [
                    filed_issue(2000 + i, marker(c.sha, module="EpsilonEridani.Other", decl=f"Other.d{i}"))
                    for i in range(1000)
                ]
            )
        )
        refuses("a listing that reaches its limit", *c.run(), "may be cut short")
        c.issues.write_text(
            json.dumps(
                [
                    filed_issue(2000 + i, marker(c.sha, module="EpsilonEridani.Other", decl=f"Other.d{i}"))
                    for i in range(999)
                ]
            )
        )
        p, calls = c.run()
        check("a listing just under it is read in full", p.returncode == 0 and created(calls), p.stderr[-300:])
        c.issues.write_text("[]")

        # Two rounds at the same moment: both pass the check above, both file. The check is made again
        # once the issue has a number (the stub files #999), and the later of the two withdraws.
        def closed(calls):
            return [x for x in calls if x.startswith("issue close")]

        c.recent.write_text(json.dumps([filed_issue(999, same), filed_issue(998, same)]))
        p, calls = c.run()
        check("the later of two concurrent findings is filed, then closed", created(calls) and closed(calls), calls)
        check(
            "it closes its own issue, naming the earlier one",
            "issue close 999" in closed(calls)[0] and "#998" in closed(calls)[0],
        )
        check(
            "and reports that it did not stand",
            p.returncode == 1 and "closed it again" in p.stderr and not p.stdout.strip(),
        )
        c.recent.write_text(json.dumps([filed_issue(999, same), filed_issue(1000, same)]))
        p, calls = c.run()
        check(
            "the earlier of the two stands",
            p.returncode == 0 and not closed(calls) and p.stdout.strip(),
            p.stderr[-300:],
        )
        c.recent.write_text(json.dumps([filed_issue(999, same), filed_issue(998, other_probe)]))
        p, calls = c.run()
        check("a concurrent finding of another probe is not a duplicate", p.returncode == 0 and not closed(calls))
        c.recent.write_text(
            json.dumps([filed_issue(999, same)] + [filed_issue(990 + i, t["body"]) for i, t in enumerate(three)])
        )
        p, calls = c.run()
        check(
            "concurrent findings past the module's limit: the last one closes",
            p.returncode == 1 and closed(calls),
            calls,
        )
        p, calls = c.run(env={"FAKE_GH_CLOSE_RC": "1"})
        check(
            "a close that fails leaves the issue reported as filed",
            p.returncode == 0 and p.stdout.strip() and "could not be" in p.stderr,
            p.stderr[-300:],
        )
        p, calls = c.run(env={"FAKE_GH_RECENT_FAIL": "1"})
        check(
            "a second look that fails does not lose the finding",
            p.returncode == 0 and p.stdout.strip() and "could not check" in p.stderr,
            p.stderr[-300:],
        )
        c.recent.write_text("[]")

    real_lean()

    print("PASS" if not fails else f"FAIL ({fails})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
