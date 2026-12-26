#!/usr/bin/env bash
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
VENV="$ROOT/.venv"

# ── Helpers ────────────────────────────────────────────────────────────────────
bold()  { printf "\033[1m%s\033[0m\n" "$*"; }
info()  { printf "\033[36m→\033[0m %s\n" "$*"; }
ok()    { printf "\033[32m✓\033[0m %s\n" "$*"; }
err()   { printf "\033[31m✗\033[0m %s\n" "$*" >&2; exit 1; }

# ── Venv ───────────────────────────────────────────────────────────────────────
ensure_venv() {
  if [ ! -d "$VENV" ]; then
    info "Creating virtual environment..."
    python3 -m venv "$VENV"
    ok "Virtual environment created at .venv"
  fi
  source "$VENV/bin/activate"
}

# ── Install ────────────────────────────────────────────────────────────────────
install() {
  local app_dir="$1"
  local req="$app_dir/requirements.txt"
  ensure_venv
  if [ -f "$req" ]; then
    info "Installing dependencies from $req..."
    pip install -q -r "$req"
    ok "Dependencies installed"
  else
    err "No requirements.txt found in $app_dir"
  fi
}

# ── Run ────────────────────────────────────────────────────────────────────────
run_streamlit() {
  local app="$1"
  source "$VENV/bin/activate"
  info "Starting $app..."
  # Streamlit's default port (8501) must match redirect_uri in the auth secret;
  # to run on another port, override auth.redirect_uri in the app's config.json.
  cd "$ROOT"
  streamlit run "$app"
}

run_python() {
  local app="$1"
  source "$VENV/bin/activate"
  info "Starting $app..."
  python "$app"
}

run_node() {
  [ -d "$ROOT/debate" ] || err "Debate Arena is not part of this repository"
  info "Starting Debate Arena..."
  node "$ROOT/debate/server.js"
}

# ── Menu ───────────────────────────────────────────────────────────────────────
show_menu() {
  echo ""
  bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  bold "         AI UI — Launch Menu"
  bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  echo "  1) AI UI Hub          (Streamlit — sign in, then Chat)"
  if [ -d "$ROOT/debate" ]; then
    echo "  2) Debate Arena       (Node.js)"
  fi
  echo "  3) Chat UI            (Streamlit, standalone)"
  if [ -d "$ROOT/python/search_cli" ]; then
    echo "  4) Search CLI         (Python)"
  fi
  if [ -d "$ROOT/python/scraper" ]; then
    echo "  5) Scraper            (Python)"
  fi
  echo "  i) Install all Python dependencies"
  echo "  q) Quit"
  bold "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  printf "Choose: "
}

install_all() {
  ensure_venv
  for app in chat search_cli scraper; do
    [ -d "$ROOT/python/$app" ] || continue
    info "Installing $app dependencies..."
    pip install -q -r "$ROOT/python/$app/requirements.txt"
    ok "$app done"
  done
}

# ── Entry point ────────────────────────────────────────────────────────────────
# Allow direct usage: ./start.sh [hub|debate|chat|search_cli|scraper|install]
run_hub() {
  install "$ROOT/python/chat"
  run_streamlit "$ROOT/python/hub.py"
}

case "${1:-}" in
  hub)        run_hub ;;
  debate)     run_node ;;
  chat)       install "$ROOT/python/chat"       && run_streamlit "$ROOT/python/chat/app_chat.py" ;;
  search_cli) install "$ROOT/python/search_cli" && run_python    "$ROOT/python/search_cli/app_search_cli.py" ;;
  scraper)    install "$ROOT/python/scraper"    && run_python    "$ROOT/python/scraper/app_scraper.py" ;;
  install)    install_all ;;
  *)
    while true; do
      show_menu
      read -r choice
      case "$choice" in
        1) run_hub ;;
        2) run_node ;;
        3) install "$ROOT/python/chat"       && run_streamlit "$ROOT/python/chat/app_chat.py" ;;
        4) install "$ROOT/python/search_cli" && run_python    "$ROOT/python/search_cli/app_search_cli.py" ;;
        5) install "$ROOT/python/scraper"    && run_python    "$ROOT/python/scraper/app_scraper.py" ;;
        i) install_all ;;
        q) exit 0 ;;
        *) printf "Invalid choice\n" ;;
      esac
    done
    ;;
esac
