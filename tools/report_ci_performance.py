#!/usr/bin/env python3
"""只读统计 Pallas 三仓 Actions 耗时；性能预算为观察项，不替代 CI 门禁。"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPOS = {
    "Pallas-Bot": 280,
    "Pallas-Bot-WebUI": 195,
    "Pallas-Bot-AI": 240,
}
# 2026-12-24 实测 P95（秒）：278 / 185 / 235，初始预算留出少量波动空间。


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Time filter requires an explicit timezone, e.g. 2026-12-24T00:00:00Z")
    return parsed


def elapsed(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    value = (timestamp(end) - timestamp(start)).total_seconds()
    return value if value >= 0 else None


def stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "p50_s": None, "p95_s": None, "max_s": None}
    values = sorted(values)
    return {
        "n": len(values),
        "p50_s": statistics.median(values),
        "p95_s": values[math.ceil(len(values) * 0.95) - 1],
        "max_s": values[-1],
    }


def api(path: str) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pallas-ci-performance",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(f"https://api.github.com/{path}", headers=headers), timeout=45) as response:
        return json.load(response)


def snapshot(name: str, path: str, source: Path | None, destination: Path | None) -> dict:
    if source is not None:
        return json.loads((source / name).read_text(encoding="utf-8"))
    data = api(path)
    if destination is not None:
        destination.mkdir(parents=True, exist_ok=True)
        (destination / name).write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def record(data: dict[str, list[float]], key: str, value: float | None) -> None:
    if value is not None:
        data[key].append(value)


def summarize(
    repo: str, runs: list[dict], details: dict[int, list[dict]], workflow: str, use_budget: bool = True
) -> dict:
    durations: dict[str, list[float]] = defaultdict(list)
    counts: Counter = Counter()
    latest_jobs: Counter = Counter()
    job_times: dict[str, list[float]] = defaultdict(list)
    step_times: dict[str, list[float]] = defaultdict(list)
    first_job_delay: list[float] = []
    validation_times: list[float] = []
    latest_validation_jobs: Counter = Counter()
    retries: Counter = Counter()
    for run in runs:
        conclusion = run.get("conclusion") or "in_progress"
        counts[conclusion] += 1
        if run.get("run_attempt", 1) > 1:
            retries[conclusion] += 1
            continue
        if run.get("status") != "completed":
            continue
        if conclusion in ("success", "failure"):
            record(durations, conclusion, elapsed(run.get("created_at"), run.get("updated_at")))
        jobs = [
            job
            for job in details.get(run["id"], [])
            if job.get("conclusion") in ("success", "failure")
            and elapsed(job.get("started_at"), job.get("completed_at")) is not None
        ]
        if not jobs:
            continue
        first = min(jobs, key=itemgetter("started_at"))
        delay = elapsed(run.get("created_at"), first["started_at"])
        if delay is not None:
            first_job_delay.append(delay)
        latest_jobs[max(jobs, key=itemgetter("completed_at"))["name"]] += 1
        # CI 中开发包发布另计；用其余 Job 结束时间近似验证完成时刻。
        validation = [job for job in jobs if job["name"] != "publish-dev"]
        if workflow == "CI" and validation and conclusion == "success":
            last = max(validation, key=itemgetter("completed_at"))
            duration = elapsed(run.get("created_at"), last["completed_at"])
            if duration is not None:
                validation_times.append(duration)
                latest_validation_jobs[last["name"]] += 1
        for job in jobs:
            record(job_times, job["name"], elapsed(job.get("started_at"), job.get("completed_at")))
            for step in job.get("steps", []):
                if step.get("conclusion") in ("success", "failure"):
                    record(
                        step_times,
                        f"{job['name']} / {step['name']}",
                        elapsed(step.get("started_at"), step.get("completed_at")),
                    )
    success = stats(durations["success"])
    budget = REPOS[repo] if workflow == "CI" and use_budget else None
    p95 = success["p95_s"]
    # 少于 5 次成功样本不判定预算；不将异常中断/取消误算为加速。
    over = None if budget is None or success["n"] < 5 or p95 is None else p95 > budget
    return {
        "repository": f"PallasBot/{repo}",
        "workflow": workflow,
        "run_count": len(runs),
        "conclusions": dict(counts),
        "retried_runs_excluded_from_timing": dict(retries),
        "earliest_at": min((r["created_at"] for r in runs), default=None),
        "latest_at": max((r["created_at"] for r in runs), default=None),
        "successful_wall": success,
        "failed_wall": stats(durations["failure"]),
        "detail_run_count": len(details),
        "first_job_delay": stats(first_job_delay),
        "successful_validation_wall": stats(validation_times),
        "last_validation_job_counts": dict(latest_validation_jobs),
        "latest_completed_job_counts": dict(latest_jobs),
        "job_durations": {name: stats(values) for name, values in job_times.items()},
        "step_durations": {name: stats(values) for name, values in step_times.items()},
        "p95_budget_s": budget,
        "over_budget": over,
        "detail_run_urls": [r["html_url"] for r in runs if r["id"] in details],
    }


def collect(repo: str, args: argparse.Namespace) -> dict:
    base = f"repos/PallasBot/{repo}/actions"
    query = {"per_page": args.limit, "branch": args.branch}
    if args.event != "all":
        query["event"] = args.event
    if args.since and args.until:
        query["created"] = f"{args.since}..{args.until}"
    elif args.since:
        query["created"] = f">={args.since}"
    elif args.until:
        query["created"] = f"<={args.until}"
    raw = snapshot(f"{repo}-runs.json", f"{base}/runs?{urlencode(query)}", args.input_dir, args.save_dir)
    runs = [
        r
        for r in raw["workflow_runs"]
        if r["name"] == args.workflow
        and r["head_branch"] == args.branch
        and (args.event == "all" or r["event"] == args.event)
        and (not args.since or timestamp(r["created_at"]) >= timestamp(args.since))
        and (not args.until or timestamp(r["created_at"]) <= timestamp(args.until))
    ][: args.limit]
    completed = [
        r
        for r in runs
        if r.get("status") == "completed"
        and r.get("conclusion") in ("success", "failure")
        and r.get("run_attempt", 1) == 1
    ]
    details: dict[int, list[dict]] = {}
    for run in completed[: args.jobs]:
        run_id = run["id"]
        name = f"{repo}-{run_id}-jobs.json"
        if args.input_dir is not None and not (args.input_dir / name).exists():
            continue
        detail = snapshot(name, f"{base}/runs/{run_id}/jobs?per_page=100", args.input_dir, args.save_dir)
        if detail["total_count"] > len(detail["jobs"]):
            raise ValueError(f"{repo} #{run_id}: 任务分页超出统计范围")
        details[run_id] = detail["jobs"]
    return summarize(repo, runs, details, args.workflow, args.branch == "dev" and args.event == "push")


def print_summary(reports: list[dict]) -> None:
    def fmt(value: float | None) -> str:
        return "—" if value is None else f"{value:g}"

    print("| Repo | Success / all | P50 (s) | P95 (s) | Budget (s) | Status |")
    print("|---|---:|---:|---:|---:|---|")
    for r in reports:
        s = r["successful_wall"]
        state = "⚠️ over" if r["over_budget"] else ("OK" if r["over_budget"] is False else "—")
        print(
            f"| {r['repository']} | {s['n']} / {r['run_count']} | {fmt(s['p50_s'])} | "
            f"{fmt(s['p95_s'])} | {fmt(r['p95_budget_s'])} | {state} |"
        )
    for r in reports:
        print(f"\n### {r['repository']}: {r['workflow']}")
        print(f"Runs: {r['earliest_at']} .. {r['latest_at']}; {r['conclusions']}")
        print(f"Detailed runs: {r['detail_run_count']}; latest job: {r['latest_completed_job_counts']}")
        print(f"First job delay: {r['first_job_delay']}")
        print(f"Successful validation window: {r['successful_validation_wall']}")
        print(f"Last validation job: {r['last_validation_job_counts']}")
        print(f"Retried runs excluded from timing: {r['retried_runs_excluded_from_timing']}")
        for kind in ("job_durations", "step_durations"):
            print(f"Longest {kind.split('_')[0]} p50:")
            for name, s in sorted(r[kind].items(), key=lambda pair: pair[1]["p50_s"], reverse=True)[:8]:
                print(f"  {fmt(s['p50_s']):>6}s P50  {fmt(s['p95_s']):>6}s P95  n={s['n']}  {name}")
        for url in r["detail_run_urls"]:
            print(f"  {url}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=["all", *REPOS], default="all")
    parser.add_argument("--branch", default="dev")
    parser.add_argument("--event", default="push", help="GitHub Actions event, or all")
    parser.add_argument("--workflow", default="CI", help="Exact workflow display name")
    parser.add_argument("--since", help="UTC/offset timestamp, inclusive")
    parser.add_argument("--until", help="UTC/offset timestamp, inclusive")
    parser.add_argument("--limit", type=int, default=50, help="Recent run list per repository (1–100)")
    parser.add_argument("--jobs", type=int, default=6, help="Detailed completed runs per repository (0–limit)")
    parser.add_argument("--input-dir", type=Path, help="Read previously captured JSON without API access")
    parser.add_argument("--save-dir", type=Path, help="Capture public API run/job snapshots for later comparison")
    parser.add_argument("--json", action="store_true", help="Machine-readable result for before/after comparison")
    args = parser.parse_args()
    if not 1 <= args.limit <= 100 or not 0 <= args.jobs <= args.limit:
        parser.error("expected 1 <= limit <= 100 and 0 <= jobs <= limit")
    if args.input_dir and args.save_dir:
        parser.error("--input-dir and --save-dir are mutually exclusive")
    repos = list(REPOS) if args.repo == "all" else [args.repo]
    try:
        if args.since:
            timestamp(args.since)
        if args.until:
            timestamp(args.until)
        if args.since and args.until and timestamp(args.since) > timestamp(args.until):
            raise ValueError("--since must precede --until")
        reports = [collect(repo, args) for repo in repos]
    except (HTTPError, URLError, OSError, ValueError, KeyError) as exc:
        print(f"CI performance report unavailable: {exc}. Try --jobs 0 or authenticated GH_TOKEN.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        print_summary(reports)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
