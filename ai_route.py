#!/usr/bin/env python3
"""AI 作業役の枠を均等に使うための振り分け係。"""

import argparse
import collections
import datetime as dt
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

PROVIDERS = {
    "claude": "claude",
    "opencode": "opencodeGo",
    "antigravity": "antigravity",
    "codex": "codex",
}
WORKERS = ("opencode", "antigravity", "codex")
WINDOWS = ("session", "weekly", "monthly")
DEFAULT_USAGE = {"s": 1.0, "m": 4.0, "l": 12.0}
DEFAULT_MODELS = {
    "opencode": {
        "s": "opencode-go/deepseek-v4.1-flash#high",
        "m": "opencode-go/glm-5.4#high",
        "l": "opencode-go/kimi-k3.1-pro#max",
    },
    "antigravity": {size: "gemini-4-neon-xhigh" for size in "sml"},
    "codex": {size: None for size in "sml"},
}
DEFAULT_EXPIRES = {"antigravity": "2026-12-31"}
CONFIG_PATH = Path.home() / ".config/ai-route/config.json"
STATE_DIR = Path.home() / ".local/state/ai-route"


def read_json(path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def config():
    return read_json(CONFIG_PATH, {})


def parse_limits(text):
    return json.loads(text)["result"]["rateLimits"]


def fetch_limits():
    try:
        result = subprocess.run(
            ["orca-ide", "account", "list", "--json"],
            check=True,
            capture_output=True,
            text=True,
        )
        return parse_limits(result.stdout)
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as error:
        print(f"ai-route: 使用率が読めません({error})。{WORKERS[0]} に回します。", file=sys.stderr)
        return {}


def window_metrics(window, now):
    if window is None:
        return None
    duration = window["windowMinutes"] * 60_000
    remaining = window["resetsAt"] - now * 1000
    elapsed = 1 - remaining / duration
    used = window["usedPercent"]
    return {"used": used, "elapsed": elapsed, "lead": used - elapsed * 100}


def metrics(limits, agent, now):
    rates = limits.get(PROVIDERS[agent]) or {}
    return {
        name: window_metrics(rates.get(name), now)
        for name in WINDOWS
    }


def expires(config_data, agent):
    return config_data.get("expires", {}).get(
        agent, DEFAULT_EXPIRES.get(agent)
    )


def active(agent, limits, now, config_data):
    rates = limits.get(PROVIDERS[agent])
    if not rates or rates.get("status") != "ok":
        return False
    deadline = expires(config_data, agent)
    if not deadline:
        return True
    today = dt.datetime.fromtimestamp(now).date()
    return today <= dt.date.fromisoformat(deadline)


def model_for(config_data, agent, size):
    models = config_data.get("models", {}).get(agent, {})
    return models.get(size, DEFAULT_MODELS[agent][size])


def model_key(model):
    return model or "default"


def estimate_for(estimates, agent, model, size):
    saved = estimates.get(agent, {}).get(model_key(model), {}).get(size, {})
    return {
        window: saved.get(window, DEFAULT_USAGE[size])
        for window in WINDOWS
    }


def worker_load(limits, agent, estimate, now):
    loads = []
    for window, current in metrics(limits, agent, now).items():
        if current is None:
            continue
        projected = current["used"] + estimate[window]
        if projected > 90:
            return None
        loads.append(projected - current["elapsed"] * 100)
    return max(loads) if loads else None


def choose(limits, size, now, config_data, estimates, model_override=None):
    if not limits:
        agent = WORKERS[0]
        return {
            "agent": agent,
            "model": model_override or model_for(config_data, agent, size),
            "loads": {},
            "reason": "使用率が読めないので、先頭の作業役",
        }
    loads = {}
    models = {}
    for agent in WORKERS:
        if not active(agent, limits, now, config_data):
            continue
        model = model_override or model_for(config_data, agent, size)
        estimate = estimate_for(estimates, agent, model, size)
        load = worker_load(limits, agent, estimate, now)
        if load is not None:
            loads[agent] = load
            models[agent] = model
    if not loads:
        raise ValueError("選べる作業役がありません")
    agent = min(loads, key=loads.get)
    reason = ", ".join(
        f"{name}={load:.2f}" for name, load in loads.items()
    )
    return {
        "agent": agent,
        "model": models[agent],
        "loads": loads,
        "reason": f"各候補の負荷: {reason}",
    }


def print_table(headers, rows):
    table = [[str(value) for value in row] for row in rows]
    widths = [
        max(len(str(headers[index])), *(len(row[index]) for row in table))
        if table
        else len(str(headers[index]))
        for index in range(len(headers))
    ]
    print("  ".join(str(value).ljust(widths[index]) for index, value in enumerate(headers)))
    for row in table:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def status(now, limits):
    rows = []
    leads = {}
    for agent in PROVIDERS:
        current = metrics(limits, agent, now)
        values = [item["lead"] for item in current.values() if item is not None]
        if values:
            leads[agent] = max(values)
        for window, item in current.items():
            if item is None:
                rows.append([agent, window, "-", "-", "-"])
            else:
                rows.append([
                    agent,
                    window,
                    f"{item['used']:.1f}",
                    f"{item['elapsed']:.3f}",
                    f"{item['lead']:+.1f}",
                ])
    print_table(["agent", "window", "used%", "elapsed", "lead"], rows)
    advice = "均衡"
    workers = [leads[a] for a in WORKERS if a in leads]
    if "claude" in leads and workers:
        if leads["claude"] - min(workers) >= 15:
            advice = "Claude が先に減っている: 下書き・調べもの・下読みも作業役に回す"
    print(f"助言: {advice}")


def observations(run):
    concurrency = max(1, run.get("concurrency", 1))
    for window in WINDOWS:
        before = run["before"].get(window)
        after = run["after"].get(window)
        if before is None or after is None:
            continue
        yield window, (after - before) / concurrency


def learn(runs):
    estimates = {}
    for run in runs:
        agent = run["agent"]
        model = model_key(run.get("model"))
        size = run["size"]
        slot = estimates.setdefault(agent, {}).setdefault(model, {}).setdefault(size, {})
        for window, observed in observations(run):
            previous = slot.get(window, DEFAULT_USAGE[size])
            slot[window] = previous * 0.7 + observed * 0.3
    return estimates


def read_runs():
    path = STATE_DIR / "runs.jsonl"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def write_estimates(estimates):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / "estimates.json"
    with path.open("w", encoding="utf-8") as file:
        json.dump(estimates, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")


def append_run(run):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "runs.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(run, ensure_ascii=False, sort_keys=True) + "\n")


def enter_run():
    locks = STATE_DIR / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    path = locks / f"{os.getpid()}-{uuid.uuid4().hex}.lock"
    path.touch(exist_ok=False)
    return path, len(list(locks.glob("*.lock")))


def usage_snapshot(limits, agent):
    rates = limits.get(PROVIDERS[agent]) or {}
    return {
        window: rates[window]["usedPercent"] if rates.get(window) else None
        for window in WINDOWS
    }


def command_for(config_data, agent, model, prompt, directory, override=False):
    custom = config_data.get("commands", {}).get(agent)
    if custom:
        words = shlex.split(custom) if isinstance(custom, str) else custom
        values = {"model": model or "", "prompt": prompt, "dir": directory}
        return [os.path.expanduser(word.format(**values)) for word in words]
    if agent == "opencode":
        return [
            os.path.expanduser("~/.opencode/bin/opencode"),
            "run", "--auto", "--archived", "-m", model, prompt,
        ]
    if agent == "antigravity":
        return [
            "agy", "--model", model, "--dangerously-skip-permissions",
            "-p", prompt,
        ]
    command = [
        "codex", "exec", "--skip-git-repo-check", "-C", directory, "-s", "workspace-write",
        "-o", str(STATE_DIR / "codex-last.md"),
    ]
    common = subprocess.run(
        ["git", "-C", directory, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True,
    ).stdout.strip()
    if common and not common.startswith(os.path.abspath(directory) + os.sep):
        command.extend(["--add-dir", common])  # a worktree's Git metadata lives outside it
    if override and model:
        command.extend(["-m", model])
    command.append(prompt)
    return command


def launch(command, directory):
    result = subprocess.run(
        command,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode


def run_task(args, now):
    config_data = config()
    estimates = read_json(STATE_DIR / "estimates.json", {})
    if args.agent:
        selection = {
            "agent": args.agent,
            "model": args.model or model_for(config_data, args.agent, args.size),
        }
    else:
        selection = choose(
            fetch_limits(), args.size, now, config_data, estimates,
            model_override=args.model,
        )
    agent = selection["agent"]
    model = selection["model"]
    directory = str(Path(args.dir).expanduser().resolve())
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    lock, concurrency = enter_run()
    try:
        before = usage_snapshot(fetch_limits(), agent)
        started = time.monotonic()
        command = command_for(
            config_data, agent, model, prompt, directory, bool(args.model)
        )
        try:
            returncode = launch(command, directory)
        except OSError as error:
            print(f"ai-route: {error}", file=sys.stderr)
            returncode = 127
        seconds = time.monotonic() - started
        after = usage_snapshot(fetch_limits(), agent)
        run = {
            "time": dt.datetime.now(dt.timezone.utc).isoformat(),
            "agent": agent,
            "model": model,
            "size": args.size,
            "dir": directory,
            "seconds": seconds,
            "returncode": returncode,
            "before": before,
            "after": after,
            "concurrency": concurrency,
        }
        append_run(run)
        write_estimates(learn(read_runs()))
        return returncode
    finally:
        lock.unlink(missing_ok=True)


def report(runs):
    counts = collections.Counter(
        (run["agent"], model_key(run.get("model")), run["size"])
        for run in runs
    )
    estimates = learn(runs)
    rows = []
    for agent, model, size in sorted(counts):
        values = estimates[agent][model][size]
        rows.append([
            agent, model, size, counts[agent, model, size],
            *(f"{values.get(w, DEFAULT_USAGE[size]):.2f}" for w in WINDOWS),
        ])
    if rows:
        print_table(
            ["agent", "model", "size", "count", *WINDOWS], rows
        )
    else:
        print("記録なし")


def parser():
    result = argparse.ArgumentParser(prog="ai-route")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    pick = commands.add_parser("pick")
    pick.add_argument("--size", required=True, choices="sml")
    pick.add_argument("--json", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("--size", required=True, choices="sml")
    run.add_argument("--dir", required=True)
    run.add_argument("--prompt-file", required=True)
    run.add_argument("--agent", choices=WORKERS)
    run.add_argument("--model")
    commands.add_parser("learn")
    commands.add_parser("report")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "status":
            status(time.time(), fetch_limits())
        elif args.command == "pick":
            selection = choose(
                fetch_limits(), args.size, time.time(), config(),
                read_json(STATE_DIR / "estimates.json", {}),
            )
            selection["size"] = args.size
            if args.json:
                print(json.dumps(selection, ensure_ascii=False, sort_keys=True))
            else:
                print(f"作業役: {selection['agent']}")
                print(f"モデル: {selection['model'] or 'default'}")
                print(selection["reason"])
        elif args.command == "run":
            return run_task(args, time.time())
        elif args.command == "learn":
            write_estimates(learn(read_runs()))
            print(STATE_DIR / "estimates.json")
        elif args.command == "report":
            report(read_runs())
        return 0
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(f"ai-route: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
