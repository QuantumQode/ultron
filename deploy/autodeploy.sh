#!/usr/bin/env bash
# Deploy new commits on main automatically, once GitHub's tests have passed.
#
# Run every few minutes by deploy/ultron-autodeploy.timer (see README § Deploy). Each run:
#   1. fetches origin/main; stops if nothing is new, or the server's copy has local changes
#   2. waits until GitHub's checks for the new commit pass (tells you once if they fail)
#   3. waits if a scheduled message is due soon (python -m ultron.ops.deploy_window)
#   4. backs up the database, fast-forwards, rebuilds, and waits for the bot to start
#   5. if it doesn't start: restores the backup, goes back to the previous commit, rebuilds,
#      and skips that commit from then on
# Every outcome worth knowing is sent to the owner on Telegram (TELEGRAM_TOKEN and
# TELEGRAM_OWNER_ID from .env). Log: journalctl -u ultron-autodeploy
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/ultron-autodeploy"
CONTAINER=ultron
BRANCH=main
START_TIMEOUT=120 # seconds to wait for "Application started"
SETTLE=20         # seconds it must then stay up
KEEP_BACKUPS=10

cd "$REPO_DIR"
mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/lock"
flock -n 9 || { echo "Another run is in progress."; exit 0; }

log() { echo "$*"; }

env_value() { # the last KEY=value in .env, without quotes
  grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'
}

notify() {
  log "notify: $1"
  local token chat
  token="$(env_value TELEGRAM_TOKEN)"
  chat="$(env_value TELEGRAM_OWNER_ID)"
  [[ -n "$token" && -n "$chat" ]] || return 0
  # The token goes through stdin, not the command line, so `ps` can't show it
  curl -sS --max-time 15 -o /dev/null -K - \
    --data-urlencode "chat_id=$chat" --data-urlencode "text=🛠 $1" <<<"url = \"https://api.telegram.org/bot$token/sendMessage\"" ||
    log "Telegram message failed."
}

notify_once() { # $1 key, $2 text: send only if this key wasn't the last one sent
  if [[ "$(cat "$STATE_DIR/notified" 2>/dev/null)" != "$1" ]]; then
    notify "$2"
    echo "$1" >"$STATE_DIR/notified"
  fi
}

compose() { docker compose -f deploy/docker-compose.yml "$@"; }

# --- 1. Anything new? ---
if [[ "$(git rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]] || [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  notify_once "dirty-$(git rev-parse HEAD)" "Auto-deploy paused: the server's copy isn't a clean '$BRANCH' (local changes or another branch). Commit and push them from a branch, or ask Claude to tidy it."
  exit 0
fi
git fetch -q origin "$BRANCH"
# The commit the running bot was built from (what git has checked out may be newer,
# e.g. after a commit made on the server and pushed)
current="$(cat "$STATE_DIR/deployed" 2>/dev/null || git rev-parse HEAD)"
target="$(git rev-parse "origin/$BRANCH")"
[[ "$current" == "$target" ]] && exit 0
if [[ "$target" == "$(cat "$STATE_DIR/bad" 2>/dev/null)" ]]; then
  exit 0 # already rolled back once; wait for a newer push
fi
short="${target:0:7}"
subject="$(git log -1 --format=%s "$target")"
if ! git merge-base --is-ancestor HEAD "$target"; then
  notify_once "diverged-$target" "Auto-deploy paused: the server has commits that aren't on GitHub's $BRANCH, so it can't fast-forward to $short. Ask Claude to sort it out."
  exit 0
fi

# --- 2. Did GitHub's tests pass? ---
slug="$(git remote get-url origin | sed -E 's#^(git@[^:]+:|https://[^/]+/)##; s#\.git$##')"
checks="$(curl -sS --max-time 20 -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$slug/commits/$target/check-runs")" || { log "GitHub API unreachable; will retry."; exit 0; }
total="$(jq -r '.total_count // 0' <<<"$checks")"
pending="$(jq '[.check_runs[]? | select(.status != "completed")] | length' <<<"$checks")"
failed="$(jq -r '[.check_runs[]? | select(.status == "completed" and (.conclusion | IN("success","skipped","neutral") | not)) | .name] | join(", ")' <<<"$checks")"
if [[ -n "$failed" ]]; then
  notify_once "ci-$target" "Not deploying $short ($subject): GitHub tests failed ($failed). Fix it and push again."
  exit 0
fi
if [[ "$total" == "0" || "$pending" != "0" ]]; then
  log "Tests for $short still running; will retry."
  exit 0
fi

# --- 3. Is a scheduled message due soon? ---
if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" == "true" ]]; then
  window="$(docker exec "$CONTAINER" python -m ultron.ops.deploy_window 2>&1 || true)"
  case "$window" in
    wait:*) log "Waiting to deploy $short: ${window#wait: } is close."; exit 0 ;;
    clear) ;;
    *) log "Couldn't check the schedule (older image?); deploying anyway." ;;
  esac
fi

# --- 4. Back up, deploy, check ---
db_rel="$(env_value DB_PATH)"
db="$REPO_DIR/${db_rel:-data/ultron.db}"
backup="$REPO_DIR/backups/pre-deploy-$short.db"
mkdir -p "$REPO_DIR/backups"
if [[ -f "$db" ]]; then
  python3 - "$db" "$backup" <<'EOF'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
EOF
  log "Backed up the database to $backup"
fi
ls -1t "$REPO_DIR"/backups/pre-deploy-*.db 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm --

started() { # did the container log "Application started" since $1, and is it still up?
  local since="$1" waited=0
  while ((waited < START_TIMEOUT)); do
    if docker logs --since "$since" "$CONTAINER" 2>&1 | grep -q "Application started"; then
      sleep "$SETTLE"
      [[ "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$CONTAINER" 2>/dev/null)" == "true 0" ]]
      return
    fi
    sleep 5
    waited=$((waited + 5))
  done
  return 1
}

log "Deploying $short: $subject"
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
git merge -q --ff-only "$target"
if compose up -d --build 2>&1 && started "$since"; then
  count="$(git rev-list --count "$current..$target")"
  notify "Deployed $short: $subject$([[ "$count" -gt 1 ]] && echo " (+$((count - 1)) earlier commit(s))")"
  echo "$target" >"$STATE_DIR/deployed"
  rm -f "$STATE_DIR/notified"
  exit 0
fi

# --- 5. Roll back ---
tail_log="$(docker logs --tail 3 "$CONTAINER" 2>&1 | cut -c1-200 || true)"
log "Deploy of $short failed; rolling back to ${current:0:7}."
echo "$target" >"$STATE_DIR/bad"
compose stop 2>&1 || true
if [[ -f "$backup" ]]; then
  cp "$backup" "$db"
  rm -f "$db-wal" "$db-shm"
fi
git reset -q --hard "$current"
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if compose up -d --build 2>&1 && started "$since"; then
  notify "Deploy of $short ($subject) failed, so I rolled back to ${current:0:7} and restored the database from just before. It won't be retried; push a fix. Last log lines:
$tail_log"
else
  notify "⚠️ Deploy of $short failed AND the rollback to ${current:0:7} didn't start either. Ultron is probably down. Check: docker logs --tail 50 $CONTAINER"
fi
exit 1
