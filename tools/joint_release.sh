#!/usr/bin/env bash
# Run locally with authenticated gh or from Joint Release. Default is preflight only.
set -euo pipefail
bot=PallasBot/Pallas-Bot
web=$bot-WebUI
ai=$bot-AI
start=${START:-webui}
bump=${BUMP:-patch}
publish=${PUBLISH:-false}
version='^v[0-9]+\.[0-9]+\.[0-9]+$'
[[ ${BOT:?} =~ $version && ${WEBUI:?} =~ $version && ( -z ${AI:-} || $AI =~ $version ) ]]
[[ $start =~ ^(webui|bot|pypi|ai)$ && $bump =~ ^(existing|patch|minor|major)$ ]]
[[ $start != ai || -n ${AI:-} ]]
[[ $publish == true || $publish == false ]]

fail() { echo "$*" >&2; exit 1; }

api() {
  gh api -H 'X-GitHub-Api-Version: 2026-03-10' "$@"
}

write_api() {
  local repo=$1
  shift
  if [[ $repo == "$bot" && -n ${BOT_WRITE_TOKEN:-} ]]; then
    GH_TOKEN=$BOT_WRITE_TOKEN gh api -H 'X-GitHub-Api-Version: 2026-03-10' "$@"
  else
    api "$@"
  fi
}

dispatch() {
  local repo=$1 ref=$2 workflow=$3 inputs=$4 id status
  echo "[$repo] $workflow @ $ref $inputs"
  [[ $publish == true ]] || return 0
  id=$(jq -nc --arg ref "$ref" --argjson inputs "$inputs" \
    '{ref:$ref, inputs:$inputs}' |
    api "repos/$repo/actions/workflows/$workflow/dispatches" --input - --jq .workflow_run_id)
  [[ $id =~ ^[0-9]+$ ]] || { echo "未返回运行 ID，请核对 Actions，勿重复触发"; exit 1; }
  echo "https://github.com/$repo/actions/runs/$id"
  for ((i=0; i<360; i++)); do
    status=$(api "repos/$repo/actions/runs/$id" --jq '.conclusion // "pending"')
    case "$status" in
      success) return 0 ;;
      pending) sleep 15 ;;
      *) echo "$repo $workflow: $status"; exit 1 ;;
    esac
  done
  echo "等待超时，请核对运行状态后再继续"
  exit 1
}

verify_release() {
  api "repos/$1/releases/tags/$2" |
    jq -e --arg asset "$3" '(.draft or .prerelease | not) and
      any(.assets[]; .name == $asset and .state == "uploaded")' >/dev/null ||
    fail "$1 $2 缺少已发布的 $3"
}

raw_file() {
  api "repos/$1/contents/$2?ref=$3" -H 'Accept: application/vnd.github.raw+json'
}

branch_sha() {
  api "repos/$1/git/ref/heads/$2" --jq .object.sha
}

tag_exists() {
  api "repos/$1/git/ref/tags/$2" >/dev/null 2>&1
}

tag_commit() {
  api "repos/$1/commits/$2" --jq .sha
}

verify_fast_forward() {
  local repo=$1 base=$2 head=$3
  [[ $(api "repos/$repo/compare/$base...$head" --jq .behind_by) == 0 ]] ||
    fail "$repo 的 main 不是 dev 的祖先，无法快进"
}

