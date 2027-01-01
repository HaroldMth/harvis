#!/usr/bin/env bash
# Build the HARVIS TUI (rebranded OpenCode) as a standalone binary.
#
#   bash tui/build.sh              # clone/update, patch, build, install
#   bash tui/build.sh --clean      # discard local source edits first
#
# Output: ~/.harvis/bin/harvis-tui  (+ ~/.local/bin/harvis symlink)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCH_FILE="$REPO_ROOT/tui/patches/rebrand-harvis.patch"
FIX_PATCH="$REPO_ROOT/tui/patches/harvis-runtime-fixes.patch"
WORKSPACE_PATCH="$REPO_ROOT/tui/patches/harvis-sidebar-workspace.patch"
SHOW_PATCH="$REPO_ROOT/tui/patches/harvis-show-work.patch"
SRC_DIR="${HARVIS_TUI_SRC:-$HOME/.harvis/src/opencode}"
CACHE_CLONE="${HARVIS_TUI_CLONE:-/tmp/opencode-src}"
UPSTREAM="${HARVIS_TUI_UPSTREAM:-https://github.com/anomalyco/opencode.git}"
# Pinned commit the patch was made against. Bump this and the patch together.
PINNED_COMMIT="78d1c75d435130009aed5406943a2a583c0fe1e5"
BIN_DIR="$HOME/.harvis/bin"
BIN_NAME="harvis-tui"
BUN_BIN="${HARVIS_BUN:-$HOME/.bun/bin/bun}"

log() { printf '\033[1m[build]\033[0m %s\n' "$*"; }
die() { printf '\033[31m[build] %s\033[0m\n' "$*" >&2; exit 1; }

[ -x "$BUN_BIN" ] || die "bun not found at $BUN_BIN (set HARVIS_BUN)"
[ -f "$PATCH_FILE" ] || die "patch missing: $PATCH_FILE"

mkdir -p "$SRC_DIR" "$BIN_DIR"

# ── 1. Get the pinned source tree ────────────────────────────────────────────
if [ ! -d "$SRC_DIR/.git" ]; then
  if [ -d "$CACHE_CLONE/.git" ]; then
    log "copying $CACHE_CLONE -> $SRC_DIR"
    rsync -a "$CACHE_CLONE/" "$SRC_DIR/"
  else
    log "cloning $UPSTREAM"
    git clone --filter=blob:none "$UPSTREAM" "$SRC_DIR"
  fi
fi

cd "$SRC_DIR"

if [ "${1:-}" = "--clean" ]; then
  log "discarding local source edits"
  git checkout -- .
  # Patches add new files; left behind, they stop the patches applying again.
  git clean -fdq -- packages
fi

CURRENT="$(git rev-parse HEAD 2>/dev/null || echo none)"
if [ "$CURRENT" != "$PINNED_COMMIT" ]; then
  log "checking out pinned commit $PINNED_COMMIT"
  git fetch --depth=1 origin "$PINNED_COMMIT" 2>/dev/null || true
  git checkout --force "$PINNED_COMMIT" 2>/dev/null || die "cannot check out $PINNED_COMMIT"
fi

# ── 2. Apply the HARVIS rebrand patch ────────────────────────────────────────
if git apply --reverse --check "$PATCH_FILE" 2>/dev/null; then
  log "rebrand patch already applied"
elif git apply --check "$PATCH_FILE" 2>/dev/null; then
  log "applying rebrand patch"
  git apply "$PATCH_FILE"
else
  die "rebrand patch does not apply to this source tree. Run: bash tui/build.sh --clean"
fi

# ── 2b. Install the HARVIS attachment cards ─────────────────────────────────
if grep -q 'component/attachment-card' "$SRC_DIR/packages/tui/src/routes/session/group-view.tsx" 2>/dev/null; then
  log "attachment cards already installed"
else
  log "installing attachment cards"
  "${HARVIS_PYTHON:-python3}" "$REPO_ROOT/tui/patches/apply-attachment-cards.py" "$SRC_DIR"
fi

# ── 2c. Apply HARVIS runtime fixes (PTY errors, upstream errors, reload/update) ─
if [ -f "$FIX_PATCH" ]; then
  if git apply --reverse --check "$FIX_PATCH" 2>/dev/null; then
    log "runtime fixes already applied"
  elif git apply --check "$FIX_PATCH" 2>/dev/null; then
    log "applying runtime fixes"
    git apply "$FIX_PATCH"
  else
    die "runtime fixes patch does not apply. Run: bash tui/build.sh --clean"
  fi
fi

# ── 2c2. Apply HARVIS workspace and show-work patches ────────────────────────
# Show-work builds on the workspace sidebar patch, so check the last patch first
# to keep a second run idempotent.
if [ -f "$SHOW_PATCH" ] && git apply --reverse --check "$SHOW_PATCH" 2>/dev/null; then
  log "show-work patch already applied"
