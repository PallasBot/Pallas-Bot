"""生成 GitHub Release 的外部贡献者致谢段。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

_PR_PATTERNS = (
    re.compile(r"\(#(\d+)\)\s*$"),
    re.compile(r"^Merge pull request #(\d+)\b"),
)
_MAINTAINER_ASSOCIATIONS = frozenset({"COLLABORATOR", "MEMBER", "OWNER"})


def extract_pr_numbers(subjects: Iterable[str]) -> list[int]:
    numbers: list[int] = []
    for subject in subjects:
        for pattern in _PR_PATTERNS:
            match = pattern.search(subject)
            if match:
                number = int(match.group(1))
                if number not in numbers:
                    numbers.append(number)
                break
    return numbers


def is_external_contributor(pull: Mapping[str, Any]) -> bool:
    user = pull.get("user") or {}
    login = str(user.get("login") or "")
    if not login or user.get("type") == "Bot" or login.endswith("[bot]"):
        return False
    association = str(pull.get("author_association") or "").upper()
    return association not in _MAINTAINER_ASSOCIATIONS


def format_thanks(logins: Iterable[str]) -> str:
    unique = sorted({login for login in logins if login}, key=str.casefold)
    if not unique:
        return ""
    mentions = "、".join(f"@{login}" for login in unique)
    return f"## 致谢\n\n感谢 {mentions} 的贡献！\n\n"


def git_subjects(previous: str, current: str) -> list[str]:
    result = subprocess.run(
        ["git", "log", "--format=%s", f"{previous}..{current}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def fetch_pull(repo: str, number: int) -> dict[str, Any] | None:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{number}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        print(f"warning: 无法读取 PR #{number}: {result.stderr.strip()}", file=sys.stderr)
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        print(f"warning: PR #{number} 返回内容无法解析", file=sys.stderr)
        return None


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit("usage: generate_release_contributors.py <previous> <current> <repo>")
    previous, current, repo = sys.argv[1:]
    if not previous:
        return
    numbers = extract_pr_numbers(git_subjects(previous, current))
    logins: list[str] = []
    for number in numbers:
        pull = fetch_pull(repo, number)
        if pull and is_external_contributor(pull):
            login = str((pull.get("user") or {}).get("login") or "")
            if login and login not in logins:
                logins.append(login)
    sys.stdout.write(format_thanks(logins))


if __name__ == "__main__":
    main()
