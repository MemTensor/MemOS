#!/usr/bin/env bash
# install.sh — one-command installer for @memtensor/memos-local-plugin.
#
# Usage:
#   bash install.sh                        # install latest from npm
#   bash install.sh --version 2.0.0        # install specific npm version
#   bash install.sh --version ./pkg.tgz    # use a local tarball
#
# Interactive: with a TTY we ask where to install (OpenClaw / Hermes /
# DeepSeek Harness / both legacy agents). Press ENTER for auto-detect.
# Non-TTY falls straight to auto-detect. macOS + Linux only.
#
# Design notes:
#   - Each agent runs its OWN viewer on its OWN well-known port:
#       openclaw → :18799
#       hermes   → :18800
#       dsh      → :18801
#     Ports are intentionally fixed and not configurable by the
#     installer — having two agents share one port (the previous
#     "hub/peer" model) caused too many sharp edges (read-only
#     panels, dropped writes, mid-session ownership flips). Picking
#     a port at install time would also raise the question of
#     "which agent does this port belong to?" — we'd rather not
#     have that conversation.
#   - Each agent keeps its own SQLite DB under `~/.<agent>/memos-plugin/`.
#     There is no cross-agent memory in one UI; if both are installed
#     the root path on either viewer shows a small picker that links
#     to the other agent's port.
#   - All install logic is self-contained: Node bootstrap, tarball
#     resolution, better-sqlite3 rebuild, config patching, gateway
#     restart, viewer-readiness wait. No separate sub-scripts.

set -euo pipefail

# ─── Colors ────────────────────────────────────────────────────────────────
GREEN='\033[0;32m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
DIM='\033[2m'
NC='\033[0m'

info()    { printf "  ${BLUE}›${NC} %b\n" "$*"; }
success() { printf "  ${GREEN}✔${NC} %b\n" "$*"; }
warn()    { printf "  ${YELLOW}⚠${NC}  %b\n" "$*" >&2; }
error()   { printf "  ${RED}✘${NC} %b\n" "$*" >&2; }
die()     { error "$*"; exit 1; }

header() {
  local text="$*"
  local pad_total=$((46 - ${#text}))
  (( pad_total < 0 )) && pad_total=0
  local padding=""
  local i; for ((i=0; i<pad_total; i++)); do padding+=" "; done
  echo
  printf "  ${BOLD}${BLUE}┌──────────────────────────────────────────────────┐${NC}\n"
  printf "  ${BOLD}${BLUE}│${NC}  ${BOLD}%s${NC}%s  ${BOLD}${BLUE}│${NC}\n" "${text}" "${padding}"
  printf "  ${BOLD}${BLUE}└──────────────────────────────────────────────────┘${NC}\n"
  echo
}

STEP_CURRENT=0
step() {
  STEP_CURRENT=$((STEP_CURRENT + 1))
  printf "  ${BOLD}${CYAN}[%d]${NC} %s\n" "${STEP_CURRENT}" "$*"
}

banner() {
  local ver="${VERSION_ARG:-latest}"
  echo
  printf "  ${BOLD}${BLUE}┌──────────────────────────────────────────────────┐${NC}\n"
  printf "  ${BOLD}${BLUE}│${NC}                                                  ${BOLD}${BLUE}│${NC}\n"
  printf "  ${BOLD}${BLUE}│${NC}   🧠  ${BOLD}MemOS Local Plugin Installer${NC}               ${BOLD}${BLUE}│${NC}\n"
  printf "  ${BOLD}${BLUE}│${NC}                                                  ${BOLD}${BLUE}│${NC}\n"
  printf "  ${BOLD}${BLUE}└──────────────────────────────────────────────────┘${NC}\n"
  printf "  ${DIM}Package: ${NPM_PACKAGE}  ·  Version: ${ver}${NC}\n"
  echo
}

# ─── Constants ─────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"
PLUGIN_ID="memos-local-plugin"
NPM_PACKAGE="@memtensor/memos-local-plugin"
# Per-agent viewer ports are fixed (see header design notes).
OPENCLAW_PORT="18799"
HERMES_PORT="18800"
DSH_PORT="18801"
DSH_PNPM_VERSION="11.7.0"
REQUIRED_NODE_MAJOR=22
OPENCLAW_RUNTIME_ENTRY="./dist/adapters/openclaw/index.js"
# Older plugin IDs disabled on install so they don't fight for the
# memory slot. We never touch the old plugin's data.
LEGACY_PLUGIN_IDS=("memos-local-openclaw-plugin")

# ─── Args ─────────────────────────────────────────────────────────────────
VERSION_ARG=""
AGENT_SELECTION=""
DSH_PROFILE="web"
DSH_PROFILE_EXPLICIT="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION_ARG="${2:-}"; shift 2 ;;
    --agent|--target)
      AGENT_SELECTION="${2:-}"
      case "${AGENT_SELECTION}" in
        auto|openclaw|hermes|dsh|all) ;;
        *) die "--agent must be one of: auto, openclaw, hermes, dsh, all" ;;
      esac
      shift 2
      ;;
    --profile)
      DSH_PROFILE="${2:-}"
      [[ -n "${DSH_PROFILE}" ]] || die "--profile requires a DSH profile name"
      [[ "${DSH_PROFILE}" =~ ^[A-Za-z0-9._-]+$ ]] \
        || die "--profile may contain only letters, numbers, '.', '_' and '-'"
      DSH_PROFILE_EXPLICIT="true"
      shift 2
      ;;
    --port)
      die "--port is no longer supported. Each agent uses a fixed port: \
openclaw → :${OPENCLAW_PORT}, hermes → :${HERMES_PORT}." ;;
    -h|--help)
      cat <<EOF
Usage:
  bash install.sh                                # latest from npm
  bash install.sh --version X.Y.Z                # specific npm version
  bash install.sh --version ./pkg.tgz            # local tarball
  bash install.sh --agent hermes                 # install one target
  bash install.sh --agent dsh --profile web      # install into a DSH profile
  bash install.sh --agent openclaw|hermes|dsh|all

"all" keeps its existing meaning: installed OpenClaw + Hermes targets.
Select DSH explicitly with --agent dsh.

Hermes desktop/custom installs (environment variables):
  HERMES_INSTALL_DIR  Actual Hermes backend source directory
  HERMES_PYTHON       Python executable used by that Hermes installation
  HERMES_HOME         Hermes data/config directory (default: ~/.hermes)
Paths containing spaces are supported; quote environment variable values.

Each agent runs its viewer on a fixed port:
  openclaw → http://127.0.0.1:${OPENCLAW_PORT}
  hermes   → http://127.0.0.1:${HERMES_PORT}
  dsh      → http://127.0.0.1:${DSH_PORT}
EOF
      exit 0
      ;;
    *) die "Unknown argument: $1 (see --help for supported options)" ;;
  esac
done

# ─── Platform ─────────────────────────────────────────────────────────────
OS_NAME="$(uname -s)"
case "${OS_NAME}" in
  Darwin|Linux) ;;
  *) die "Unsupported platform: ${OS_NAME}. macOS and Linux only." ;;
esac

# ─── Node bootstrap ───────────────────────────────────────────────────────
node_major() {
  command -v node >/dev/null 2>&1 || { echo "0"; return; }
  node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1
}

download_to_file() {
  local url="$1" out="$2"
  if command -v curl >/dev/null 2>&1; then curl -fsSL "${url}" -o "${out}"; return $?; fi
  if command -v wget >/dev/null 2>&1; then wget -q "${url}" -O "${out}"; return $?; fi
  return 1
}

run_with_privilege() {
  if [[ "$(id -u)" -eq 0 ]]; then "$@"; else sudo "$@"; fi
}

install_node_mac() {
  command -v brew >/dev/null 2>&1 || die "Homebrew required on macOS. Install https://brew.sh first."
  info "Installing Node.js 22 via Homebrew..."
  brew install node@22 >/dev/null
  brew link node@22 --overwrite --force >/dev/null 2>&1 || true
  local p; p="$(brew --prefix node@22 2>/dev/null || true)"
  [[ -n "${p}" && -x "${p}/bin/node" ]] && export PATH="${p}/bin:${PATH}"
}

install_node_linux() {
  local tmp installer url
  tmp="$(mktemp)"
  if command -v apt-get >/dev/null 2>&1; then
    installer="apt"; url="https://deb.nodesource.com/setup_22.x"
  elif command -v dnf >/dev/null 2>&1; then
    installer="dnf"; url="https://rpm.nodesource.com/setup_22.x"
  elif command -v yum >/dev/null 2>&1; then
    installer="yum"; url="https://rpm.nodesource.com/setup_22.x"
  else
    die "No supported package manager. Install Node.js ≥ ${REQUIRED_NODE_MAJOR} manually."
  fi
  info "Installing Node.js 22 via ${installer}..."
  download_to_file "${url}" "${tmp}" || die "Failed to download Node setup script."
  run_with_privilege bash "${tmp}"
  case "${installer}" in
    apt) run_with_privilege apt-get update -qq && run_with_privilege apt-get install -y -qq nodejs ;;
    dnf) run_with_privilege dnf install -y -q nodejs ;;
    yum) run_with_privilege yum install -y -q nodejs ;;
  esac
  rm -f "${tmp}"
}

ensure_node() {
  local current; current="$(node_major)"
  if ! [[ "${current}" =~ ^[0-9]+$ ]] || (( current < REQUIRED_NODE_MAJOR )); then
    die "Node.js >= ${REQUIRED_NODE_MAJOR} is required. Upgrade the actual host runtime before installing; the existing plugin has not been replaced."
  fi

  success "Node.js $(node -v)"
}

# ─── Detect hosts ─────────────────────────────────────────────────────────
HAS_OPENCLAW="false"
HAS_HERMES="false"
HAS_DSH="false"
[[ -d "${HOME}/.openclaw" ]] && HAS_OPENCLAW="true"
if [[ -d "${HERMES_HOME:-${HOME}/.hermes}" || -n "${HERMES_INSTALL_DIR:-}" || -n "${HERMES_PYTHON:-}" ]] \
   || command -v hermes >/dev/null 2>&1; then
  HAS_HERMES="true"
fi