else
  if [ -f "$WORKSPACE_PATCH" ]; then
    if git apply --reverse --check "$WORKSPACE_PATCH" 2>/dev/null; then
      log "workspace sidebar patch already applied"
    elif git apply --check "$WORKSPACE_PATCH" 2>/dev/null; then
      log "applying workspace sidebar patch"
      git apply "$WORKSPACE_PATCH"
    else
      die "workspace sidebar patch does not apply. Run: bash tui/build.sh --clean"
    fi
  fi
  if [ -f "$SHOW_PATCH" ]; then
    if git apply --check "$SHOW_PATCH" 2>/dev/null; then
      log "applying show-work patch"
      git apply "$SHOW_PATCH"
    else
      die "show-work patch does not apply. Run: bash tui/build.sh --clean"
    fi
  fi
fi

# ── 3. Install dependencies and compile ──────────────────────────────────────
export PATH="$(dirname "$BUN_BIN"):$PATH"
log "bun install"
"$BUN_BIN" install

log "compiling single-file CLI (this takes a few minutes)"
# --skip-install: `bun install` above already fetched the host native packages.
# build.ts would otherwise re-resolve @opentui/core + @opencode/pty for every OS.
"$BUN_BIN" run --cwd packages/cli script/build.ts --single --skip-web-ui --skip-install

# ── 4. Install the binary ────────────────────────────────────────────────────
SUFFIX="$(uname -s | tr '[:upper:]' '[:lower:]')-$(uname -m | sed 's/x86_64/x64/;s/aarch64/arm64/')"
CANDIDATES=(
  "packages/cli/dist/cli-${SUFFIX}/bin/opencode"
  "packages/cli/dist/opencode-${SUFFIX}/bin/opencode"
)
SRC_BIN=""
for candidate in "${CANDIDATES[@]}"; do
  [ -x "$candidate" ] && SRC_BIN="$candidate" && break
done
[ -n "$SRC_BIN" ] || SRC_BIN="$(find packages/cli/dist -type f -name opencode -perm -u+x 2>/dev/null | head -n 1)"
[ -n "$SRC_BIN" ] || die "compiled binary not found under packages/cli/dist"

install -m 0755 "$SRC_BIN" "$BIN_DIR/$BIN_NAME"
log "installed $BIN_DIR/$BIN_NAME"

mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/harvis" <<EOF
#!/usr/bin/env bash
export OPENCODE_CONFIG="\${OPENCODE_CONFIG:-\$HOME/.harvis/opencode.json}"
export OPENCODE_CONFIG_DIR="\${OPENCODE_CONFIG_DIR:-\$HOME/.harvis/tui}"
export HARVIS_BRIDGE_URL="\${HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}"
export HARVIS_WORKSPACE_URL="\${HARVIS_WORKSPACE_URL:-http://127.0.0.1:18793}"
if [ -z "\${HARVIS_REPO:-}" ]; then
  for _cand in "\$HOME/HARVIS" "\$HOME/Harvis"; do
    if [ -f "\$_cand/scripts/sync-env.py" ]; then HARVIS_REPO="\$_cand"; break; fi
  done
  if [ -z "\${HARVIS_REPO:-}" ] && [ -f "$REPO_ROOT/scripts/sync-env.py" ]; then
    HARVIS_REPO="$REPO_ROOT"
  fi
  unset _cand
fi
export HARVIS_REPO="\${HARVIS_REPO:-\$HOME/Harvis}"
if [ "\${1:-}" = "update" ]; then
  shift
  if [ -x "\$HARVIS_REPO/.venv/bin/python" ] && [ -f "\$HARVIS_REPO/scripts/update.py" ]; then
    exec "\$HARVIS_REPO/.venv/bin/python" "\$HARVIS_REPO/scripts/update.py" "\$@"
  fi
  exec python3 "\$HARVIS_REPO/scripts/update.py" "\$@"
fi
if [ -x "\$HARVIS_REPO/.venv/bin/python" ] && [ -f "\$HARVIS_REPO/scripts/sync-env.py" ]; then
  "\$HARVIS_REPO/.venv/bin/python" "\$HARVIS_REPO/scripts/sync-env.py" >/dev/null 2>&1 || true
fi
if [ -z "\${TOKENHARBOR_API_KEY:-}" ] && [ -f "\$HOME/.tokens" ]; then
  _th_key="\$(grep -m1 '^TOKENHARBOR_API_KEY=' "\$HOME/.tokens" 2>/dev/null | cut -d= -f2-)"
  [ -n "\$_th_key" ] && export TOKENHARBOR_API_KEY="\$_th_key"
  unset _th_key
fi
exec "\$HOME/.harvis/bin/$BIN_NAME" "\$@"
EOF
chmod 0755 "$HOME/.local/bin/harvis"
log "installed wrapper ~/.local/bin/harvis -> $BIN_DIR/$BIN_NAME"

"$BIN_DIR/$BIN_NAME" --version >/dev/null 2>&1 || die "binary smoke test failed"
log "done: $("$BIN_DIR/$BIN_NAME" --version 2>&1 | head -n 1)"
