"""Update an existing release without changing its build metadata or assets."""

import json
import os
import re
import subprocess


def replace_announcement(body: str, changelog: str, tag: str, *, announcement: str | None = None) -> str:
    if announcement is None:
        sections = re.split(r"^## ", changelog, flags=re.MULTILINE)
        (section,) = [s for s in sections if s.startswith(f"[{tag[1:]}]")]
        match = re.search(r"^### 更新公告[ \t]*\n(.*?)(?=^### |\Z)", section, re.MULTILINE | re.DOTALL)
        announcement = match[1] if match else ""
    if not announcement.strip():
        raise ValueError("本版缺少更新公告")
    prefix, heading, rest = body.partition("## 更新内容\n")
    _, link, footer = rest.partition("完整变更与修复细节见[本版 CHANGELOG]")
    if not link:
        _, link, footer = rest.partition(f"完整变更见下方提交明细。<!-- release:{tag} -->")
    elif f"/blob/{tag}/CHANGELOG.md" not in footer:
        link = ""
    if not heading or not link:
        raise ValueError("发行页结构或版本不匹配，停止自动覆盖")
    return f"{prefix}{heading}\n{announcement.strip()}\n\n{link}{footer}"


def main() -> None:
    component = os.environ["COMPONENT"]
    suffix = {"Bot": "", "WebUI": "-WebUI", "AI": "-AI"}[component]
    repo = f"PallasBot/Pallas-Bot{suffix}"
    tag = os.environ["TAG"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("需要正式版本标签")
    api = ["gh", "api"]
    release = json.loads(subprocess.check_output([*api, f"repos/{repo}/releases/tags/{tag}"]))
    announcement = os.getenv("ANNOUNCEMENT") or None
    changelog = ""
    if announcement is None and f"<!-- release:{tag} -->" in release["body"]:
        raise ValueError("请提供修订公告正文 ANNOUNCEMENT")
    if announcement is None:
        notes = subprocess.run(
            [
                *api,
                f"repos/{repo}/contents/release-notes/{tag}.md?ref=main",
                "-H",
                "Accept: application/vnd.github.raw+json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if notes.returncode and "HTTP 404" not in notes.stderr:
            raise RuntimeError(f"读取更新公告失败: {notes.stderr.strip()}")
        if notes.returncode:
            changelog = subprocess.check_output(
                [*api, f"repos/{repo}/contents/CHANGELOG.md?ref=main", "-H", "Accept: application/vnd.github.raw+json"],
                text=True,
            )
        announcement = None if notes.returncode else notes.stdout
    body = replace_announcement(release["body"], changelog, tag, announcement=announcement)
    title = f"Pallas-Bot{suffix.replace('-', ' ')} {tag}"
    print(title, body, sep="\n")
    if os.getenv("APPLY") == "true":
        subprocess.run(
            [*api, "-X", "PATCH", f"repos/{repo}/releases/{release['id']}", "--input", "-", "--silent"],
            input=json.dumps({"name": title, "body": body}),
            text=True,
            check=True,
        )


if __name__ == "__main__":
    main()
