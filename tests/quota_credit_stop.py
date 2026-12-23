#!/usr/bin/env python3
"""Spend a credits-enabled account's windows to the limit without running on into credits.

The launch guard (CLAUDE_CREDIT_GUARD_PCT) only acts when a round starts, so its margin has to cover
whatever the rounds already running spend after it closes. On 2026-12-23 one account's session went
from 80% to 100% in about twenty minutes, and on into credits, after one worker launched on a 26-minute-old
cached reading of 80% while the spend journal had said 100% for six minutes. Pinned:

  1. A permissive endpoint verdict gives way to a NEWER spend-journal reading, window by window (the
     guard then sees the journal's figure); an older journal reading does not override it.
  2. CreditStop is inert unless the account spends credits and the operator has not allowed that, and
     a malformed usage file leaves it inert rather than raising.
  3. CreditStop stops on the run's own live rate-limit readings at CLAUDE_CREDIT_STOP_PCT, and on the
     account's journal (a sibling's spend); a window that has already reset says nothing, and the
     overall weekly says nothing to a worker with a scoped weekly cap or none.
  4. CreditWatch stops the whole process tree, and only when the stop says so; the SIGTERM grace covers
     every process in the tree, not just the root.
  5. An agent run whose live rate-limit events cross the line is stopped and reports why; so is a
     review-engine run (run_to_logfile) through the account journal. A stopped run never reports 0.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import epsiloneridani_worker as tc  # noqa: E402

quota = tc.quota
agents = tc.agents
fails = 0


def check(name, got, expect):
    global fails
    ok = got == expect
    print(f"[{'OK ' if ok else 'XX '}] {name}: {got!r}")
    if not ok:
        print(f"      expected: {expect!r}")
        fails += 1


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie is gone for our purposes
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


ENV_KEYS = (
    "CLAUDE_CONFIG_DIR",
    "EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR",
    "EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE",
    "EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP",
    "EPSILONERIDANI_CLAUDE_ALLOW_CREDITS",
    "EPSILONERIDANI_STREAM",
)
root = Path(tempfile.mkdtemp(prefix="epsiloneridani-credit-stop-"))
saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
saved_http = quota._http_get_json
saved_tick, saved_poll = agents.CreditWatch.TICK_S, quota.CLAUDE_CREDIT_STOP_POLL_S
try:
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ["EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR"] = str(root / "accounts")
    agents.CreditWatch.TICK_S = 0.1
    quota.CLAUDE_CREDIT_STOP_POLL_S = 0.0

    src = root / "logins" / "worker01"
    src.mkdir(parents=True)
    (src / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "acct-01"}}))
    home = root / "homes" / "worker01"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".epsiloneridani-creds-source").write_text(str(src))
    q = quota.Quota(SimpleNamespace(home=home, quota_cache=home / "cache"))
    journal = quota.claude_spend_journal(home)

    now = time.time()
    five_reset = now + 2.5 * 3600  # elapsed 50%
    week_reset = now + 3.5 * 86400

    def iso(ts):
        return datetime.fromtimestamp(ts, UTC).isoformat()

    def payload(five, week, *, credits=True):
        p = {
            "five_hour": {"utilization": five, "resets_at": iso(five_reset)},
            "seven_day": {"utilization": week, "resets_at": iso(week_reset)},
        }
        if credits:
            p["extra_usage"] = {"is_enabled": True}
        return p

    def line(seen, five, week, *, five_resets=five_reset):
        return {
            "ts": seen + 1,
            "label": "agent-claude",
            "rc": 0,
            "spend": None,
            "rate_limits": {
                "five_hour": {"status": "allowed", "utilization": five, "resetsAt": five_resets, "seen": seen},
                "seven_day": {"status": "allowed", "utilization": week, "resetsAt": week_reset, "seen": seen},
            },
        }

    def write_journal(*entries):
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("".join(json.dumps(e) + "\n" for e in entries))

    def reset_state():
        q._forget_raw("claude")
        shared = q._shared_usage_paths()[0]
        for p in (journal, shared, shared.with_name(quota.CLAUDE_USAGE_TEMPLATE_FILE)):
            p.unlink(missing_ok=True)

    answer = {"value": (429, None, 3600)}
    quota._http_get_json = lambda *_a, **_k: answer["value"]

    def seed(five, week, *, credits=True):
        """The endpoint answers once (cached from now on), then rate-limits."""
        answer["value"] = (200, payload(five, week, credits=credits), None)
        prov, _ = q._claude_pass("fp", "tok", refresh=True)
        answer["value"] = (429, None, 3600)
        return prov

    print("1) a newer journal reading outranks a permissive endpoint verdict")
    reset_state()
    check("the endpoint's 10% authorizes on its own", seed(10, 10).available, True)
    write_journal(line(time.time(), 0.99, 0.10))  # seen just after the fetch
    time.sleep(0.01)
    prov, _ = q._claude_pass("fp", "tok", refresh=False)
    check("...but the newer journal's 99% withholds the launch", prov.available, False)

    reset_state()
    write_journal(line(time.time() - 60, 0.99, 0.10))  # seen BEFORE the endpoint reading
    seed(10, 10)
    prov, _ = q._claude_pass("fp", "tok", refresh=False)
    check("an older journal reading does not override it", prov.available, True)

    reset_state()
    seed(10, 10)
    write_journal(line(time.time() + 0.001, 0.15, 0.11))
    time.sleep(0.01)
    prov, _ = q._claude_pass("fp", "tok", refresh=False)
    check("a newer journal reading under the guard still authorizes", prov.available, True)
    check("...on its own figure", round(next(w.used for w in prov.windows if w.name == "session")), 15)

    reset_state()
    seed(10, 10)
    t1 = time.time()
    write_journal(
        {"rate_limits": {"seven_day": {"utilization": 0.10, "resetsAt": week_reset, "seen": t1 - 60}}},
        {"rate_limits": {"five_hour": {"utilization": 0.99, "resetsAt": five_reset, "seen": t1 + 0.001}}},
    )
    time.sleep(0.01)
    prov, _ = q._claude_pass("fp", "tok", refresh=False)
    check("per window: a newer session reading counts though the weekly one is older", prov.available, False)
    check("...the session is the journal's", round(next(w.used for w in prov.windows if w.name == "session")), 99)
    check("...the weekly stays the endpoint's", round(next(w.used for w in prov.windows if w.name == "weekly")), 10)

    print("2) CreditStop is inert unless credits would be spent")
    reset_state()
    seed(10, 10, credits=False)
    check("credits disabled: inert", quota.CreditStop(home).enabled, False)
    reset_state()
    check("no payload at all: inert", quota.CreditStop(home).enabled, False)
    seed(10, 10)
    check("credits enabled: armed", quota.CreditStop(home).enabled, True)
    os.environ["EPSILONERIDANI_CLAUDE_ALLOW_CREDITS"] = "1"
    check("credits allowed by the operator: inert", quota.CreditStop(home).enabled, False)
    os.environ.pop("EPSILONERIDANI_CLAUDE_ALLOW_CREDITS")
    check("no home: inert", quota.CreditStop(None).enabled, False)
    template_file = q._shared_usage_paths()[0].with_name(quota.CLAUDE_USAGE_TEMPLATE_FILE)
    for junk in ("[1, 2]", '"text"', "7"):
        reset_state()
        template_file.parent.mkdir(parents=True, exist_ok=True)
        template_file.write_text(junk)
        try:
            enabled = quota.CreditStop(home).enabled
        except Exception as e:  # noqa: BLE001 - the point is that nothing escapes
            enabled = repr(e)
        check(f"a usage file holding {junk}: inert, no exception", enabled, False)

    print("3) live and journal readings")
    reset_state()
    seed(10, 10)
    stop = quota.CreditStop(home)
    t = time.time()

    def live(five, week=0.1, *, resets=five_reset):
        return {
            "five_hour": {"utilization": five, "resetsAt": resets, "seen": t},
            "seven_day": {"utilization": week, "resetsAt": week_reset, "seen": t},
        }

    check("live 90%: run on", stop.reason(live(0.90), now=t), None)
    check("live 97%: stop", "five_hour at 97%" in (stop.reason(live(0.972), now=t) or ""), True)
    check("live weekly 98%: stop", "seven_day at 98%" in (stop.reason(live(0.5, 0.98), now=t) or ""), True)
    check("live 99% of a window already reset: run on", stop.reason(live(0.99, resets=t - 1), now=t), None)
    write_journal(line(t - 600, 0.98, 0.2))
    check("a sibling's journal reading at 98%: stop", "five_hour at 98%" in (stop.reason({}, now=t) or ""), True)
    write_journal(line(t - 600, 0.98, 0.2, five_resets=t - 5))
    check("...not once that window has reset", stop.reason({}, now=t), None)
    write_journal(line(t - 600, 0.98, 0.2), line(t - 60, 0.50, 0.2))
    check("...the newest reading per window counts", stop.reason({}, now=t), None)
    for knob, value in (("EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE", "Fable"), ("EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP", "1")):
        os.environ[knob] = value
        scoped = quota.CreditStop(home)
        write_journal(line(t - 60, 0.50, 0.99))
        check(f"{knob}: the overall weekly does not stop it (live)", scoped.reason(live(0.5, 0.99), now=t), None)
        check(f"{knob}: ...nor through the journal", scoped.reason({}, now=t), None)
        check(f"{knob}: the session still does", "five_hour" in (scoped.reason(live(0.98), now=t) or ""), True)
        os.environ.pop(knob)

    print("4) CreditWatch stops the whole tree, and only when told")

    class Fixed:
        enabled = True

        def __init__(self, answer):
            self.answer = answer

        def reason(self, live=None, now=None):
            return self.answer

    proc = subprocess.Popen(["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True)
    child = int(proc.stdout.readline())
    t0 = time.time()
    with agents.CreditWatch(proc, Fixed("over the line"), "test") as watch:
        proc.wait(timeout=30)
    check("stopped promptly", time.time() - t0 < 10, True)
    check("...says why", watch.reason, "over the line")
    time.sleep(0.2)
    check("...and the child is gone too", alive(child), False)
    proc.stdout.close()

    marker = root / "child-cleaned-up"
    child_py = root / "slow-cleanup.py"
    child_py.write_text(
        "import signal, sys, time\n"
        "def bye(*_):\n"
        "    time.sleep(1.0)\n"
        f"    open({str(marker)!r}, 'w').write('ok')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, bye)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        ["sh", "-c", f"{sys.executable} {child_py} & wait"], stdout=subprocess.PIPE, text=True
    )  # the shell exits at once on SIGTERM; its child takes a second to clean up
    proc.stdout.readline()
    agents.terminate_tree(proc, grace=10)
    check("the grace covers the whole tree: the child finished its cleanup", marker.exists(), True)
    proc.stdout.close()

    proc = subprocess.Popen(["sh", "-c", "sleep 0.5"])
    with agents.CreditWatch(proc, Fixed(None), "test") as watch:
        rc = proc.wait(timeout=30)
    check("no reason: the run finishes on its own", (rc, watch.reason), (0, None))

    print("5) agent and review runs")
    reset_state()
    seed(10, 10)
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "rateLimitType": "five_hour",
            "utilization": 0.98,
            "resetsAt": five_reset,
        },
    }
    script = root / "fake-claude.py"
    script.write_text(f"import sys, time\nprint({json.dumps(json.dumps(event))}, flush=True)\ntime.sleep(60)\n")
    env = {**os.environ, "HOME": str(home)}
    t0 = time.time()
    rc = agents.run_agent_proc(
        [sys.executable, str(script)], env=env, logdir=root / "logs", label="agent-claude", provider="claude"
    )
    check("the agent run is stopped promptly", time.time() - t0 < 20, True)
    check("...with a non-zero exit", rc != 0, True)
    check("...and says why", "five_hour at 98%" in (agents.take_last_credit_stop() or ""), True)
    check("...once", agents.take_last_credit_stop(), None)

    polite = root / "polite-claude.py"
    polite.write_text(
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        f"print({json.dumps(json.dumps(event))}, flush=True)\n"
        "time.sleep(60)\n"
    )
    rc = agents.run_agent_proc(
        [sys.executable, str(polite)], env=env, logdir=root / "logs", label="agent-claude", provider="claude"
    )
    check("an agent that exits 0 on SIGTERM still reports the stop as non-zero", rc, agents.CREDIT_STOP_RC)
    agents.take_last_credit_stop()

    write_journal(line(time.time() - 30, 0.985, 0.2))
    t0 = time.time()
    rc = agents.run_to_logfile(["sleep", "60"], root / "logs" / "review.log", "review #1", credit_home=home)
    check("the review run is stopped through the journal", (rc != 0, time.time() - t0 < 20), (True, True))
    check("...and says why", "five_hour at 98%" in (agents.take_last_credit_stop() or ""), True)
    rc = agents.run_to_logfile(
        ["sh", "-c", "trap 'exit 0' TERM; sleep 60 & wait"], root / "logs" / "review.log", "review #1", credit_home=home
    )
    check("a review that exits 0 on SIGTERM still reports the stop as non-zero", rc, agents.CREDIT_STOP_RC)
    agents.take_last_credit_stop()
    rc = agents.run_to_logfile(["true"], root / "logs" / "review.log", "review #1")
    check("without credit_home nothing watches", (rc, agents.take_last_credit_stop()), (0, None))

    reviewers = tc.work_units._credit_home
    w = SimpleNamespace(cfg=SimpleNamespace(home=home))
    check("a claude review is watched", reviewers(w, "claude"), home)
    check("a codex-only review is not", reviewers(w, "codex"), None)
finally:
    quota._http_get_json = saved_http
    agents.CreditWatch.TICK_S, quota.CLAUDE_CREDIT_STOP_POLL_S = saved_tick, saved_poll
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(root, ignore_errors=True)

print(f"\n{fails} failure(s)")
sys.exit(1 if fails else 0)
