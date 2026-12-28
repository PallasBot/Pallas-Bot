"""Preflight or publish signed Pallas release tags from sibling checkouts."""

import argparse
import hashlib
import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .release_tag import TAG, api, check_ci, parse_message
else:
    from release_tag import TAG, api, check_ci, parse_message

BASE = Path(__file__).resolve().parents[2]
BOT = "Pallas-Bot"
WEB = BOT + "-WebUI"
AI = BOT + "-AI"


def git(name, *args, **kwargs):
    return subprocess.check_output(["git", "-C", BASE / name, *args], text=True, **kwargs).strip()


def repository(name):
    return f"PallasBot/{name}"


def branches(name):
    for mode in ([], ["--push"]):
        url = git(name, "remote", "get-url", *mode, "--all", "origin").removesuffix(".git")
        if url not in {f"https://github.com/{repository(name)}", f"git@github.com:{repository(name)}"}:
            raise ValueError(f"{name}: 请使用官方 origin")
    git(
        name,
        "fetch",
        "--no-tags",
        "origin",
        "refs/heads/main:refs/remotes/origin/main",
        "refs/heads/dev:refs/remotes/origin/dev",
    )
    return git(name, "rev-parse", "origin/main"), git(name, "rev-parse", "origin/dev")


def version(tag):
    if not TAG.fullmatch(tag):
        raise ValueError(f"无效正式版本：{tag}")
    return tuple(map(int, tag[1:].split(".")))


def compatible(manifest, bot_sha):
    minimum = manifest["requires"]["bot"]["min_commit"]
    if manifest["schema_version"] != 1 or not re.fullmatch("[0-9a-f]{40}", minimum):
        raise ValueError("无效的 Bot 兼容声明")
    git(BOT, "merge-base", "--is-ancestor", minimum, bot_sha)


def has_asset(release, filename):
    return not (release["draft"] or release["prerelease"]) and any(
        a["name"] == filename and a["state"] == "uploaded" for a in release["assets"]
    )


def previous_webui(previous):
    repo = repository(BOT)
    ref = api(repo, f"git/ref/tags/{previous}")["object"]
    if ref["type"] == "tag":
        message = api(repo, f"git/tags/{ref['sha']}")["message"]
        header = message.strip().partition("\n")[0]
        if header.startswith("WebUI:"):
            return header.removeprefix("WebUI:").strip()
    # 旧版标签未绑定控制台，发布页中仍保留捆绑版本。
    for release in api(repo, "releases?per_page=100"):
        if release["tag_name"] == previous:
            match = re.search(r"本版搭载 \[WebUI (v[0-9.]+)\]", release.get("body") or "")
            return match[1] if match else ""
    return ""


def check_webui_pin(pin, previous):
    floor = previous_webui(previous) if previous else ""
    if floor and version(pin) < version(floor):
        raise ValueError(f"WebUI 不可降级：{previous} 已捆绑 {floor}，本次选择 {pin}")


def published_webui(pin, bot_sha):
    if pin:
        version(pin)
        releases = [api(repository(WEB), f"releases/tags/{pin}")]
    else:
        releases = api(repository(WEB), "releases?per_page=100")
    stable = [r for r in releases if TAG.fullmatch(r["tag_name"])]
    for release in sorted(stable, key=lambda r: version(r["tag_name"]), reverse=True):
        tag = release["tag_name"]
        if not has_asset(release, "dist.zip"):
            continue
        manifest = subprocess.check_output([
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/{repository(WEB)}/contents/release-manifest.json?ref={tag}",
        ])
        try:
            compatible(json.loads(manifest), bot_sha)
        except subprocess.CalledProcessError as error:
            if pin or error.returncode != 1:
                raise
            continue
        return tag
    raise ValueError("未找到兼容且已发布的 WebUI dist.zip")


