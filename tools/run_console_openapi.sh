#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

if (($# == 0)); then
  echo "usage: $0 {sync|export|check} [arguments...]" >&2
  exit 2
fi

command="$1"
shift
case "$command" in
  sync) module=tools.sync_console_openapi ;;
  export) module=tools.export_pb_webui_openapi ;;
  check) module=tools.check_console_openapi_drift ;;
  *)
    echo "unknown command: $command" >&2
    exit 2
    ;;
esac

export UV_PROJECT_ENVIRONMENT="$repo_root/tools/console-openapi/.venv"
exec uv run \
  --project "$repo_root/tools/console-openapi" \
  --group codegen \
  --locked \
  python -m "$module" "$@"