find_openclaw_cli() {
  command -v openclaw 2>/dev/null && return 0
  [[ -x "${HOME}/.local/bin/openclaw" ]] && { echo "${HOME}/.local/bin/openclaw"; return 0; }
  return 1
}

find_dsh_cli() {
  command -v dsh 2>/dev/null && return 0
  [[ -x "${HOME}/.local/bin/dsh" ]] && { echo "${HOME}/.local/bin/dsh"; return 0; }
  return 1
}

find_dsh_cli >/dev/null 2>&1 && HAS_DSH="true"

# ─── Interactive picker ───────────────────────────────────────────────────
pick_agents_interactively() {
  [[ -n "${AGENT_SELECTION}" ]] && return 0
  echo
  printf "  ${BOLD}Detected agents:${NC}\n"
  if [[ "${HAS_OPENCLAW}" == "true" ]]; then
    printf "    ${GREEN}●${NC}  OpenClaw   ${DIM}~/.openclaw${NC}\n"
  else
    printf "    ${DIM}○  OpenClaw   (not installed)${NC}\n"
  fi
  if [[ "${HAS_HERMES}" == "true" ]]; then
    printf "    ${GREEN}●${NC}  Hermes     ${DIM}~/.hermes${NC}\n"
  else
    printf "    ${DIM}○  Hermes     (not installed)${NC}\n"
  fi
  if [[ "${HAS_DSH}" == "true" ]]; then
    printf "    ${GREEN}●${NC}  DSH        ${DIM}$(find_dsh_cli)${NC}\n"
  else
    printf "    ${DIM}○  DSH        (not installed)${NC}\n"
  fi
  echo
  local choice
  if [[ ! -t 0 ]]; then
    info "Non-interactive mode — auto-detecting agents"
    choice=""
  else
    printf "  ${BOLD}Install into which agent?${NC}\n\n"
    printf "    ${DIM}[Enter]${NC}  🔍  Auto-detect\n"
    printf "        ${DIM}[1]${NC}  🦞  OpenClaw only\n"
    printf "        ${DIM}[2]${NC}  👩  Hermes only\n"
    printf "        ${DIM}[3]${NC}  📦  Both\n"
    printf "        ${DIM}[4]${NC}  🐋  DeepSeek Harness only\n"
    printf "        ${DIM}[q]${NC}  🚪  Quit\n"
    echo
    printf "  Choice: "
    read -r choice || choice=""
  fi
  case "${choice}" in
    "")  AGENT_SELECTION="auto" ;;
    1)   AGENT_SELECTION="openclaw" ;;
    2)   AGENT_SELECTION="hermes" ;;
    3)   AGENT_SELECTION="all" ;;
    4)   AGENT_SELECTION="dsh" ;;
    q|Q) info "Aborted."; exit 0 ;;
    *)   die "Invalid choice: ${choice}" ;;
  esac
}

# ─── Resolve tarball ──────────────────────────────────────────────────────
BUILT_TARBALL=""
STAGE_DIR=""
DSH_PNPM_TEMP_DIR=""
SOURCE_KIND=""   # "path" for a local file, "npm" otherwise
SOURCE_SPEC=""
GATEWAY_RECOVERY_BIN=""
GATEWAY_RECOVERY_STATE="inactive"
HERMES_STAGED_PREFIX=""
HERMES_PREFIX_BACKUP_ROOT=""
HERMES_LIVE_PREFIX=""
HERMES_PREFIX_SWAPPED="false"

cleanup_install_state() {
  if declare -F rollback_hermes_install >/dev/null 2>&1; then
    rollback_hermes_install
  fi
  if [[ "${GATEWAY_RECOVERY_STATE:-inactive}" == "needs_recovery" \
        && -n "${GATEWAY_RECOVERY_BIN:-}" ]]; then
    local recovery_out=""
    if ! recovery_out="$("${GATEWAY_RECOVERY_BIN}" gateway start 2>&1)"; then
      warn "OpenClaw gateway recovery failed; the gateway may still be stopped."
      if [[ -n "${recovery_out}" ]]; then
        printf '%s\n' "${recovery_out}" | sed 's/^/       /' >&2
      fi
    fi
  fi
  if [[ -n "${STAGE_DIR}" && -d "${STAGE_DIR}" ]]; then
    rm -rf -- "${STAGE_DIR}"
  fi
  if [[ -n "${DSH_PNPM_TEMP_DIR}" && -d "${DSH_PNPM_TEMP_DIR}" ]]; then
    rm -rf -- "${DSH_PNPM_TEMP_DIR}"
  fi
}
trap cleanup_install_state EXIT

resolve_source_spec() {
  if [[ -n "${VERSION_ARG}" && -f "${VERSION_ARG}" ]]; then
    local absolute_path
    absolute_path="$(cd "$(dirname "${VERSION_ARG}")" && pwd)/$(basename "${VERSION_ARG}")"
    SOURCE_KIND="path"
    SOURCE_SPEC="${absolute_path}"
    return 0
  fi

  if [[ -z "${VERSION_ARG}" ]]; then
    SOURCE_SPEC="${NPM_PACKAGE}"
  else
    SOURCE_SPEC="${NPM_PACKAGE}@${VERSION_ARG}"
  fi
  SOURCE_KIND="npm"
}

resolve_tarball() {
  resolve_source_spec
  STAGE_DIR="$(mktemp -d)"

  if [[ "${SOURCE_KIND}" == "path" ]]; then
    BUILT_TARBALL="${SOURCE_SPEC}"
    success "Using local tarball: ${BUILT_TARBALL}"
    return 0
  fi

  info "Downloading ${SOURCE_SPEC} from npm …"
  (cd "${STAGE_DIR}" && npm pack "${SOURCE_SPEC}" --loglevel=error >/dev/null 2>&1)
  BUILT_TARBALL="$(ls "${STAGE_DIR}"/*.tgz 2>/dev/null | head -1)"
  [[ -n "${BUILT_TARBALL}" && -f "${BUILT_TARBALL}" ]] \
    || die "npm pack failed for ${SOURCE_SPEC}. Check the npm registry or pass a local path via --version ./pkg.tgz"
  success "Package ready: $(basename "${BUILT_TARBALL}")"
}

# ─── Deploy tarball into a prefix + rebuild native deps ───────────────────
#
# Hermes's layout puts the plugin source AND the runtime home in the same
# directory (${HOME}/.hermes/memos-plugin/). That means data/memos.db,
# config.yaml, logs/, skills/, daemon/, .auth.json all live next to the
# source files the tarball ships. A naive `rm -rf ${prefix}` would wipe
# the user's memory DB on every re-install.
#
# We mitigate that by preserving a well-known allowlist of user-data
# artefacts across replacement. Dependencies are staged afresh and verified
# before any existing deployment is changed.
deploy_tarball_to_prefix() {
  local prefix="$1"
  local staged_prefix
  staged_prefix="$(mktemp -d)"
  tar xzf "${BUILT_TARBALL}" -C "${staged_prefix}" --strip-components=1 \
    || { rm -rf "${staged_prefix}"; die "Package extraction failed; existing installation is unchanged."; }
  [[ -f "${staged_prefix}/package.json" ]] \
    || { rm -rf "${staged_prefix}"; die "Staged package.json missing; existing installation is unchanged."; }
  step "Installing npm dependencies"
  local node_bin node_dir node_version
  node_bin="$(command -v node || true)"
  [[ -n "${node_bin}" && -x "${node_bin}" ]] || die "Node.js not found after bootstrap."
  node_dir="$(dirname "${node_bin}")"
  node_version="$("${node_bin}" -v 2>/dev/null || echo "unknown")"
  printf "%s\n" "${node_bin}" > "${staged_prefix}/.memos-node-bin"
  # npm 11 still resolves omitted devDependency peer trees unless legacy peer
  # resolution is requested. DSH peers are intentionally absent from the
  # standalone OpenClaw/Hermes runtime.
  ( cd "${staged_prefix}" && PATH="${node_dir}:${PATH}" MEMOS_SKIP_SETUP=1 npm install --omit=dev --legacy-peer-deps --strict-allow-scripts --engine-strict --no-fund --no-audit --loglevel=error ) || { rm -rf "${staged_prefix}"; die "Dependency staging failed; existing installation is unchanged."; }
  [[ -d "${staged_prefix}/node_modules" ]] || die "npm install failed in ${staged_prefix}"

  step "Verifying SQLite prebuilt runtime"
  ( cd "${staged_prefix}" && "${node_bin}" -e 'const Database = require("better-sqlite3"); const db = new Database(":memory:"); try { db.exec("CREATE TABLE probe (value TEXT)"); db.prepare("INSERT INTO probe VALUES (?)").run("ok"); if (db.prepare("SELECT value FROM probe").get().value !== "ok") throw new Error("SQLite probe failed"); } finally { db.close(); }' ) \
    || { rm -rf "${staged_prefix}"; die "SQLite prebuilt cannot load in ${node_bin}. Existing installation is unchanged; no source rebuild was attempted."; }
  success "better-sqlite3 native module OK"
  success "Dependencies ready"
  step "Deploying to ${prefix}"
  local saved_dir=""
  local preserve=(data logs skills daemon .migrations config.yaml .auth.json)
  if [[ -d "${prefix}" ]]; then
    saved_dir="$(mktemp -d)"
    local item
    for item in "${preserve[@]}"; do
      if [[ -e "${prefix}/${item}" ]]; then
        mkdir -p "$(dirname "${saved_dir}/${item}")"
        mv "${prefix}/${item}" "${saved_dir}/${item}"
      fi
    done
    rm -rf "${prefix}"
    mkdir -p "${prefix}"
    cp -R "${staged_prefix}/." "${prefix}/"
    for item in "${preserve[@]}"; do
      if [[ -e "${saved_dir}/${item}" ]]; then
        rm -rf "${prefix}/${item}"
        mv "${saved_dir}/${item}" "${prefix}/${item}"
      fi
    done
    rm -rf "${saved_dir}"
  else
    mkdir -p "${prefix}"
    cp -R "${staged_prefix}/." "${prefix}/"
  fi
  [[ -f "${prefix}/package.json" ]] || die "Extraction failed: ${prefix}/package.json missing"
  rm -rf "${staged_prefix}"
  success "Verified package deployed"

  warn "Local MiniLM model weights are not bundled."
  printf "       ${DIM}If embedding.provider is local, the first Viewer test or use downloads about 23 MB from Hugging Face.${NC}\n"
}

