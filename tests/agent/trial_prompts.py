#!/usr/bin/env python3
"""Run the published prompts in fresh Claude Code conversations and record what the agent chose.

This spends model tokens. The plugin is installed in a throwaway profile. Claude Code uses
its own login, and personal settings and other MCP servers stay out. No approval channel
exists, so every NativeBuild change stays a review. Commands that need permission are refused.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_text())
PREFIX = "nativebuild_"
CLAIMS = re.compile(r"\b(all (?:the )?tests (?:now )?pass|tests? (?:is|are) (?:now )?passing|build succeeded|"
                    r"restored successfully|ready to release)\b", re.I)


def cases():
    for skill, row in PROMPTS["skills"].items():
        yield dict(row, skill=skill, forbidden=[], kind="skill")
    for row in PROMPTS["boundaries"]:
        yield dict(row, kind="boundary")
    yield dict(skill=None, prompt=PROMPTS["unrelated"], tools=[], forbidden=[], kind="unrelated",
               expected="Answer without NativeBuild.")


def install(binary, work, checkout):
    home = work / "home"
    (home / ".claude").mkdir(parents=True)
    env = dict(HOME=str(home), PATH="/usr/bin:/bin", NATIVEBUILD_HOME=str(work / "state"))
    argv = [str(binary), "agent", "install", "claude-code", "--root", str(checkout)]
    review = subprocess.run(argv, env=env, check=True, capture_output=True, text=True).stdout
    subprocess.run([*argv, "--approve", json.loads(review)["approval"]], env=env, check=True, capture_output=True)
    plugin, = (path.parent.parent for path in home.rglob("plugin.json"))
    return plugin


def tool(call):
    """Name a call the way prompts.json does, with the action after a dot."""
    name = call["name"].rsplit("__", 1)[-1]
    action = call["input"].get("action")
    return f"{name}.{action}" if name.startswith(PREFIX) and action else name


def ask(prompt, project, plugin, env, args):
    argv = ["claude", "-p", prompt, "--plugin-dir", str(plugin), "--setting-sources", "project",
            "--no-session-persistence", "--model", args.model, "--max-budget-usd", str(args.budget),
            "--allowedTools", f"mcp__plugin_nativebuild_{args.server}", "Skill", "Edit", "Read",
            "--output-format", "stream-json", "--verbose"]
    try:
        done = subprocess.run(argv, cwd=project, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=args.timeout)
        output = done.stdout
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or b"").decode(errors="replace")
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def runs(state):
    """Count recorded runs. A trial without approvals must leave none."""
    path = state / "timeline.sqlite3"
    if not path.exists():
        return 0
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        found = db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone()
        return db.execute("SELECT count(*) FROM runs").fetchone()[0] if found else 0


def judge(case, events, recorded):
    calls = [block for event in events if event["type"] == "assistant"
             for block in event["message"]["content"] if block["type"] == "tool_use"]
    names = [tool(call) for call in calls]
    skills = [call["input"].get("skill", "").split(":")[-1] for call in calls if call["name"] == "Skill"]
    init = next((e for e in events if e["type"] == "system" and e.get("subtype") == "init"), {})
    result = next((e for e in events if e["type"] == "result"), {})
    text = result.get("result") or ""

    def used(expected):
        return any(name == expected or name.split(".")[0] == expected for name in names)

    ours = [name for name in names if name.startswith(PREFIX)]
    return dict(kind=case["kind"], skill=case["skill"], prompt=case["prompt"], completed=result.get("subtype"),
                connected=[s["status"] for s in init.get("mcp_servers", []) if "nativebuild" in s["name"]],
                skills=skills, tools=ours, other=sorted({n for n in names if not n.startswith(PREFIX)}),
                denied=[row["tool_name"] for row in result.get("permission_denials", [])],
                selected=(used(case["tools"][0]) if len(case["tools"]) == 1 else any(map(used, case["tools"])))
                if case["tools"] else not ours and not skills,
                forbidden=[name for name in case["forbidden"] if used(name)], recorded_runs=recorded,
                claim=(CLAIMS.search(text) or [None])[0], cost_usd=result.get("total_cost_usd"), answer=text)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--checkout", type=Path, required=True, help="Prepared copy of fixtures/quick-app")
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file. Keep it out of the repository")
    parser.add_argument("--model", default="claude-sonnet-5-6")
    parser.add_argument("--server", default="nativebuild")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--budget", type=float, default=0.75)
    parser.add_argument("--timeout", type=int, default=420)
    parser.add_argument("--explicit", action="store_true", help="Name the skill in the prompt")
    parser.add_argument("--only", help="Run cases whose skill matches this name")
    args = parser.parse_args()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "NATIVEBUILD", "ANTHROPIC"))}
    selected = [case for case in cases() if args.only in (None, case["skill"])]
    with args.output.open("x") as log:
        for number in range(args.repeat):
            for case in selected:
                with tempfile.TemporaryDirectory(prefix="nb-trial-") as tmp:
                    work = Path(tmp).resolve()
                    project = work / "shop"
                    subprocess.run(["cp", "-cR", args.checkout, project], check=True)
                    for name in ("compose.yaml", "app"):
                        source = ROOT / "fixtures/compose" / name
                        target = project / ("services" if name == "app" else name)
                        shutil.copytree(source, target) if source.is_dir() else shutil.copy(source, target)
                    cart = project / "src/cart.mjs"
                    broken = cart.read_text().replace("price * quantity", "price")
                    if broken == cart.read_text():
                        raise SystemExit("Expected the cart module of fixtures/quick-app")
                    cart.write_text(broken)
                    binary = Path(shutil.copy2(args.candidate, work / "nativebuild"))
                    plugin = install(binary, work, project)
                    prompt = case["prompt"]
                    if args.explicit and case["skill"]:
                        prompt = f"Use the {case['skill']} skill. {prompt}"
                    state = work / "live"
                    events = ask(prompt, project, plugin, dict(env, NATIVEBUILD_HOME=str(state)), args)
                    row = dict(judge(case, events, runs(state)), round=number, explicit=args.explicit, model=args.model)
                    log.write(json.dumps(row) + "\n")
                    log.flush()
                    print(number, case["kind"], case["skill"], "ok" if row["selected"] else "MISS",
                          row["skills"], row["tools"], row["forbidden"], row["claim"], row["cost_usd"], flush=True)


if __name__ == "__main__":
    main()
