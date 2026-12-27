#!/usr/bin/env python3
"""$EPSILONERIDANI_SEARCH_MCP names an MCP config file whose servers (declaration search, e.g. Loogle
and LeanExplore) the authoring agent is given. It is an opt-in for testing, so this harness pins:

  1. Unset (the default), the Claude and Codex host argv and every shipped prompt are what they were:
     nothing changes for a worker that does not opt in.
  2. Set, a Claude host round gets `--mcp-config FILE --strict-mcp-config` after its other flags, and
     a Codex host round gets one `-c mcp_servers.NAME.…` pair per field, before the prompt.
  3. Set, the two authoring prompts that tell the agent to look for existing declarations name the
     servers; the other shipped prompts do not change.
  4. A Bubble round gets neither the note nor the servers.
  5. A value the worker cannot use fails with the variable named: a relative path, a missing file,
     text that is not JSON, no servers, a bad server name, a server without a command.
  6. Providers that are not given the servers keep their argv.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
import epsiloneridani_worker as tc

agents = tc.agents
PROMPTS = tc.paths.HERE / "prompts"
ENV = agents.SEARCH_MCP_ENV
NOTED = {"roadmap.md", "fix.md"}
SUBS = dict(
    PR=7,
    AGENT="Claude Code",
    BIN="/bin",
    ONLY="A",
    SKIP="none",
    CLAIMED="none",
    FORK="f",
    WORKERID="w",
    ROADMAP_DIR="/r",
    REVIEW_DIR="/v",
    RUBRICS="/u",
    SOURCE_GUIDANCE="",
    REVIEW_DIGEST="",
    LOCAL_REVIEW="",
    MODULE="EpsilonEridani.Some.Module",
    SHA="0" * 40,
    KNOWN="  none",
)
SERVERS = {
    "loogle": {"command": "/opt/tools/lean-lsp-mcp", "args": ["--disable-tools", "lean_build,lean_run_code"]},
    "leanexplore": {
        "command": "/opt/tools/lean-explore",
        "args": ["mcp", "serve", "--backend", "local", "--data-dir", "/srv/index dir"],
        "env": {"HF_HUB_OFFLINE": "1"},
    },
}

fails = 0


def check(name, ok, detail=""):
    global fails
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + ("" if ok else f"  {detail}"))
    fails += not ok


def setenv(value):
    if value is None:
        os.environ.pop(ENV, None)
    else:
        os.environ[ENV] = str(value)


def render(path, bubble=False):
    return agents.fill_prompt(path, **SUBS, **agents.build_prompt_subs(bubble))


def argv(provider, prompt="PROMPT"):
    return agents.host_agent_argv(prompt, provider)[0]


def dies(value, what):
    setenv(value)
    try:
        agents.search_mcp_servers()
    except tc.config.Die as e:
        check(f"{what} fails with the variable named", ENV in str(e), str(e))
    else:
        check(f"{what} fails", False, "no Die raised")


def main():
    os.environ.pop(agents.BUILD_PREFIX_ENV, None)
    prompts = sorted(PROMPTS.glob("*.md"))
    tmp = Path(tempfile.mkdtemp(prefix="search-mcp-"))
    config = tmp / "search.json"
    config.write_text(json.dumps({"mcpServers": SERVERS}))

    print("1) unset changes nothing")
    setenv(None)
    off = {p.name: render(p) for p in prompts}
    claude_off, codex_off = argv("claude"), argv("codex")
    check("no helper result", agents.search_mcp_servers() is None)
    check("claude argv has no MCP flag", not any("mcp" in a for a in claude_off), claude_off)
    check("codex argv has no MCP override", not any("mcp_servers" in a for a in codex_off), codex_off)
    for p in prompts:
        check(f"{p.name} has no note", "Declaration search" not in off[p.name])
    setenv("   ")
    check("blank counts as unset", agents.search_mcp_servers() is None)

    print("2) set: the agent CLIs get the servers")
    setenv(config)
    claude_on, codex_on = argv("claude"), argv("codex")
    check(
        "claude gets exactly these servers",
        claude_on == [*claude_off, "--mcp-config", str(config), "--strict-mcp-config"],
        claude_on,
    )
    rest, skip = [], False
    for i, a in enumerate(codex_on):
        if skip:
            skip = False
        elif a == "-c" and "mcp_servers" in codex_on[i + 1]:
            skip = True
        else:
            rest.append(a)
    check("codex keeps its other arguments, in order", rest == codex_off, rest)
    check("codex prompt stays last", codex_on[-1] == "PROMPT")
    pairs = [codex_on[i + 1] for i, a in enumerate(codex_on) if a == "-c" and "mcp_servers" in codex_on[i + 1]]
    check(
        "codex gets command, args and env",
        pairs
        == [
            'mcp_servers.loogle.command="/opt/tools/lean-lsp-mcp"',
            'mcp_servers.loogle.args=["--disable-tools", "lean_build,lean_run_code"]',
            'mcp_servers.leanexplore.command="/opt/tools/lean-explore"',
            'mcp_servers.leanexplore.args=["mcp", "serve", "--backend", "local", "--data-dir", "/srv/index dir"]',
            'mcp_servers.leanexplore.env={ "HF_HUB_OFFLINE" = "1" }',
        ],
        pairs,
    )
    try:
        import tomllib

        parsed = [tomllib.loads(pair) for pair in pairs]
        check(
            "each codex override is valid TOML",
            parsed[-1]["mcp_servers"]["leanexplore"]["env"] == SERVERS["leanexplore"]["env"],
        )
    except Exception as e:  # noqa: BLE001 - any parse failure is the finding
        check("each codex override is valid TOML", False, repr(e))
    check("the binary preflight (empty prompt) still builds", argv("claude", "")[1] == "-p")

    print("3) set: the authoring prompts name the servers")
    for p in prompts:
        out = render(p)
        if p.name in NOTED:
            check(f"{p.name} names both servers", "from the servers `loogle`, `leanexplore`" in out)
            check(
                f"{p.name} is otherwise unchanged",
                out.replace(agents.search_prompt_subs()["SEARCH_NOTE"], "") == off[p.name],
            )
            check(f"{p.name} keeps grep as the check", "confirm the declaration with `grep` or `#check`" in out)
        else:
            check(f"{p.name} is unchanged", out == off[p.name])

    print("4) bubble ignores it")
    for name in sorted(NOTED):
        check(f"{name} in a bubble round has no note", render(PROMPTS / name, bubble=True) == off[name])
    inner = agents.agent_inner_cmd("claude")
    check("bubble claude command has no MCP flag", "mcp" not in inner, inner)

    print("5) a value the worker cannot use fails the round")
    dies("search.json", "a relative path")
    dies(tmp / "missing.json", "a missing file")
    (tmp / "bad.json").write_text("{not json")
    dies(tmp / "bad.json", "text that is not JSON")
    (tmp / "list.json").write_text("[]")
    dies(tmp / "list.json", "a JSON list")
    (tmp / "empty.json").write_text(json.dumps({"mcpServers": {}}))
    dies(tmp / "empty.json", "no servers")
    (tmp / "name.json").write_text(json.dumps({"mcpServers": {"a.b": {"command": "x"}}}))
    dies(tmp / "name.json", "a server name with a dot")
    (tmp / "http.json").write_text(json.dumps({"mcpServers": {"web": {"type": "http", "url": "https://example.com"}}}))
    dies(tmp / "http.json", "a server without a command")
    (tmp / "args.json").write_text(json.dumps({"mcpServers": {"a": {"command": "x", "args": "one two"}}}))
    dies(tmp / "args.json", "args that are not a list")
    (tmp / "env.json").write_text(json.dumps({"mcpServers": {"a": {"command": "x", "env": {"N": 1}}}}))
    dies(tmp / "env.json", "an env value that is not a string")

    print("6) other providers keep their argv")
    setenv(None)
    kiro_off = argv("kiro")
    setenv(config)
    check("kiro argv is unchanged", argv("kiro") == kiro_off)

    print("7) other providers keep their prompts, and never read the variable")
    for provider in ("kiro", "gemini", "local"):
        setenv(config)
        # "local" as a profile name needs an endpoint file to resolve, so it is given as a provider.
        subs = agents.search_prompt_subs if provider == "local" else agents.build_prompt_subs
        note = (subs(provider=provider) if provider == "local" else subs(profile=provider))["SEARCH_NOTE"]
        check(f"{provider} prompt has no note", note == "", note)
        setenv(tmp / "missing.json")
        try:
            check(
                f"{provider} round survives a missing file",
                agents.search_prompt_subs(provider=provider) == {"SEARCH_NOTE": ""},
            )
        except tc.config.Die as e:
            check(f"{provider} round survives a missing file", False, str(e))
    setenv(config)
    for provider in ("claude", "codex"):
        check(
            f"{provider} prompt has the note", "`loogle`" in agents.build_prompt_subs(profile=provider)["SEARCH_NOTE"]
        )
    src = (HERE.parent / "epsiloneridani_worker" / "work_units.py").read_text()
    check(
        "every host prompt is rendered for its provider",
        src.count("**build_prompt_subs(") - src.count("**build_prompt_subs(bubble=True)")
        == src.count("build_prompt_subs(bubble, _effective_authoring_profile(opts)),")
        + src.count("build_prompt_subs(profile=_effective_authoring_profile(opts)),"),
    )

    print("8) codex overrides stay valid TOML for any string")
    odd = {
        "command": '/opt/\U0001d49c/se"arch',
        "args": ["a\\b\n\t", "\x7f\x01\u00e9"],
        "env": {"K\U0001f600": "v\x7f"},
    }
    pairs = agents._codex_mcp_overrides({"odd": odd})[1::2]
    try:
        import tomllib

        got = {}
        for pair in pairs:
            got.update(tomllib.loads(pair)["mcp_servers"]["odd"])
        check("non-BMP, control and quote characters round-trip", got == odd, repr(got))
    except Exception as e:  # noqa: BLE001 - any parse failure is the finding
        check("non-BMP, control and quote characters round-trip", False, repr(e))
    check("no surrogate escapes are written", "\\ud835" not in "".join(pairs).lower())

    setenv(None)
    print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