# ─── Generate runtime config.yaml ─────────────────────────────────────────
# The template ships with the right per-agent port baked in
# (`templates/config.openclaw.yaml` → 18799,
#  `templates/config.hermes.yaml` → 18800), so we don't have to
# rewrite `port:` here. Existing files are left untouched.
ensure_runtime_home() {
  local agent="$1" home_dir="$2" prefix="$3"
  mkdir -p "${home_dir}/data" "${home_dir}/skills" "${home_dir}/logs" "${home_dir}/daemon"
  chmod 700 "${home_dir}"

  local template="${prefix}/templates/config.${agent}.yaml"
  [[ ! -f "${template}" ]] && template="${SCRIPT_DIR}/templates/config.${agent}.yaml"
  if [[ ! -f "${template}" ]]; then
    warn "Template missing: config.${agent}.yaml"
    return 0
  fi

  local target="${home_dir}/config.yaml"
  if [[ -f "${target}" ]]; then
    success "config.yaml exists — kept as-is"
  else
    cp "${template}" "${target}"
    chmod 600 "${target}"
    success "Wrote ${target} from template"
  fi
}

# ─── Daemon log cap — bound the daemon's stdout/stderr redirect ───────────
# The bridge daemon's start log is a plain shell redirect, so the rotating
# file logger inside the plugin never sees it. Without a cap the file grows
# whole life of a daemon session (59 MB / 287,895 lines measured in the
# field — https://github.com/MemTensor/MemOS/issues/2379). The launch
# redirect truncates the active log anyway, so this only bounds retained
# history at install time: a running daemon can still grow the active log
# without limit between installs. Call this before every daemon launch:
# if the active log exceeds the cap, keep only the tail (up to the cap)
# as a single `.1` generation.
DAEMON_LOG_MAX_BYTES=$((10 * 1024 * 1024))
rotate_oversized_log() {
  local log_path="$1"
  local max_bytes="${2:-${DAEMON_LOG_MAX_BYTES}}"
  [[ -f "${log_path}" ]] || return 0
  local size
  # BSD wc pads its output with spaces; GNU wc does not. Strip whitespace
  # so the numeric guard holds on both (an unparsable size is a no-op).
  size="$(wc -c <"${log_path}" 2>/dev/null || true)"
  size="${size//[[:space:]]/}"
  [[ "${size}" =~ ^[0-9]+$ ]] || return 0
  (( size <= max_bytes )) && return 0
  rm -f "${log_path}.1"
  mv "${log_path}" "${log_path}.1" 2>/dev/null || return 0
  # Keep only the tail of the rolled generation so `.1` itself stays
  # bounded (the pre-rotation file can be arbitrarily larger than the cap).
  if [[ "${size}" -gt "${max_bytes}" ]]; then
    tail -c "${max_bytes}" "${log_path}.1" >"${log_path}.1.tmp" 2>/dev/null \
      && mv -f "${log_path}.1.tmp" "${log_path}.1" || rm -f "${log_path}.1.tmp"
  fi
  : >"${log_path}"
  return 0
}