verify_ci() {
  local repo=$1 sha=$2 runs count detail
  runs=$(api "repos/$repo/actions/workflows/ci.yml/runs?head_sha=$sha&per_page=10")
  count=$(jq '[.workflow_runs[] | select(.conclusion == "success")] | length' <<<"$runs")
  [[ $count -gt 0 ]] && return 0
  detail=$(jq -r 'if (.workflow_runs | length) == 0 then "无运行记录"
    else (.workflow_runs[0] | .status + "/" + (.conclusion // "pending")) end' <<<"$runs")
  fail "$repo ${sha:0:8} 的 CI 未通过（$detail）"
}

verify_compatibility() {
  local repo=$1 ref=$2 bot_sha=$3 minimum
  minimum=$(raw_file "$repo" release-manifest.json "$ref" |
    jq -er '.requires.bot.min_commit | select(test("^[0-9a-f]{40}$"))') ||
    fail "$repo@$ref 的 release-manifest.json 无效"
  if [[ $(api "repos/$bot/compare/$minimum...$bot_sha" --jq .behind_by) != 0 ]]; then
    fail "$BOT 尚未包含 $repo 所需的 $minimum"
  fi
}

verify_bot_dev() {
  local ver=${BOT#v} content
  content=$(raw_file "$bot" pyproject.toml dev)
  grep -Fx "version = \"$ver\"" <<<"$content" >/dev/null ||
    fail "Bot dev 的 pyproject.toml 版本不是 $ver"
  content=$(raw_file "$bot" pallas/__init__.py dev)
  grep -Fx "__version__ = \"$ver\"" <<<"$content" >/dev/null ||
    fail "Bot dev 的 pallas/__init__.py 版本不是 $ver"
  content=$(raw_file "$bot" CHANGELOG.md dev)
  grep -Fq "## [$ver]" <<<"$content" ||
    fail "Bot dev 的 CHANGELOG.md 缺少正式段 [$ver]"
  content=$(raw_file "$bot" "release-notes/$BOT.md" dev) ||
    fail "Bot dev 缺少 release-notes/$BOT.md"
  grep -q '[^[:space:]]' <<<"$content" || fail "Bot 更新公告为空"
}

next_webui_tag() {
  local current major minor patch candidate i=0
  current=$(raw_file "$web" package.json dev | jq -r .version)
  [[ $current =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]] ||
    fail "WebUI package.json version 无效：$current"
  major=${BASH_REMATCH[1]}
  minor=${BASH_REMATCH[2]}
  patch=${BASH_REMATCH[3]}
  case "$bump" in
    patch) patch=$((patch + 1)) ;;
    minor) minor=$((minor + 1)); patch=0 ;;
    major) major=$((major + 1)); minor=0; patch=0 ;;
  esac
  candidate="v${major}.${minor}.${patch}"
  while tag_exists "$web" "$candidate"; do
    i=$((i + 1))
    [[ $i -le 256 ]] || fail "WebUI 连续 patch 后仍无法得到未占用版本（$candidate）"
    patch=$((patch + 1))
    candidate="v${major}.${minor}.${patch}"
  done
  printf '%s\n' "$candidate"
}

verify_webui_dev() {
  local actual content
  actual=$(next_webui_tag)
  [[ $actual == "$WEBUI" ]] ||
    fail "WebUI 版本预检失败：按 $bump 计算应为 $actual，输入为 $WEBUI"
  content=$(raw_file "$web" CHANGELOG.md dev)
  grep -Fq "## [Unreleased]" <<<"$content" ||
    fail "WebUI dev 的 CHANGELOG.md 缺少 [Unreleased]"
  content=$(raw_file "$web" "release-notes/$WEBUI.md" dev) ||
    fail "WebUI dev 缺少 release-notes/$WEBUI.md"
  grep -q '[^[:space:]]' <<<"$content" || fail "WebUI 更新公告为空"
  verify_compatibility "$web" dev "$bot_target_sha"
}

update_branch() {
  local repo=$1 branch=$2 expected=$3 target=$4 current updated
  current=$(branch_sha "$repo" "$branch")
  [[ $current == "$expected" ]] || fail "$repo $branch 在预检后发生变化（${current:0:8}），已停止"
  [[ $current == "$target" ]] && return 0
  echo "[$repo] 快进 $branch：${current:0:8} → ${target:0:8}"
  updated=$(write_api "$repo" -X PATCH "repos/$repo/git/refs/heads/$branch" --input - --jq .object.sha \
    <<<"$(jq -nc --arg sha "$target" '{sha:$sha,force:false}')")
  [[ $updated == "$target" ]] || fail "$repo $branch 快进结果不符：${updated:0:8}"
}

create_tag() {
  local repo=$1 tag=$2 sha=$3 tag_sha
  echo "[$repo] 创建标签 $tag -> ${sha:0:8}"
  tag_sha=$(write_api "$repo" -X POST "repos/$repo/git/tags" --input - --jq .sha <<<"$(
    jq -nc --arg tag "$tag" --arg sha "$sha" --arg msg "chore(release): $tag" \
      '{tag:$tag,message:$msg,object:$sha,type:"commit"}'
  )")
  write_api "$repo" -X POST "repos/$repo/git/refs" --input - --jq .ref >/dev/null <<<"$(
    jq -nc --arg ref "refs/tags/$tag" --arg sha "$tag_sha" '{ref:$ref,sha:$sha}'
  )"
}

promote_bot() {
  if tag_exists "$bot" "$BOT"; then
    echo "[$bot] $BOT 标签已存在，跳过创建"
    return 0
  fi
  if [[ $publish == true ]]; then
    [[ ${GITHUB_ACTIONS:-} == true && -n ${BOT_WRITE_TOKEN:-} ]] ||
      fail "请通过 Joint Release 工作流创建 Bot 标签，避免触发独立发布"
    update_branch "$bot" main "$bot_main_sha" "$bot_dev_sha"
    create_tag "$bot" "$BOT" "$bot_dev_sha"
  else
    if [[ $bot_main_sha != "$bot_dev_sha" ]]; then
      echo "[$bot] 预检：将快进 main：${bot_main_sha:0:8} → ${bot_dev_sha:0:8}"
    fi
    echo "[$bot] 预检：将创建标签 $BOT -> ${bot_dev_sha:0:8}"
  fi
}