@dataclass
class Target:
    name: str
    tag: str
    message: str
    main: str
    sha: str
    oid: str = ""

    def check(self):
        name = self.name
        git(name, "merge-base", "--is-ancestor", self.main, self.sha)
        if not git(name, "ls-tree", "--name-only", self.sha, "tools/release_tag.py"):
            raise ValueError(f"{name} 远端 dev 尚未合入签名发布流程")
        check_ci(repository(name), self.sha)
        tags = git(name, "ls-remote", "--tags", "--refs", "origin", "v*").splitlines()
        previous = ""
        for row in tags:
            tag = row.split("refs/tags/")[1]
            if TAG.fullmatch(tag) and version(tag) >= version(self.tag):
                raise ValueError(f"{name} 已存在同版或更高版本 {tag}")
            if TAG.fullmatch(tag) and (not previous or version(tag) > version(previous)):
                previous = tag
        if name == BOT:
            pin, _ = parse_message(self.message)
            check_webui_pin(pin, previous)
        if git(name, "tag", "--list", self.tag):
            ref = f"refs/tags/{self.tag}"
            git(name, "verify-tag", ref)
            actual = git(name, "for-each-ref", "--format=%(contents)", ref)
            signature = git(name, "for-each-ref", "--format=%(contents:signature)", ref)
            if (
                git(name, "rev-parse", ref + "^{commit}") != self.sha
                or actual.removesuffix(signature).strip() != self.message
            ):
                raise ValueError(f"{name} 本地标签与计划不一致")
            self.oid = git(name, "rev-parse", ref)
        print(f"{name}: {self.main[:8]} → {self.sha} {self.tag}\n{self.message}\n")

    def sign(self):
        if not self.oid:
            git(self.name, "tag", "-s", "--cleanup=verbatim", "-F", "-", self.tag, self.sha, input=self.message + "\n")
            git(self.name, "verify-tag", f"refs/tags/{self.tag}")
            self.oid = git(self.name, "rev-parse", f"refs/tags/{self.tag}")

    def push(self, *, main_only=False):
        if branches(self.name) != (self.main, self.sha):
            raise ValueError(f"{self.name} 预检后分支发生变化，请重新预检")
        refs = [f"{self.sha}:refs/heads/main"]
        if not main_only:
            refs.append(f"{self.oid}:refs/tags/{self.tag}")
        git(self.name, "push", "--atomic", "--no-follow-tags", "origin", *refs)
        self.main = self.sha

    def wait(self, workflow="release.yml"):
        repo = repository(self.name)
        path = f"actions/workflows/{workflow}/runs?event=push&head_sha={self.sha}"
        for _ in range(360):
            runs = api(repo, path)["workflow_runs"]
            run = next((item for item in runs if item["head_branch"] == self.tag), None)
            if run and run["conclusion"]:
                print(run["html_url"])
                if run["conclusion"] != "success":
                    raise ValueError(f"{self.name} {workflow} 未成功，请检查后重跑失败任务")
                return
            time.sleep(15)
        raise TimeoutError(f"{self.name} {workflow} 等待超时，请检查 Actions")


def plan(args):
    bot_main, bot_dev = branches(BOT)
    bot_sha = bot_dev if args.bot else bot_main
    pin = ""
    if args.bot:
        pin = args.webui[0] if args.webui else published_webui(args.pin_webui, bot_sha)
    targets = {}
    for name, spec in ((BOT, args.bot), (WEB, args.webui), (AI, args.ai)):
        if not spec:
            continue
        tag, file = spec
        version(tag)
        notes = Path(file).read_text(encoding="utf-8").strip()
        if not notes or notes.startswith("WebUI:"):
            raise ValueError("公告不能为空，首行 WebUI: 留给版本绑定")
        main, sha = (bot_main, bot_dev) if name == BOT else branches(name)
        if name != BOT:
            compatible(json.loads(git(name, "show", f"{sha}:release-manifest.json")), bot_sha)
        else:
            notes = f"WebUI: {pin}\n\n{notes}"
        parse_message(notes)
        target = Target(name, tag, notes, main, sha)
        target.check()
        targets[name] = target
    return targets


def publish(targets):
    for target in targets.values():
        target.sign()
    if BOT in targets and WEB in targets:
        targets[BOT].push(main_only=True)
    for name in (WEB, BOT, AI):
        if name not in targets:
            continue
        target = targets[name]
        target.push()
        target.wait()
        release = api(repository(name), f"releases/tags/{target.tag}")
        expected = {WEB: "dist.zip", AI: "release-manifest.json", BOT: f"pallas-bot-{target.tag}.tar.gz"}
        if not has_asset(release, expected[name]):
            raise ValueError(f"{name} 正式版缺少 {expected[name]}")
        if name == BOT:
            pin, _ = parse_message(target.message)
            if f"[WebUI {pin}]" not in release["body"]:
                raise ValueError("Bot 捆绑 WebUI 版本不一致")
            target.wait("publish-pypi-core.yml")


def plan_id(targets):
    plan = [(t.name, t.tag, t.main, t.sha, t.message) for t in targets.values()]
    return hashlib.sha256(json.dumps(plan).encode()).hexdigest()[:16]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--bot", "--webui", "--ai"):
        parser.add_argument(option, nargs=2, metavar=("TAG", "NOTES_FILE"))
    parser.add_argument("--pin-webui")
    parser.add_argument("--publish", metavar="PLAN_ID", help="指定预检确认码，签名、推进 main、发布并等待结果")
    args = parser.parse_args()
    if not any((args.bot, args.webui, args.ai)) or (args.pin_webui and (args.webui or not args.bot)):
        parser.error("至少选择一个组件；--pin-webui 仅适用于复用现有 WebUI 的 Bot 发布")
    try:
        targets = plan(args)
        confirmation = plan_id(targets)
        if args.publish is None:
            print(f"预检通过，未签名或推送。确认上述内容后追加 --publish {confirmation}")
        elif args.publish != confirmation:
            parser.error("版本、公告或目标提交发生变化，请重新预检")
        else:
            publish(targets)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