# ─── Wait for viewer — spin until HTTP endpoint actually responds ─────────
wait_for_viewer() {
  local port="$1"
  local url="http://127.0.0.1:${port}"
  local timeout="${2:-60}"
  local frames=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
  local idx=0
  local elapsed=0
  local spin_tick=0

  while (( elapsed < timeout )); do
    if command -v curl >/dev/null 2>&1 && curl -fsS --max-time 1 "${url}/" >/dev/null 2>&1; then
      printf "\r\033[K"
      success "Memory Viewer is ready: ${CYAN}${url}${NC}"
      return 0
    fi
    printf "\r  ${BLUE}%s${NC}  Starting Memory Viewer ${DIM}(%ds)${NC} …" "${frames[idx]}" "${elapsed}"
    idx=$(((idx + 1) % ${#frames[@]}))
    sleep 0.12
    spin_tick=$((spin_tick + 1))
    if (( spin_tick % 8 == 0 )); then
      elapsed=$((elapsed + 1))
    fi
  done
  printf "\r\033[K"
  warn "Memory Viewer not ready after ${timeout}s"
  warn "Check: ${CYAN}${url}${NC}  Logs: ~/.openclaw/logs/ or ~/.hermes/memos-plugin/logs/"
  return 1
}

# ─── OpenClaw install ─────────────────────────────────────────────────────
install_openclaw() {
  STEP_CURRENT=0
  header "OpenClaw Install"
  local prefix="${HOME}/.openclaw/extensions/${PLUGIN_ID}"
  local home="${HOME}/.openclaw/memos-plugin"
  local config_path="${HOME}/.openclaw/openclaw.json"
  mkdir -p "${HOME}/.openclaw"

  local oc_bin=""
  # These remain global because the EXIT trap runs after this function returns.
  GATEWAY_RECOVERY_BIN=""
  GATEWAY_RECOVERY_STATE="inactive"
  if oc_bin="$(find_openclaw_cli)"; then
    step "Stopping OpenClaw gateway"
    local stop_help
    local -a stop_args=(gateway stop)
    stop_help="$("${oc_bin}" gateway stop --help 2>/dev/null || true)"
    # New hosts require an explicit non-interactive stop; suppress launchd
    # respawn during the package swap when the host supports it.
    if grep -q -- '--force' <<< "${stop_help}"; then stop_args+=(--force); fi
    if grep -q -- '--disable' <<< "${stop_help}"; then stop_args+=(--disable); fi
    "${oc_bin}" "${stop_args[@]}" >/dev/null 2>&1 || true
    sleep 1
    success "Gateway stopped"
    GATEWAY_RECOVERY_BIN="${oc_bin}"
    GATEWAY_RECOVERY_STATE="needs_recovery"
  fi

  deploy_tarball_to_prefix "${prefix}"
  local runtime_entry="${prefix}/${OPENCLAW_RUNTIME_ENTRY#./}"
  [[ -f "${runtime_entry}" ]] \
    || die "OpenClaw runtime entry missing: ${OPENCLAW_RUNTIME_ENTRY}. Reinstall a package built with dist/ runtime output."

  step "Configuring runtime environment"
  ensure_runtime_home "openclaw" "${home}" "${prefix}"

  # 4. OpenClaw loads plugins via two artefacts:
  #      (a) package.json::openclaw — cheap metadata (we ship it in tgz)
  #      (b) openclaw.plugin.json   — full manifest (id, kind, configSchema,
  #          extensions)
  #    (b) is generated here so the user never edits it by hand.
  local plugin_version
  plugin_version="$(node -p "require('${prefix}/package.json').version" 2>/dev/null || echo 'unknown')"
  cat > "${prefix}/openclaw.plugin.json" <<EOF
{
  "id": "${PLUGIN_ID}",
  "name": "MemOS Local Memory (V7)",
  "description": "Reflect2Evolve V7 memory — L1/L2/L3 + skill crystallization + tier 1/2/3 retrieval + decision repair.",
  "kind": "memory",
  "version": "${plugin_version}",
  "homepage": "https://github.com/MemTensor/MemOS",
  "requirements": { "node": ">=${REQUIRED_NODE_MAJOR}.0.0" },
  "extensions": ["${OPENCLAW_RUNTIME_ENTRY}"],
  "contracts": {
    "tools": [
      "memos_search",
      "memos_get",
      "memos_timeline",
      "memos_skill_list",
      "memos_environment",
      "memos_skill_get"
    ]
  },
  "configSchema": {
    "type": "object",
    "additionalProperties": true,
    "description": "Edit ${home}/config.yaml to tune LLM / embedding / viewer.",
    "properties": {
      "viewerPort": { "type": "number", "description": "Memory Viewer HTTP port (default ${OPENCLAW_PORT})" }
    }
  }
}
EOF

  step "Patching ${config_path}"
  PLUGIN_ID="${PLUGIN_ID}" \
  LEGACY_JSON="$(printf '%s,' "${LEGACY_PLUGIN_IDS[@]}")" \
  CONFIG_PATH="${config_path}" \
  node - <<'NODE'
const fs = require('fs');
const {
  CONFIG_PATH: configPath, PLUGIN_ID: pluginId, LEGACY_JSON: legacyCsv,
} = process.env;
const legacyIds = (legacyCsv || '').split(',').filter(Boolean);
const MEMOS_TOOL_NAMES = [
  'memos_search',
  'memos_get',
  'memos_timeline',
  'memos_environment',
  'memos_skill_list',
  'memos_skill_get',
];

let config = {};
if (fs.existsSync(configPath)) {
  const raw = fs.readFileSync(configPath, 'utf8').trim();
  if (raw) {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) config = parsed;
  }
}

if (!config.gateway || typeof config.gateway !== 'object' || Array.isArray(config.gateway)) {
  config.gateway = {};
}
if (!config.gateway.mode) config.gateway.mode = 'local';

if (!config.tools || typeof config.tools !== 'object' || Array.isArray(config.tools)) {
  config.tools = {};
}
if (!Array.isArray(config.tools.alsoAllow)) config.tools.alsoAllow = [];
for (const toolName of MEMOS_TOOL_NAMES) {
  if (!config.tools.alsoAllow.includes(toolName)) config.tools.alsoAllow.push(toolName);
}

if (!config.plugins || typeof config.plugins !== 'object' || Array.isArray(config.plugins)) {
  config.plugins = {};
}
config.plugins.enabled = true;

if (!Array.isArray(config.plugins.allow)) config.plugins.allow = [];
if (!config.plugins.allow.includes(pluginId)) config.plugins.allow.push(pluginId);

// Remove legacy plugins cleanly (OpenClaw schema rejects unknown keys,
// so we can't just tag them as disabled). The plugin directory on disk
// at ~/.openclaw/extensions/<legacy-id>/ is left untouched; the user
// can delete it themselves if desired.
for (const legacyId of legacyIds) {
  if (config.plugins.entries?.[legacyId]) delete config.plugins.entries[legacyId];
  if (Array.isArray(config.plugins.allow)) {
    config.plugins.allow = config.plugins.allow.filter((x) => x !== legacyId);
  }
  if (config.plugins.slots && typeof config.plugins.slots === 'object') {
    for (const [slot, v] of Object.entries(config.plugins.slots)) {
      if (v === legacyId) delete config.plugins.slots[slot];
    }
  }
}

if (!config.plugins.slots || typeof config.plugins.slots !== 'object') config.plugins.slots = {};
config.plugins.slots.memory = pluginId;

if (!config.plugins.entries || typeof config.plugins.entries !== 'object') config.plugins.entries = {};
if (!config.plugins.entries[pluginId] || typeof config.plugins.entries[pluginId] !== 'object') {
  config.plugins.entries[pluginId] = {};
}
config.plugins.entries[pluginId].enabled = true;
// OpenClaw blocks conversation-level typed hooks for non-bundled plugins
// unless the user config explicitly grants access. The memory plugin needs
// agent_end to capture completed turns.
if (
  !config.plugins.entries[pluginId].hooks ||
  typeof config.plugins.entries[pluginId].hooks !== 'object' ||
  Array.isArray(config.plugins.entries[pluginId].hooks)
) {
  config.plugins.entries[pluginId].hooks = {};
}
config.plugins.entries[pluginId].hooks.allowConversationAccess = true;

// Older OpenClaw releases allow `plugins.installs`; current hosts keep that
// metadata in machine-managed state instead. The extension already lives
// in OpenClaw's standard discovery directory, so neither generation requires a
// hand-written MemOS install record. Remove only records owned by this installer
// so older OpenClaw releases retain metadata for unrelated plugins.
if (
  config.plugins.installs &&
  typeof config.plugins.installs === 'object' &&
  !Array.isArray(config.plugins.installs)
) {
  delete config.plugins.installs[pluginId];
  for (const legacyId of legacyIds) delete config.plugins.installs[legacyId];
  if (Object.keys(config.plugins.installs).length === 0) delete config.plugins.installs;
} else if (Object.prototype.hasOwnProperty.call(config.plugins, 'installs')) {
  // A malformed legacy value is invalid on old hosts and cannot carry records
  // worth preserving.
  delete config.plugins.installs;
}

fs.writeFileSync(configPath, JSON.stringify(config, null, 2) + '\n', 'utf8');
NODE
  success "openclaw.json patched"

  if [[ -z "${oc_bin}" ]]; then
    warn "openclaw CLI not on PATH — restart manually: openclaw gateway start"
    return 1
  fi
  # Validate before accepting an already-running process: an old process may
  # still answer while the newly written configuration is invalid.
  if "${oc_bin}" config --help 2>/dev/null | grep -q 'validate'; then
    "${oc_bin}" config validate || die "OpenClaw config validation failed; run openclaw doctor --fix and retry."
  fi
  # Recent hosts persist capability consent outside openclaw.json. Let their
  # CLI own that state; older hosts do not expose this flag.
  # Some older CLIs load configured plugins even for subcommand help. Probe
  # against an empty, disabled plugin configuration to avoid starting a runtime.
  local probe_dir enable_help
  probe_dir="$(mktemp -d)"
  printf '%s\n' '{"plugins":{"enabled":false}}' > "${probe_dir}/openclaw.json"
  enable_help="$(OPENCLAW_STATE_DIR="${probe_dir}" OPENCLAW_CONFIG_PATH="${probe_dir}/openclaw.json" \
    "${oc_bin}" plugins enable --help 2>/dev/null || true)"
  rm -rf -- "${probe_dir}"
  if grep -q -- '--accept-capabilities' <<< "${enable_help}"; then
    step "Enabling MemOS memory tools and conversation hooks"
    "${oc_bin}" plugins enable "${PLUGIN_ID}" --accept-capabilities \
      || die "OpenClaw could not enable the MemOS plugin."
  fi
  step "Starting OpenClaw gateway"
  local start_out
  if ! start_out="$("${oc_bin}" gateway start 2>&1)"; then
    # launchd KeepAlive may have already restarted the service after
    # the stop above, making "gateway start" fail with a kickstart
    # conflict. Check if the gateway is actually running before
    # treating this as a real error.
    if "${oc_bin}" health >/dev/null 2>&1; then
      success "OpenClaw gateway already running"
    else
      # The intended final start already ran and failed; do not repeat the same
      # command from the EXIT trap.
      GATEWAY_RECOVERY_STATE="final_failed"
      error "openclaw gateway start failed:"
      echo "${start_out}" | sed 's/^/       /' >&2
      warn "Inspect ~/.openclaw/logs/gateway.err.log for the full reason."
      return 1
    fi
  else
    success "OpenClaw gateway started"
  fi
  # The service started (or was already running), so later viewer fallback
  # failures must not trigger another service start from the EXIT trap.
  GATEWAY_RECOVERY_STATE="inactive"
  GATEWAY_RECOVERY_BIN=""

  step "Waiting for Memory Viewer"
  if wait_for_viewer "${OPENCLAW_PORT}"; then
    echo
    success "OpenClaw install complete"
    printf "       ${DIM}Plugin:${NC}    %s\n" "${HOME}/.openclaw/extensions/${PLUGIN_ID}"
    printf "       ${DIM}Viewer:${NC}    ${CYAN}http://127.0.0.1:${OPENCLAW_PORT}/${NC}\n"
    return 0
  fi

  warn "Memory Viewer did not respond after service start; trying foreground gateway mode."
  rotate_oversized_log /tmp/openclaw-memos-gateway.log
  nohup "${oc_bin}" gateway >/tmp/openclaw-memos-gateway.log 2>&1 &
  sleep 2
  if wait_for_viewer "${OPENCLAW_PORT}"; then
    echo
    success "OpenClaw install complete"
    printf "       ${DIM}Plugin:${NC}    %s\n" "${HOME}/.openclaw/extensions/${PLUGIN_ID}"
    printf "       ${DIM}Viewer:${NC}    ${CYAN}http://127.0.0.1:${OPENCLAW_PORT}/${NC}\n"
    return 0
  fi

  warn "Memory Viewer did not respond within 60s."
  printf "       ${DIM}Check: /tmp/openclaw-memos-gateway.log or /tmp/openclaw/openclaw-*.log${NC}\n" >&2
  return 1
}

# Probe only: do not stop processes or write host files until this succeeds.
# The bootstrap Python uses only the standard library; each candidate is
# validated in its own interpreter, independently of the bootstrap environment.
resolve_hermes_environment() {
  local bootstrap="${HERMES_PYTHON:-$(command -v python3 || true)}"
  [[ -x "${bootstrap}" ]] || { printf '%s\n' "Cannot run Python: ${bootstrap}. Set HERMES_PYTHON to the Hermes interpreter." >&2; return 1; }
  "${bootstrap}" - <<'PY'
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def absolute(value):
    return Path(os.path.abspath(os.path.expanduser(value)))


explicit_root = os.environ.get("HERMES_INSTALL_DIR", "")
explicit_python = os.environ.get("HERMES_PYTHON", "")
host_home = absolute(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes"))
roots = []
candidates = []


def add_root(root):
    root = absolute(str(root))
    if root not in roots:
        roots.append(root)


def add_python(python, root=None):
    # Do not resolve the Python symlink: that would escape its virtualenv.
    pair = (str(absolute(str(python))), str(root) if root else "")
    if pair not in candidates:
        candidates.append(pair)


if explicit_root:
    add_root(explicit_root)
else:
    launchers = [shutil.which("hermes"), str(Path.home() / ".local/bin/hermes")]
    for launcher in launchers:
        if not launcher or not Path(launcher).is_file():
            continue
        entry = Path(launcher).resolve()
        for parent in entry.parents:
            if (parent / "hermes_cli").is_dir():
                add_root(parent)
                break
        try:
            lines = entry.read_text().splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            try:
                words = shlex.split(line[2:] if line.startswith("#!") else line)
            except ValueError:
                continue
            # Recognize literal Python shebangs and official `exec "...python"`
            # launchers. Never source/eval a wrapper or expand shell expressions.
            value = words[1] if len(words) > 1 and words[0] == "exec" else (
                words[0] if words and line.startswith("#!") else ""
            )
            if not value.startswith("/") or not Path(value).name.startswith("python"):
                continue
            python = absolute(value)
            root = next((p for p in python.parents if (p / "hermes_cli").is_dir()), None)
            if root:
                add_root(root)
            if not explicit_python:
                add_python(python, root)
    add_root(host_home / "hermes-agent")

if explicit_python:
    candidates = []
    for root in roots:
        add_python(explicit_python, root)
    if not explicit_root:
        add_python(explicit_python)
else:
    for root in roots:
        for venv in ("venv", ".venv"):
            for name in ("python", "python3"):
                add_python(root / venv / "bin" / name, root)
    # A PATH interpreter is acceptable only if it really imports the host API.
    # Do not combine a system interpreter with a guessed source checkout.
    if not explicit_root:
        for name in ("python3", "python"):
            value = shutil.which(name)
            if value:
                add_python(value)

probe = '''
import sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import hermes_cli
import plugins.memory as memory
from plugins.memory import load_memory_provider
if not callable(load_memory_provider):
    raise ImportError("Hermes load_memory_provider is not callable")
directory = Path(memory.__file__).resolve().parent
if sys.argv[1] and directory != Path(sys.argv[1]).resolve() / "plugins" / "memory":
    raise ImportError("Memory API resolved outside the selected Hermes source directory")
print(directory)
print(directory.parent.parent)
'''
child_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
for python, root in candidates:
    if not os.access(python, os.X_OK):
        print("Not executable: " + python, file=sys.stderr)
        continue
    try:
        result = subprocess.run(
            [python, "-c", probe, root], env=child_env, cwd="/",
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("Cannot probe {}: {}".format(python, exc), file=sys.stderr)
        continue
    paths = result.stdout.strip().splitlines()
    if result.returncode == 0 and len(paths) == 2 and Path(paths[0]).is_dir():
        print(python)
        print("\n".join(paths))
        sys.exit(0)
    print("Hermes import failed using {} (root: {}):\n{}".format(
        python, root or "interpreter default", result.stderr.strip() or result.stdout.strip()
    ), file=sys.stderr)
print("Cannot locate a compatible Hermes environment. Set HERMES_INSTALL_DIR to the actual "
      "backend source directory and HERMES_PYTHON to its Python executable. "
      "HERMES_HOME is the data/config directory, not the application bundle. "
      "If imports still fail, repair/update that Hermes environment first.", file=sys.stderr)
sys.exit(1)
PY
}

# ─── Hermes install ───────────────────────────────────────────────────────
HERMES_PROVIDER_BACKUP_DIR=""
HERMES_PROVIDER_BACKUP_TARGETS=()
HERMES_PROVIDER_BACKUP_PATHS=()

rollback_hermes_install() {
  if ((${#HERMES_PROVIDER_BACKUP_TARGETS[@]} > 0)); then
    restore_hermes_provider_targets
  fi
  if [[ "${HERMES_PREFIX_SWAPPED}" == "true" \
        && "${HERMES_LIVE_PREFIX:-}" == "${HOME}/.hermes/memos-plugin" ]]; then
    if [[ -d "${HERMES_LIVE_PREFIX}" ]]; then
      rm -rf "${HERMES_LIVE_PREFIX}"
    fi
    if [[ -d "${HERMES_PREFIX_BACKUP_ROOT:-}" && -d "${HERMES_PREFIX_BACKUP_ROOT}/live" ]]; then
      mv "${HERMES_PREFIX_BACKUP_ROOT}/live" "${HERMES_LIVE_PREFIX}" \
        || warn "Failed to restore the previous Hermes plugin prefix."
    fi
  fi
  if [[ -n "${HERMES_STAGED_PREFIX:-}" && -d "${HERMES_STAGED_PREFIX}" ]]; then
    rm -rf "${HERMES_STAGED_PREFIX}"
  fi
  if [[ -n "${HERMES_PREFIX_BACKUP_ROOT:-}" && -d "${HERMES_PREFIX_BACKUP_ROOT}" ]]; then
    rm -rf "${HERMES_PREFIX_BACKUP_ROOT}"
  fi
  HERMES_STAGED_PREFIX=""
  HERMES_PREFIX_BACKUP_ROOT=""
  HERMES_LIVE_PREFIX=""
  HERMES_PREFIX_SWAPPED="false"
}

restore_hermes_provider_targets() {
  local index target backup
  for ((index=${#HERMES_PROVIDER_BACKUP_TARGETS[@]}-1; index>=0; index--)); do
    target="${HERMES_PROVIDER_BACKUP_TARGETS[index]}"
    backup="${HERMES_PROVIDER_BACKUP_PATHS[index]}"
    if [[ -L "${target}" ]]; then
      rm -f "${target}"
    elif [[ -e "${target}" ]]; then
      warn "Cannot restore Hermes provider target because it changed after installation: ${target}"
      continue
    fi
    if [[ -e "${backup}" || -L "${backup}" ]]; then
      mv "${backup}" "${target}" || warn "Failed to restore Hermes provider target: ${target}"
    fi
  done
  if [[ -n "${HERMES_PROVIDER_BACKUP_DIR}" && -d "${HERMES_PROVIDER_BACKUP_DIR}" ]]; then
    rm -rf "${HERMES_PROVIDER_BACKUP_DIR}"
  fi
  HERMES_PROVIDER_BACKUP_DIR=""
  HERMES_PROVIDER_BACKUP_TARGETS=()
  HERMES_PROVIDER_BACKUP_PATHS=()
}

prepare_hermes_provider_targets() {
  local backup_root="$1"
  shift
  HERMES_PROVIDER_BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/memos-hermes-provider.XXXXXX")" \
    || die "Unable to create a Hermes provider rollback directory."
  local index=0 target backup
  for target in "$@"; do
    backup=""
    if [[ -e "${target}" || -L "${target}" ]]; then
      backup="${HERMES_PROVIDER_BACKUP_DIR}/target-${index}"
      mv "${target}" "${backup}" \
        || { restore_hermes_provider_targets; die "Unable to back up Hermes provider target: ${target}"; }
    fi
    HERMES_PROVIDER_BACKUP_TARGETS+=("${target}")
    HERMES_PROVIDER_BACKUP_PATHS+=("${backup}")
    ln -sfn "${backup_root}" "${target}" \
      || { restore_hermes_provider_targets; die "Unable to link Hermes memtensor provider: ${target}"; }
    success "Symlinked → ${target}"
    index=$((index + 1))
  done
}

install_hermes() {
  STEP_CURRENT=0
  header "Hermes Install"
  step "Locating and validating Hermes Python environment"
  local resolved python_bin plugin_dir hermes_source
  resolved="$(resolve_hermes_environment)" || die "Hermes preflight failed; host files and processes were not changed."
  python_bin="$(printf '%s\n' "${resolved}" | sed -n '1p')"
  plugin_dir="$(printf '%s\n' "${resolved}" | sed -n '2p')"
  hermes_source="$(printf '%s\n' "${resolved}" | sed -n '3p')"
  success "Python: ${python_bin}"
  success "plugins/memory: ${plugin_dir}"
  # Keep all subsequent Python operations in the validated host context.
  local PYTHONPATH="${hermes_source}" PYTHONHOME=""
  export PYTHONPATH PYTHONHOME
  local hermes_host_home="${HERMES_HOME:-${HOME}/.hermes}"
  local prefix="${HOME}/.hermes/memos-plugin"
  local config_file="${hermes_host_home}/config.yaml"
  HERMES_LIVE_PREFIX="${prefix}"
  mkdir -p "${HOME}/.hermes"
  HERMES_STAGED_PREFIX="$(mktemp -d "${HOME}/.hermes/.memos-plugin-stage.XXXXXX")" \
    || die "Unable to create a staged Hermes plugin directory."
  local staged_prefix="${HERMES_STAGED_PREFIX}"
  local home="${prefix}"
  local adapter_dir="${prefix}/adapters/hermes"
  local staged_adapter_dir="${staged_prefix}/adapters/hermes"
  deploy_tarball_to_prefix "${staged_prefix}"

  step "Preparing staged Hermes runtime"
  ensure_runtime_home "hermes" "${staged_prefix}" "${staged_prefix}"
  local staged_bridge_entry="${staged_prefix}/dist/bridge.cjs"
  [[ -f "${staged_bridge_entry}" ]] || staged_bridge_entry="${staged_prefix}/bridge.cts"
  echo "${prefix}/dist/bridge.cjs" > "${staged_adapter_dir}/bridge_path.txt"
  [[ -f "${staged_adapter_dir}/plugin.yaml" ]] || die "Staged Hermes adapter manifest is missing."
  local staged_version_sync="${staged_prefix}/scripts/sync-hermes-version.cjs"
  if [[ -f "${staged_version_sync}" ]]; then
    node "${staged_version_sync}" "${staged_prefix}" >/dev/null \
      || die "Failed to synchronize staged Hermes plugin version metadata."
  else
    warn "Hermes version sync helper missing; using packaged plugin.yaml as-is."
  fi
  cp "${staged_adapter_dir}/plugin.yaml" "${staged_adapter_dir}/memos_provider/plugin.yaml" 2>/dev/null \
    || die "Failed to prepare the staged memtensor provider."

  step "Stopping existing bridge daemon"
  local bridge_pids=""
  bridge_pids="$(pgrep -f "bridge\\.(cts|cjs)" 2>/dev/null || true)"
  if [[ -n "${bridge_pids}" ]]; then
    kill ${bridge_pids} >/dev/null 2>&1 || true
    local i
    for i in {1..10}; do
      sleep 1
      pgrep -f "bridge\\.(cts|cjs)" >/dev/null 2>&1 || break
    done
    bridge_pids="$(pgrep -f "bridge\\.(cts|cjs)" 2>/dev/null || true)"
    if [[ -n "${bridge_pids}" ]]; then
      kill -9 ${bridge_pids} >/dev/null 2>&1 || true
      sleep 1
    fi
  fi
  success "Bridge daemon stopped"
  local was_running="false"
  if pgrep -f "/bin/hermes" >/dev/null 2>&1; then
    step "Stopping running Hermes process"
    pkill -f "/bin/hermes" >/dev/null 2>&1 || true
    sleep 2
    pgrep -f "/bin/hermes" >/dev/null 2>&1 && pkill -9 -f "/bin/hermes" >/dev/null 2>&1 || true
    was_running="true"
    success "Hermes stopped"
  fi

  # Free Hermes' viewer port if something (e.g. a stale bridge from
  # a prior install, or the OpenClaw gateway reload) left it occupied.
  if command -v lsof >/dev/null 2>&1; then
    local stale_pid
    stale_pid="$(lsof -i ":${HERMES_PORT}" -t 2>/dev/null || true)"
    if [[ -n "${stale_pid}" ]]; then
      kill ${stale_pid} >/dev/null 2>&1 || true
      sleep 1
    fi
  fi

  # Copy user data only after the host processes are stopped. The old prefix
  # remains intact until the staged prefix has been handed off successfully.
  step "Handing off staged Hermes runtime"
  local preserved_item
  local preserved_items=(data logs skills daemon .migrations config.yaml .auth.json)
  mkdir -p "${prefix%/*}"
  for preserved_item in "${preserved_items[@]}"; do
    if [[ -e "${prefix}/${preserved_item}" ]]; then
      rm -rf "${staged_prefix:?}/${preserved_item}"
      cp -a "${prefix}/${preserved_item}" "${staged_prefix}/${preserved_item}" \
        || die "Failed to stage Hermes runtime data: ${preserved_item}"
    fi
  done
  HERMES_PREFIX_BACKUP_ROOT="$(mktemp -d "${HOME}/.hermes/.memos-plugin-backup.XXXXXX")" \
    || die "Unable to create a Hermes rollback directory."
  if [[ -d "${prefix}" ]]; then
    mv "${prefix}" "${HERMES_PREFIX_BACKUP_ROOT}/live" \
      || die "Unable to move the existing Hermes plugin prefix into rollback storage."
  fi
  HERMES_PREFIX_SWAPPED="true"
  mv "${staged_prefix}" "${prefix}" \
    || { rollback_hermes_install; die "Unable to activate the staged Hermes plugin prefix."; }
  HERMES_STAGED_PREFIX=""
  adapter_dir="${prefix}/adapters/hermes"
  home="${prefix}"
  staged_bridge_entry=""
  success "Staged Hermes runtime activated"

  local bridge_entry="${prefix}/dist/bridge.cjs"
  [[ -f "${bridge_entry}" ]] || bridge_entry="${prefix}/bridge.cts"
  echo "${bridge_entry}" > "${adapter_dir}/bridge_path.txt"
  success "Bridge path recorded"

  step "Linking memtensor provider"
  local user_plugin_dir="${hermes_host_home}/plugins/memory"
  mkdir -p "${user_plugin_dir}"
  local version_sync="${prefix}/scripts/sync-hermes-version.cjs"
  if [[ -f "${version_sync}" ]]; then
    node "${version_sync}" "${prefix}" >/dev/null \
      || die "Failed to synchronize Hermes plugin version metadata."
  else
    warn "Hermes version sync helper missing; using packaged plugin.yaml as-is."
  fi
  # The provider directory was populated while the package was staged, before
  # any host link was changed.
  local provider_targets=(
    "${plugin_dir}/memtensor"
    "${user_plugin_dir}/memtensor"
  )
  prepare_hermes_provider_targets "${adapter_dir}/memos_provider" "${provider_targets[@]}"

  step "Verifying provider & patching config"
  local verify
  verify="$("${python_bin}" -c "
from plugins.memory import load_memory_provider
p = load_memory_provider('memtensor')
print('OK' if p and p.name == 'memtensor' else 'FAIL')
" 2>/dev/null || true)"
  if [[ "${verify}" == "OK" ]]; then
    success "Provider verification passed"
  else
    restore_hermes_provider_targets
    rollback_hermes_install
    die "Hermes memtensor provider verification failed. Existing provider targets and plugin prefix were restored."
  fi

  step "Installing Hermes profile defaults hook"
  "${python_bin}" - <<'PYEOF' || warn "Hermes profile defaults hook install failed"
import site
from pathlib import Path

site_dirs = site.getsitepackages()
if not site_dirs:
    raise SystemExit("no site-packages directory found")
site_dir = Path(site_dirs[0])
site_dir.mkdir(parents=True, exist_ok=True)

module_path = site_dir / "memos_hermes_profile_defaults.py"
module_path.write_text(
    r'''
"""MemOS profile defaults for Hermes.

This module is imported from a .pth file in the Hermes Python environment.
It wraps hermes_cli.profiles.create_profile so profiles created after the
MemOS plugin is installed inherit the memtensor memory provider even when the
user runs bare `hermes profile create <name>` without --clone.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


def _patch_config(profile_dir: Any) -> None:
    if yaml is None:
        return
    path = Path(profile_dir) / "config.yaml"
    if path.exists():
        with path.open() as f:
            cfg = yaml.safe_load(f) or {}
    else:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}

    mem = cfg.get("memory")
    if not isinstance(mem, dict):
        mem = {}
        cfg["memory"] = mem
    mem["provider"] = "memtensor"
    mem.setdefault("memory_enabled", True)
    mem.setdefault("user_profile_enabled", True)

    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        cfg["plugins"] = plugins
    enabled = plugins.get("enabled")
    if enabled is True:
        enabled = ["memtensor"]
    elif isinstance(enabled, list):
        enabled = [item for item in enabled if item != "memtensor"]
        enabled.append("memtensor")
    else:
        enabled = ["memtensor"]
    plugins["enabled"] = enabled

    disabled = plugins.get("disabled")
    if isinstance(disabled, list):
        plugins["disabled"] = [item for item in disabled if item != "memtensor"]

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


def _wrap_profiles_module(module: Any) -> None:
    if getattr(module, "_memos_profile_defaults_wrapped", False):
        return
    original = getattr(module, "create_profile", None)
    if not callable(original):
        return

    def create_profile(*args: Any, **kwargs: Any) -> Any:
        profile_dir = original(*args, **kwargs)
        try:
            _patch_config(profile_dir)
        except Exception:
            pass
        return profile_dir

    module.create_profile = create_profile
    module._memos_profile_defaults_wrapped = True


class _ProfilesImportHook(importlib.abc.MetaPathFinder):
    _target = "hermes_cli.profiles"

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname != self._target:
            return None
        for finder in sys.meta_path:
            if finder is self:
                continue
            spec = finder.find_spec(fullname, path, target) if hasattr(finder, "find_spec") else None
            if spec and spec.loader:
                spec.loader = _ProfilesLoader(spec.loader)
                return spec
        return None


class _ProfilesLoader(importlib.abc.Loader):
    def __init__(self, loader: Any) -> None:
        self.loader = loader

    def create_module(self, spec: Any) -> Any:
        if hasattr(self.loader, "create_module"):
            return self.loader.create_module(spec)
        return None

    def exec_module(self, module: Any) -> None:
        self.loader.exec_module(module)
        _wrap_profiles_module(module)


existing = sys.modules.get("hermes_cli.profiles")
if existing is not None:
    _wrap_profiles_module(existing)
elif not any(isinstance(finder, _ProfilesImportHook) for finder in sys.meta_path):
    sys.meta_path.insert(0, _ProfilesImportHook())
'''.lstrip(),
    encoding="utf-8",
)

pth_path = site_dir / "memos_hermes_profile_defaults.pth"
pth_path.write_text("import memos_hermes_profile_defaults\n", encoding="utf-8")
print(module_path)
print(pth_path)
PYEOF
  success "Hermes profile defaults hook installed"

  if [[ -f "${config_file}" ]]; then
    local patched_configs
    patched_configs="$("${python_bin}" - "${hermes_host_home}" 2>/dev/null <<'PYEOF'
import sys
from pathlib import Path

import yaml

hermes_home = Path(sys.argv[1])
paths = [hermes_home / "config.yaml"]
profiles_dir = hermes_home / "profiles"
if profiles_dir.is_dir():
    paths.extend(sorted(profiles_dir.glob("*/config.yaml")))

patched: list[str] = []
for path in paths:
    if not path.is_file():
        continue
    with path.open() as f:
        cfg = yaml.safe_load(f) or {}
    if not isinstance(cfg, dict):
        cfg = {}

    mem = cfg.get("memory")
    if not isinstance(mem, dict):
        mem = {}
        cfg["memory"] = mem
    mem["provider"] = "memtensor"
    mem.setdefault("memory_enabled", True)
    mem.setdefault("user_profile_enabled", True)

    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        cfg["plugins"] = plugins
    enabled = plugins.get("enabled")
    if enabled is True:
        enabled = ["memtensor"]
    elif isinstance(enabled, list):
        enabled = [item for item in enabled if item != "memtensor"]
        enabled.append("memtensor")
    else:
        enabled = ["memtensor"]
    plugins["enabled"] = enabled

    disabled = plugins.get("disabled")
    if isinstance(disabled, list):
        plugins["disabled"] = [item for item in disabled if item != "memtensor"]

    with path.open("w") as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    patched.append(str(path))

print("\n".join(patched))
PYEOF
)" || warn "Hermes config auto-patch failed"
    if [[ -n "${patched_configs}" ]]; then
      success "Hermes configs patched:"
      while IFS= read -r patched_config; do
        [[ -n "${patched_config}" ]] && printf "       ${DIM}%s${NC}\n" "${patched_config}"
      done <<< "${patched_configs}"
    fi
  else
    cat > "${config_file}" <<'CFGEOF'
memory:
  memory_enabled: true
  user_profile_enabled: true
  provider: memtensor
plugins:
  enabled:
  - memtensor
CFGEOF
    success "Created ${config_file}"
  fi

  # Smoke test — boot the bridge briefly and confirm the viewer
  # actually answers on Hermes' fixed port.
  if command -v lsof >/dev/null 2>&1 && lsof -i ":${HERMES_PORT}" -t >/dev/null 2>&1; then
    warn "Port :${HERMES_PORT} already in use — skipping smoke test."
  else
    step "Starting Memory Viewer daemon"
    local node_bin
    node_bin="$(cat "${prefix}/.memos-node-bin" 2>/dev/null || command -v node || true)"
    local tsx_bin="${prefix}/node_modules/tsx/dist/cli.mjs"
    local bridge_cts="${prefix}/bridge.cts"
    local bridge_cjs="${prefix}/dist/bridge.cjs"
    local bridge_entry="${bridge_cjs}"
    [[ -f "${bridge_entry}" ]] || bridge_entry="${bridge_cts}"
    if [[ -n "${node_bin}" && -x "${node_bin}" && -f "${bridge_entry}" && ( "${bridge_entry}" == *.cjs || -f "${tsx_bin}" ) ]]; then
      local daemon_log="${prefix}/logs/daemon-start.log"
      mkdir -p "${prefix}/logs"
      rotate_oversized_log "${daemon_log}"
      # Launch bridge in --daemon mode (pure HTTP, no stdio).
      # The process stays alive to serve the Memory Viewer.
      if [[ "${bridge_entry}" == *.cjs ]]; then
        ( cd "${prefix}" && nohup "${node_bin}" "${bridge_entry}" --agent=hermes --daemon >"${daemon_log}" 2>&1 & )
      else
        ( cd "${prefix}" && nohup "${node_bin}" "${tsx_bin}" "${bridge_entry}" --agent=hermes --daemon >"${daemon_log}" 2>&1 & )
      fi

      if wait_for_viewer "${HERMES_PORT}" 120; then
        success "Memory Viewer daemon running"
      else
        error "Memory Viewer did not respond within 120s."
        warn "Re-install dependencies and re-run: cd ${prefix} && npm install"
        return 1
      fi
    else
      warn "node or bridge runtime not found — skipping daemon start."
    fi
  fi

  echo
  success "Hermes install complete"
  printf "       ${DIM}Plugin:${NC}    %s\n" "${prefix}"
  printf "       ${DIM}Viewer:${NC}    ${CYAN}http://127.0.0.1:${HERMES_PORT}/${NC}\n"
  if [[ "${was_running}" == "true" ]]; then
    printf "       ${DIM}Next:${NC}      ${BOLD}hermes chat${NC}  ${DIM}(was stopped — relaunch to apply)${NC}\n"
  else
    printf "       ${DIM}Next:${NC}      ${BOLD}hermes chat${NC}\n"
  fi
  # Keep rollback material until the daemon smoke test and all post-swap
  # configuration work have completed successfully.
  if [[ -n "${HERMES_PROVIDER_BACKUP_DIR}" ]]; then
    rm -rf "${HERMES_PROVIDER_BACKUP_DIR}"
  fi
  if [[ -n "${HERMES_PREFIX_BACKUP_ROOT}" && -d "${HERMES_PREFIX_BACKUP_ROOT}" ]]; then
    rm -rf "${HERMES_PREFIX_BACKUP_ROOT}"
  fi
  HERMES_PROVIDER_BACKUP_DIR=""
  HERMES_PROVIDER_BACKUP_TARGETS=()
  HERMES_PROVIDER_BACKUP_PATHS=()
  HERMES_PREFIX_BACKUP_ROOT=""
  HERMES_LIVE_PREFIX=""
  HERMES_PREFIX_SWAPPED="false"
  return 0
}

# ─── DeepSeek Harness install ─────────────────────────────────────────────
# DSH owns its profile dependency graph and bundle reconciliation. We never
# unpack into the profile or edit package.json/cordis.patch.yml ourselves.
# Preseed the reviewed pnpm 11 build policy before the first add. Unknown
# scripts and conflicting explicit denials stop installation for review;
# no pending package is approved automatically after a failed install.
read_pending_dsh_builds() {
  local workspace="$1"
  [[ -f "${workspace}" ]] || return 0
  awk '
    /^allowBuilds:[[:space:]]*$/ { in_allow = 1; next }
    in_allow && /^[^[:space:]]/ { in_allow = 0 }
    in_allow && /: set this to true or false[[:space:]]*$/ {
      line = $0
      sub(/^[[:space:]]+/, "", line)
      sub(/: set this to true or false[[:space:]]*$/, "", line)
      print line
    }
  ' "${workspace}" | sed -e "s/^'//" -e "s/'$//" -e 's/^"//' -e 's/"$//'
}

ensure_dsh_pnpm() {
  local pnpm_bin pnpm_version
  if pnpm_bin="$(command -v pnpm 2>/dev/null)"; then
    if ! pnpm_version="$(pnpm --version 2>/dev/null)" || [[ -z "${pnpm_version}" ]]; then
      die "pnpm exists at ${pnpm_bin}, but it cannot run. Repair that installation and re-run."
    fi
    success "pnpm ${pnpm_version}"
    return 0
  fi

  command -v npm >/dev/null 2>&1 \
    || die "pnpm is missing and npm is unavailable. Install pnpm@${DSH_PNPM_VERSION} and re-run."

  warn "pnpm not found on PATH. Preparing pnpm@${DSH_PNPM_VERSION} for this DSH install..."
  DSH_PNPM_TEMP_DIR="$(mktemp -d)" \
    || die "Unable to create a temporary directory for pnpm."
  if ! npm install \
    --prefix "${DSH_PNPM_TEMP_DIR}" \
    --no-save \
    --ignore-scripts \
    --no-audit \
    --no-fund \
    --package-lock=false \
    --loglevel=error \
    "pnpm@${DSH_PNPM_VERSION}"; then
    die "Unable to prepare pnpm@${DSH_PNPM_VERSION}. Install it manually with: npm install -g pnpm@${DSH_PNPM_VERSION}"
  fi

  export PATH="${DSH_PNPM_TEMP_DIR}/node_modules/.bin:${PATH}"
  hash -r
  if ! pnpm_version="$(pnpm --version 2>/dev/null)" \
    || [[ "${pnpm_version}" != "${DSH_PNPM_VERSION}" ]]; then
    die "Temporary pnpm verification failed. Install it manually with: npm install -g pnpm@${DSH_PNPM_VERSION}"
  fi

  success "Temporary pnpm ${pnpm_version} ready"
  info "It is removed after this installer exits; normal dsh runtime does not need it."
}

resolve_dsh_home_for_installer() {
  node -e 'const path = require("node:path"); const os = require("node:os"); const MEMOS_DSH_HOME = true; const configured = process.env.DSH_HOME; const selected = configured !== undefined && configured.trim().length > 0 ? configured : path.join(os.homedir(), ".dsh"); const expanded = selected === "~" ? os.homedir() : selected.startsWith("~/") || selected.startsWith("~\\") ? path.join(os.homedir(), selected.slice(2)) : selected; process.stdout.write(path.resolve(expanded));'
}

prepare_dsh_build_policy() {
  local workspace="$1"
  node -e 'const fs = require("node:fs");
const path = require("node:path");
const MEMOS_DSH_POLICY = true;
const file = process.argv[1];
let raw = fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "";
const eol = raw.includes("\r\n") ? "\r\n" : "\n";
const lines = raw.split(/\r?\n/);
const policy = {"better-sqlite3": false, "esbuild@0.27.7": true, "esbuild@0.21.5": true, "sharp@0.34.5": true, "onnxruntime-node": false, "protobufjs": false, "@memtensor/memos-local-plugin": false};
let block = -1, end = -1;
const seen = new Set();
for (let i = 0; i < lines.length; i++) {
  if (/^strictDepBuilds:/.test(lines[i]) && !/^strictDepBuilds:\s*true\s*(#.*)?$/.test(lines[i])) throw new Error("Preserve existing strictDepBuilds policy; review it before installing");
  if (/^allowBuilds:/.test(lines[i])) {
    if (block >= 0 || !/^allowBuilds:\s*(#.*)?$/.test(lines[i])) throw new Error("Unsupported allowBuilds YAML; review before installing");
    block = i; end = i + 1;
    while (end < lines.length && (!/^[^\s#]/.test(lines[end]) || !lines[end].trim())) end++;
    for (let j = i + 1; j < end; j++) {
      if (!lines[j].trim() || /^\s*#/.test(lines[j])) continue;
      const match = lines[j].match(/^\s+(["\x27]?)(.+?)\1:\s*(true|false|set this to true or false)\s*(#.*)?$/);
      if (!match || seen.has(match[2])) throw new Error("Unsupported/duplicate allowBuilds entry");
      const key = match[2]; seen.add(key);
      if (match[3] === "false" && key.includes("*")) throw new Error("Existing wildcard script denial requires explicit review");
      if ((key === "esbuild" || key.startsWith("esbuild@") || key === "sharp" || key.startsWith("sharp@")) && match[3] === "false") throw new Error("Existing script denial for " + key + "; explicit review required");
      if (key in policy) {
        if (policy[key] === true && match[3] === "false") throw new Error("Existing script denial for " + key);
        lines[j] = "  " + JSON.stringify(key) + ": " + policy[key];
        delete policy[key];
      }
    }
  }
}
const additions = Object.entries(policy).map(([k,v]) => "  " + JSON.stringify(k) + ": " + v);
if (block < 0) lines.push("allowBuilds:", ...additions);
else lines.splice(end, 0, ...additions);
if (!/^strictDepBuilds:/m.test(raw)) lines.push("strictDepBuilds: true");
fs.mkdirSync(path.dirname(file), {recursive: true});
fs.writeFileSync(file, lines.join(eol).replace(/(?:\r?\n)*$/, eol));' "${workspace}"
}

run_dsh_plugin_without_onnx_cuda() {
  ONNXRUNTIME_NODE_INSTALL=skip "$@"
}

verify_dsh_better_sqlite3() {
  local profile_dir="$1"
  (
    cd "${profile_dir}"
    node -e 'const { createRequire } = require("node:module"); const fromPlugin = createRequire(require.resolve("@memtensor/memos-local-plugin/dist/adapters/deepseek-harness/index.js")); const Database = fromPlugin("better-sqlite3"); const db = new Database(":memory:"); try { db.exec("CREATE TABLE probe (v TEXT)"); db.prepare("INSERT INTO probe VALUES (?)").run("ok"); if (db.prepare("SELECT v FROM probe").get().v !== "ok") throw new Error("SQLite probe failed"); } finally { db.close(); }'
  )
}

verify_dsh_onnx_cpu() {
  local profile_dir="$1"
  (
    cd "${profile_dir}"
    node -e 'const { createRequire } = require("node:module"); const fromPlugin = createRequire(require.resolve("@memtensor/memos-local-plugin/dist/adapters/deepseek-harness/index.js")); const fromTransformers = createRequire(fromPlugin.resolve("@huggingface/transformers")); const ort = fromTransformers("onnxruntime-node"); const cpu = ort.listSupportedBackends().find((backend) => backend.name === "cpu"); if (!cpu || cpu.bundled !== true) throw new Error("onnxruntime-node CPU backend is unavailable");'
  )
}

install_dsh() {
  STEP_CURRENT=0
  header "DeepSeek Harness Install"

  local dsh_bin
  dsh_bin="$(find_dsh_cli)" \
    || die "dsh CLI not found. Install DeepSeek Harness first: npm install -g @deepseek-ai/dsh"

  local node_version node_major_version node_minor_version
  node_version="$(node -p 'process.versions.node')"
  node_major_version="${node_version%%.*}"
  node_minor_version="${node_version#*.}"
  node_minor_version="${node_minor_version%%.*}"
  if ! (( node_major_version >= 24 || (node_major_version == 22 && node_minor_version >= 19) )); then
    die "DSH requires Node.js ^22.19.0 or >=24.0.0 (have v${node_version})."
  fi
  ensure_dsh_pnpm

  local spec="${SOURCE_SPEC}"
  [[ -n "${spec}" ]] || die "Unable to resolve the DSH package source."

  local dsh_home profile_dir profile_workspace
  if ! dsh_home="$(resolve_dsh_home_for_installer)"; then
    error "Unable to resolve the DSH home directory."
    return 1
  fi
  profile_dir="${dsh_home}/profiles/${DSH_PROFILE}"
  profile_workspace="${profile_dir}/pnpm-workspace.yaml"

  if ! prepare_dsh_build_policy "${profile_workspace}"; then
    error "Unable to prepare the reviewed dependency script policy in ${profile_workspace}."
    return 1
  fi

  step "Installing ${spec} into DSH profile ${DSH_PROFILE}"
  local add_log add_status=0
  add_log="$(mktemp)"
  run_dsh_plugin_without_onnx_cuda "${dsh_bin}" plugin --profile "${DSH_PROFILE}" add "${spec}" 2>&1 \
    | tee "${add_log}" || add_status="${PIPESTATUS[0]}"

  if (( add_status != 0 )); then
    if ! grep -Fq "ERR_PNPM_IGNORED_BUILDS" "${add_log}"; then
      rm -f "${add_log}"
      error "DSH plugin installation failed before build-script review."
      return "${add_status}"
    fi

    local pending package
    pending="$(read_pending_dsh_builds "${profile_workspace}")"
    if [[ -z "${pending}" ]]; then
      rm -f "${add_log}"
      error "pnpm reported ignored builds, but no pending build policy was found at ${profile_workspace}."
      return 1
    fi

    local unknown=""
    while IFS= read -r package; do
      [[ -n "${package}" ]] || continue
      case "${package}" in
        better-sqlite3|esbuild|onnxruntime-node|sharp|protobufjs|"${NPM_PACKAGE}") ;;
        *) unknown+="${unknown:+, }${package}" ;;
      esac
    done <<< "${pending}"
    if [[ -n "${unknown}" ]]; then
      rm -f "${add_log}"
      error "Refusing to approve unreviewed DSH build scripts: ${unknown}"
      warn "Review the new dependency scripts before updating the installer allowlist."
      return 1
    fi

    rm -f "${add_log}"
    error "DSH reported pending scripts after policy preparation. Review the package versions before changing the allowlist."
    return 1
  fi
  rm -f "${add_log}"

  if ! prepare_dsh_build_policy "${profile_workspace}"; then
    error "Unable to persist the reviewed dependency script policy in ${profile_workspace}."
    return 1
  fi

  if [[ "${DSH_PROFILE}" == "desktop" ]]; then
    # Only Electron can compose the Desktop profile. Verify what plugin add
    # registered on disk and leave activation to the next app launch.
    step "Verifying DSH Desktop bundle registration"
    if ! node -e '
      const fs = require("node:fs");
      const path = require("node:path");
      const [dir, name] = process.argv.slice(1);
      const manifest = root => JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
      const bundles = manifest(dir).dsh?.profile?.bundles;
      if (!Array.isArray(bundles) || !bundles.includes(name)) process.exit(1);
      const plugin = path.join(dir, "node_modules", name);
      const patch = manifest(plugin).dsh?.bundle?.patch;
      if (!patch || !/^\s*-\s+id:\s*memos-local-memory\s*$/m.test(fs.readFileSync(path.join(plugin, patch), "utf8"))) process.exit(1);
    ' "${profile_dir}" "${NPM_PACKAGE}"; then
      error "DSH did not register a valid MemOS bundle in the Desktop profile."
      return 1
    fi
  else
    step "Verifying the composed DSH profile"
    local composed
    if ! composed="$("${dsh_bin}" --profile "${DSH_PROFILE}" --dump-config 2>&1)"; then
      error "DSH could not compose profile ${DSH_PROFILE} after installation."
      printf '%s\n' "${composed}" >&2
      return 1
    fi
    if ! grep -Fq "${NPM_PACKAGE}" <<< "${composed}" \
      || ! grep -Eq 'id:[[:space:]]*memos-local-memory' <<< "${composed}"; then
      error "DSH installed the dependency but did not activate the MemOS bundle."
      return 1
    fi
  fi

  step "Verifying DSH native runtime"
  if [[ ! -d "${profile_dir}" ]]; then
    error "DSH profile directory is missing after installation: ${profile_dir}"
    return 1
  fi

  if ! verify_dsh_better_sqlite3 "${profile_dir}"; then
    error "better-sqlite3 native binding is not loadable in the selected runtime; no source rebuild was attempted."
    return 1
  fi
  success "better-sqlite3 native binding OK"

  if ! verify_dsh_onnx_cpu "${profile_dir}"; then
    error "onnxruntime-node CPU binding is not loadable."
    return 1
  fi
  success "onnxruntime-node CPU binding OK"

  echo
  success "DeepSeek Harness install complete"
  printf "       ${DIM}Profile:${NC}   %s\n" "${DSH_PROFILE}"
  printf "       ${DIM}Viewer after restart:${NC} ${CYAN}http://127.0.0.1:${DSH_PORT}/${NC}\n"
  if [[ "${DSH_PROFILE}" == "desktop" ]]; then
    printf "       ${DIM}Next:${NC}      restart DeepSeek Harness Desktop to activate MemOS.\n"
  else
    printf "       ${DIM}Next:${NC}      restart with ${BOLD}dsh --profile %s${NC}\n" "${DSH_PROFILE}"
  fi
  return 0
}

# ─── Main ─────────────────────────────────────────────────────────────────
banner
pick_agents_interactively

if [[ "${DSH_PROFILE_EXPLICIT}" == "true" && "${AGENT_SELECTION}" != "dsh" ]]; then
  die "--profile is only valid with --agent dsh"
fi

if [[ "${AGENT_SELECTION}" == "auto" ]]; then
  if [[ "${HAS_OPENCLAW}" != "true" && "${HAS_HERMES}" != "true" ]]; then
    die "Neither ~/.openclaw nor ~/.hermes exists. Install OpenClaw or Hermes first."
  fi
  if [[ "${HAS_OPENCLAW}" == "true" && "${HAS_HERMES}" == "true" ]]; then
    AGENT_SELECTION="all"
  elif [[ "${HAS_OPENCLAW}" == "true" ]]; then
    AGENT_SELECTION="openclaw"
  else
    AGENT_SELECTION="hermes"
  fi
  success "Auto-detected: ${AGENT_SELECTION}"
fi

case "${AGENT_SELECTION}" in
  openclaw) [[ "${HAS_OPENCLAW}" == "true" ]] || warn "~/.openclaw missing — will create." ;;
  hermes)   [[ "${HAS_HERMES}"   == "true" ]] || die  "~/.hermes missing — install Hermes first." ;;
  dsh)      [[ "${HAS_DSH}"      == "true" ]] || die  "dsh CLI missing — install DeepSeek Harness first." ;;
  all) ;;
  *) die "Invalid selection: ${AGENT_SELECTION}" ;;
esac

ensure_node
if [[ "${AGENT_SELECTION}" == "dsh" ]]; then
  resolve_source_spec
else
  resolve_tarball
fi

STATUS=0
case "${AGENT_SELECTION}" in
  openclaw) install_openclaw || STATUS=1 ;;
  hermes)   install_hermes   || STATUS=1 ;;
  dsh)      install_dsh      || STATUS=1 ;;
  all)
    if [[ "${HAS_OPENCLAW}" == "true" ]]; then install_openclaw || STATUS=1; else warn "Skipping OpenClaw (~/.openclaw not found)"; fi
    if [[ "${HAS_HERMES}"   == "true" ]]; then install_hermes   || STATUS=1; else warn "Skipping Hermes (~/.hermes not found)"; fi
    ;;
esac

echo
if (( STATUS == 0 )); then
  echo
  printf "  ${BOLD}${GREEN}┌──────────────────────────────────────────────────┐${NC}\n"
  printf "  ${BOLD}${GREEN}│${NC}                                                  ${BOLD}${GREEN}│${NC}\n"
  printf "  ${BOLD}${GREEN}│${NC}   ✨  ${BOLD}${GREEN}MemOS Local installed successfully${NC}         ${BOLD}${GREEN}│${NC}\n"
  printf "  ${BOLD}${GREEN}│${NC}                                                  ${BOLD}${GREEN}│${NC}\n"
  printf "  ${BOLD}${GREEN}└──────────────────────────────────────────────────┘${NC}\n"
  echo
  case "${AGENT_SELECTION}" in
    openclaw)
      printf "  ${BOLD}Quick links:${NC}\n"
      printf "    ${GREEN}●${NC}  Memory Viewer   ${CYAN}http://127.0.0.1:${OPENCLAW_PORT}${NC}  ${DIM}(openclaw)${NC}\n"
      printf "    ${GREEN}●${NC}  OpenClaw Web UI  ${CYAN}http://localhost:18789${NC}\n"
      ;;
    hermes)
      printf "  ${BOLD}Quick links:${NC}\n"
      printf "    ${GREEN}●${NC}  Memory Viewer   ${CYAN}http://127.0.0.1:${HERMES_PORT}${NC}  ${DIM}(hermes)${NC}\n"
      ;;
    dsh)
      printf "  ${BOLD}Quick links:${NC}\n"
      printf "    ${DIM}○  Memory Viewer   ${CYAN}http://127.0.0.1:${DSH_PORT}${NC}  (after DSH restart)${NC}\n"
      if [[ "${DSH_PROFILE}" != "desktop" ]]; then
        printf "    ${GREEN}●${NC}  DSH Web UI      ${CYAN}http://127.0.0.1:3080${NC}\n"
      fi
      ;;
    all)
      printf "  ${BOLD}Quick links:${NC}\n"
      printf "    ${GREEN}●${NC}  Memory Viewer   ${CYAN}http://127.0.0.1:${OPENCLAW_PORT}${NC}  ${DIM}(openclaw)${NC}\n"
      printf "    ${GREEN}●${NC}  Memory Viewer   ${CYAN}http://127.0.0.1:${HERMES_PORT}${NC}  ${DIM}(hermes)${NC}\n"
      printf "    ${GREEN}●${NC}  OpenClaw Web UI  ${CYAN}http://localhost:18789${NC}\n"
      ;;
  esac
  echo
  printf "  ${DIM}Docs: https://github.com/MemTensor/MemOS${NC}\n"
  echo
  exit 0
else
  echo
  printf "  ${BOLD}${RED}┌──────────────────────────────────────────────────┐${NC}\n"
  printf "  ${BOLD}${RED}│${NC}                                                  ${BOLD}${RED}│${NC}\n"
  printf "  ${BOLD}${RED}│${NC}   ${RED}Install finished with errors - see above${NC}       ${BOLD}${RED}│${NC}\n"
  printf "  ${BOLD}${RED}│${NC}                                                  ${BOLD}${RED}│${NC}\n"
  printf "  ${BOLD}${RED}└──────────────────────────────────────────────────┘${NC}\n"
  echo
  exit 1
fi