verify_web_release_branches() {
  local release_sha dev main
  release_sha=$(tag_commit "$web" "$WEBUI")
  dev=$(branch_sha "$web" dev)
  main=$(branch_sha "$web" main)
  [[ $dev == "$release_sha" && $main == "$release_sha" ]] ||
    fail "WebUI 发版提交未同时快进 dev 与 main（tag=${release_sha:0:8}, dev=${dev:0:8}, main=${main:0:8}）"
}

verify_bot_release() {
  local body
  verify_release "$bot" "$BOT" "pallas-bot-$BOT.tar.gz"
  body=$(api "repos/$bot/releases/tags/$BOT" --jq .body)
  grep -Fq "[WebUI $WEBUI]" <<<"$body" ||
    fail "Bot $BOT 的发布说明未捆绑 WebUI $WEBUI"
}

if [[ $start == webui ]]; then
  bot_main_sha=$(branch_sha "$bot" main)
  bot_dev_sha=$(branch_sha "$bot" dev)
  verify_bot_dev
  if tag_exists "$bot" "$BOT"; then
    bot_tag_sha=$(tag_commit "$bot" "$BOT")
    [[ $bot_tag_sha == "$bot_dev_sha" ]] ||
      fail "Bot 标签 $BOT 已存在，但不指向 dev 最新提交 ${bot_dev_sha:0:8}"
    [[ $bot_main_sha == "$bot_dev_sha" ]] ||
      fail "Bot 标签 $BOT 已存在，但 main 尚未快进到 dev 最新提交"
  else
    verify_fast_forward "$bot" "$bot_main_sha" "$bot_dev_sha"
  fi
  verify_ci "$bot" "$bot_dev_sha"
  bot_target_sha=$bot_dev_sha
else
  tag_exists "$bot" "$BOT" || fail "Bot 标签 $BOT 不存在；新版本请从 START=webui 运行"
  bot_target_sha=$(tag_commit "$bot" "$BOT")
  [[ $(api "repos/$bot/compare/$bot_target_sha...main" --jq .behind_by) == 0 ]] ||
    fail "Bot 标签 $BOT 尚未进入 main"
fi

if [[ $start == webui && $bump != existing ]]; then
  web_main_sha=$(branch_sha "$web" main)
  web_dev_sha=$(branch_sha "$web" dev)
  verify_fast_forward "$web" "$web_main_sha" "$web_dev_sha"
  verify_ci "$web" "$web_dev_sha"
  tag_exists "$web" "$WEBUI" &&
    fail "WebUI 标签 $WEBUI 已存在；请换版本或使用 BUMP=existing"
  verify_webui_dev
else
  tag_exists "$web" "$WEBUI" || fail "WebUI 标签 $WEBUI 不存在"
  verify_compatibility "$web" "$WEBUI" "$bot_target_sha"
  verify_release "$web" "$WEBUI" dist.zip
fi

if [[ -n ${AI:-} ]]; then
  ai_pyproject=$(raw_file "$ai" pyproject.toml main)
  grep -Fx "version = \"${AI#v}\"" <<<"$ai_pyproject" >/dev/null ||
    fail "AI main 的 pyproject.toml 版本不是 ${AI#v}"
  ai_notes=$(raw_file "$ai" "release-notes/$AI.md" main) ||
    fail "AI main 缺少 release-notes/$AI.md"
  grep -q '[^[:space:]]' <<<"$ai_notes" || fail "AI 更新公告为空"
  verify_compatibility "$ai" main "$bot_target_sha"
fi

if [[ $start == pypi || $start == ai ]]; then
  verify_bot_release
fi

echo "预检通过：Bot $BOT @ ${bot_target_sha:0:8}，WebUI $WEBUI，WebUI bump=$bump"

promote_bot
if [[ $start == webui && $bump != existing ]]; then
  if [[ $publish != true ]]; then
    echo "[$web] 预检：Release 将基于 dev ${web_dev_sha:0:8} 发版并快进 main（${web_main_sha:0:8} → 发版提交）"
  fi
  dispatch "$web" dev release.yml "{\"expected_tag\":\"$WEBUI\",\"bot_tag\":\"$BOT\",\"bump\":\"$bump\"}"
  if [[ $publish == true ]]; then
    verify_release "$web" "$WEBUI" dist.zip
    verify_web_release_branches
  fi
fi

if [[ $start == webui || $start == bot ]]; then
  dispatch "$bot" "$BOT" release.yml "{\"version\":\"$BOT\",\"webui_tag\":\"$WEBUI\"}"
fi
if [[ $publish == true || $start == pypi || $start == ai ]]; then
  verify_bot_release
fi
if [[ $start != ai ]]; then
  dispatch "$bot" "$BOT" publish-pypi-core.yml '{}'
fi
if [[ -n ${AI:-} ]]; then
  dispatch "$ai" main release.yml "{\"version\":\"$AI\",\"bot_tag\":\"$BOT\"}"
  if [[ $publish == true ]]; then verify_release "$ai" "$AI" release-manifest.json; fi
fi
