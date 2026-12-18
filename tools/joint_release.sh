#!/usr/bin/env bash
# Run locally with authenticated gh or from Joint Release. No git writes here.
set -euo pipefail
bot=PallasBot/Pallas-Bot
web=$bot-WebUI
ai=$bot-AI
start=${START:-webui}
bump=${BUMP:-existing}
publish=${PUBLISH:-false}
version='^v[0-9]+\.[0-9]+\.[0-9]+$'
[[ ${BOT:?} =~ $version && ${WEBUI:?} =~ $version && ( -z ${AI:-} || $AI =~ $version ) ]]
[[ $start =~ ^(webui|bot|pypi|ai)$ && $bump =~ ^(existing|patch|minor|major)$ ]]
[[ $start != ai || -n ${AI:-} ]]
[[ $publish == true || $publish == false ]]

dispatch() {
  local repo=$1 ref=$2 workflow=$3 inputs=$4 id status
  echo "[$repo] $workflow @ $ref $inputs"
  [[ $publish == true ]] || return 0
  id=$(jq -nc --arg ref "$ref" --argjson inputs "$inputs" \
    '{ref:$ref, inputs:$inputs}' |
    gh api "repos/$repo/actions/workflows/$workflow/dispatches" -H 'X-GitHub-Api-Version: 2026-03-10' \
      --input - --jq .workflow_run_id)
  [[ $id =~ ^[0-9]+$ ]] || { echo "未返回运行 ID，请核对 Actions，勿重复触发"; exit 1; }
  echo "https://github.com/$repo/actions/runs/$id"
  for ((i=0; i<360; i++)); do
    status=$(gh api "repos/$repo/actions/runs/$id" --jq '.conclusion // "pending"')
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
  gh api "repos/$1/releases/tags/$2" |
    jq -e --arg asset "$3" '(.draft or .prerelease | not) and
      any(.assets[]; .name == $asset and .state == "uploaded")' >/dev/null
}

verify_compatibility() {
  local minimum
  minimum=$(gh api "repos/$1/contents/release-manifest.json?ref=$2" -H 'Accept: application/vnd.github.raw+json' |
    jq -er '.requires.bot.min_commit | select(test("^[0-9a-f]{40}$"))')
  if [[ $(gh api "repos/$bot/compare/$minimum...$BOT" --jq .behind_by) != 0 ]]; then
    echo "$BOT 尚未包含 $1 所需的 $minimum"
    exit 1
  fi
}

gh api "repos/$bot/git/ref/tags/$BOT" --silent
test "$(gh api "repos/$bot/compare/$BOT...main" --jq .behind_by)" = 0
web_ref=$WEBUI
if [[ $start == webui && $bump != existing ]]; then web_ref=main; fi
verify_compatibility "$web" "$web_ref"
if [[ -n ${AI:-} ]]; then
  gh api "repos/$ai/contents/pyproject.toml?ref=main" -H 'Accept: application/vnd.github.raw+json' |
    grep -Fx "version = \"${AI#v}\"" >/dev/null
  verify_compatibility "$ai" main
fi
if [[ $start == webui && $bump != existing ]]; then
  dispatch "$web" main release.yml "{\"expected_tag\":\"$WEBUI\",\"bot_tag\":\"$BOT\",\"bump\":\"$bump\"}"
fi
if [[ $publish == true || $start != webui || $bump == existing ]]; then
  verify_release "$web" "$WEBUI" dist.zip
fi
if [[ $start == webui || $start == bot ]]; then
  dispatch "$bot" "$BOT" release.yml "{\"version\":\"$BOT\",\"webui_tag\":\"$WEBUI\"}"
fi
if [[ $publish == true || $start == pypi || $start == ai ]]; then
  verify_release "$bot" "$BOT" "pallas-bot-$BOT.tar.gz"
  gh api "repos/$bot/releases/tags/$BOT" --jq .body | grep -F "[WebUI $WEBUI]" >/dev/null
fi
if [[ $start != ai ]]; then
  dispatch "$bot" "$BOT" publish-pypi-core.yml '{}'
fi
if [[ -n ${AI:-} ]]; then
  dispatch "$ai" main release.yml "{\"version\":\"$AI\",\"bot_tag\":\"$BOT\"}"
  if [[ $publish == true ]]; then verify_release "$ai" "$AI" release-manifest.json; fi
fi
