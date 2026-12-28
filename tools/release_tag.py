"""Validate a signed release tag in Actions and extract its public announcement."""

import json
import os
import re
import subprocess
from pathlib import Path

TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def api(repo, path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"]))


def check_ci(repo, sha):
    runs = api(repo, f"actions/workflows/ci.yml/runs?branch=dev&event=push&head_sha={sha}&per_page=1")
    if not runs["workflow_runs"] or runs["workflow_runs"][0]["conclusion"] != "success":
        raise ValueError(f"{repo} dev CI 未通过：{sha}")


def parse_message(message):
    notes = message.strip()
    pin = ""
    if notes.startswith("WebUI:"):
        header, _, notes = notes.partition("\n")
        pin = header.removeprefix("WebUI:").strip()
        if not TAG.fullmatch(pin):
            raise ValueError("无效的 WebUI 标签")
    if not notes.strip():
        raise ValueError("签名标签缺少更新公告")
    return pin, notes.strip()


def previous_tag(tag):
    candidates = git("tag", "--merged", f"refs/tags/{tag}", "--sort=-version:refname").splitlines()
    stable = [t for t in candidates if TAG.fullmatch(t)]
    if not stable or stable[0] != tag:
        raise ValueError("目标版本低于已有正式标签")
    return stable[1] if len(stable) > 1 else ""


def verify(repo, tag, sha):
    if not TAG.fullmatch(tag) or os.environ["GITHUB_REF"] != f"refs/tags/{tag}":
        raise ValueError("请选择正式版本标签")
    ref = f"refs/tags/{tag}"
    if git("rev-parse", f"{ref}^{{commit}}") != sha or git("rev-parse", "origin/main") != sha:
        raise ValueError("标签目标必须等于当前 main")
    git("merge-base", "--is-ancestor", sha, "origin/dev")
    oid = git("rev-parse", f"{ref}^{{tag}}")
    obj = api(repo, f"git/tags/{oid}")
    if obj["tag"] != tag or obj["object"]["sha"] != sha or not obj["verification"]["verified"]:
        raise ValueError("GitHub 未确认标签签名或目标不符")
    check_ci(repo, sha)
    message = git("for-each-ref", "--format=%(contents)", ref)
    signature = git("for-each-ref", "--format=%(contents:signature)", ref)
    if not signature or not message.endswith(signature):
        raise ValueError("未找到签名")
    return parse_message(message.removesuffix(signature))


if __name__ == "__main__":
    version = os.environ["GITHUB_REF_NAME"]
    webui, announcement = verify(os.environ["GITHUB_REPOSITORY"], version, os.environ["GITHUB_SHA"])
    Path(os.environ["RUNNER_TEMP"], "announcement.md").write_text(announcement, encoding="utf-8")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        print(f"version={version}\ntag={version}\nwebui={webui}\nprevious={previous_tag(version)}", file=out)
