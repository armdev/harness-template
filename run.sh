#!/usr/bin/env bash
# air-harness — one command to run the whole product and see where everything is.
#
#   ./run.sh               build + start the stack (+ Prometheus), smoke-test it, print URLs and next steps
#   ./run.sh --check       ... then run the harness: selftest, fast loop, integration (unit + contract)
#   ./run.sh --full        ... --check plus the pipeline stage (eval, alert rules)
#   ./run.sh --llm         also start the local LLM (Ollama) and pull LLM_MODEL: review agent and rag-web Chat
#   ./run.sh --console     ... and start the web console (API playground, harness runs, agent tasks)
#   ./run.sh --urls        print URLs, sign-in, database passwords and settings of a running stack, start nothing
#   ./run.sh --down        stop the stack (data in DATA_DIR is kept)
#   ./run.sh --help        this text; ./help.sh for the full guide
#
# Each of these is also a make target (make help): up (= --llm --console), check, full, up-llm, up-console, urls, down.
#
# Options combine: ./run.sh --llm --full. Add --no-observability to skip Prometheus.
set -uo pipefail
cd "$(dirname "$0")"

# ------------------------------------------------------------------ output
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  B=$'\033[1m'; DIM=$'\033[2m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; C=$'\033[36m'; N=$'\033[0m'
else B=; DIM=; G=; Y=; R=; C=; N=; fi
step=0
title() { step=$((step + 1)); printf '\n%s[%d] %s%s\n' "$B" "$step" "$1" "$N"; }
ok()    { printf '  %s✔%s %s\n' "$G" "$N" "$1"; }
warn()  { printf '  %s!%s %s\n' "$Y" "$N" "$1"; }
fail()  { printf '  %s✘%s %s\n' "$R" "$N" "$1"; }
die()   { fail "$1"; [ -n "${2:-}" ] && printf '    %s\n' "$2"; exit 1; }
run()   { printf '  %s$ %s%s\n' "$DIM" "$*" "$N"; "$@"; }

# ------------------------------------------------------------------ options
CHECK=0 FULL=0 LLM=0 OBS=1 CONSOLE=0 MODE=up HOST_OLLAMA=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    --full) CHECK=1; FULL=1 ;;
    --llm) LLM=1 ;;
    --console) CONSOLE=1 ;;
    --no-observability) OBS=0 ;;
    --urls|--status) MODE=urls ;;
    --down|--stop) MODE=down ;;
    --console-stop) MODE=console-stop ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $arg" "see ./run.sh --help" ;;
  esac
done

# ------------------------------------------------------------------ configuration (.env overrides defaults)
env_value() {   # env_value NAME DEFAULT → value from the environment, else .env, else DEFAULT
  local v="${!1:-}"
  if [ -z "$v" ] && [ -f .env ]; then
    v=$(sed -n "s/^[[:space:]]*$1=\([^#]*\).*/\1/p" .env | tail -1 | sed 's/[[:space:]]*$//')
  fi
  printf '%s' "${v:-$2}"
}
HOST=$(env_value PUBLIC_HOST localhost)
GATEWAY_PORT=$(env_value GATEWAY_PORT 8080)
WEB_PORT=$(env_value WEB_PORT 8081)
PROMETHEUS_PORT=$(env_value PROMETHEUS_PORT 9090)
OLLAMA_PORT=$(env_value OLLAMA_PORT 11434)
CONSOLE_PORT=$(env_value CONSOLE_PORT 8090)
CONSOLE_HOST=${CONSOLE_HOST:-127.0.0.1}      # the console server reads it from the environment only
case "$CONSOLE_HOST" in 0.0.0.0|::|"") CONSOLE_URL="http://127.0.0.1:$CONSOLE_PORT" ;; *) CONSOLE_URL="http://$CONSOLE_HOST:$CONSOLE_PORT" ;; esac
LLM_MODEL=$(env_value LLM_MODEL qwen3:8b)
DATA_DIR=$(env_value DATA_DIR /var/tmp/air-harness)
API="http://$HOST:$GATEWAY_PORT"
POSTGRES_DB=$(env_value POSTGRES_DB air_harness)
ADMIN_USER=$(env_value ADMIN_USER admin)
ADMIN_PASSWORD=$(env_value ADMIN_PASSWORD admin-dev)
AUTH_REQUIRED=$(env_value AUTH_REQUIRED false)
# CHAT_LLM_URL set to nothing means "no model" (compose keeps an empty value), so empty is not the default here
if [ -n "${CHAT_LLM_URL+set}" ]; then MODEL_URL=$CHAT_LLM_URL
elif grep -qE '^[[:space:]]*CHAT_LLM_URL=' .env 2>/dev/null; then MODEL_URL=$(env_value CHAT_LLM_URL "")
else MODEL_URL=http://ollama:11434/v1; fi

json_string() {   # a value as a JSON string: backslash, quote and control characters escaped
  local v=$1; v=${v//\\/\\\\}; v=${v//\"/\\\"}; v=${v//$'\n'/\\n}; v=${v//$'\t'/\\t}; v=${v//$'\r'/\\r}
  printf '"%s"' "$v"
}
shell_quoted() {  # a value as one shell word, safe to paste
  printf "'%s'" "${1//\'/\'\\\'\'}"
}

setting() {   # setting NAME DEFAULT [NOTE] → one line: the variable, its value in effect, where it comes from
  local v; v=$(env_value "$1" "$2")
  printf '  %-26s %-34s %s%s%s\n' "$1" "$v" "$DIM" "$( [ "$v" = "$2" ] && printf default || printf 'set by you' )${3:+ · $3}" "$N"
}

running() { docker compose --profile observability --profile local-llm ps --status running --services 2>/dev/null | grep -qx "$1"; }

# ------------------------------------------------------------------ URLs + next steps
print_urls() {
  printf '\n%sAccessible URLs%s\n' "$B" "$N"
  if running gateway; then
    printf '  %-26s %s%s%s\n' "Web portal (rag-web)" "$C" "http://$HOST:$WEB_PORT" "$N  analyze · search · graph · chat · plan · agents · write"
    printf '  %-26s %s%s%s\n' "Public API" "$C" "$API" "$N  (opens the docs)"
    printf '  %-26s %s%s%s\n' "API docs (Swagger UI)" "$C" "$API/docs" "$N"
    printf '  %-26s %s%s%s\n' "API docs (ReDoc)" "$C" "$API/redoc" "$N"
    printf '  %-26s %s%s%s\n' "OpenAPI schema" "$C" "$API/openapi.json" "$N"
    printf '  %-26s %s%s%s\n' "Gateway health" "$C" "$API/healthz" "$N"
    printf '  %-26s %s%s%s\n' "Gateway metrics" "$C" "$API/metrics" "$N"
    printf '  %-26s %s\n' "  create a post" "POST $API/api/posts"
    printf '  %-26s %s\n' "  read a post" "GET  $API/api/posts/{id}"
    printf '  %-26s %s\n' "  search" "GET  $API/api/search?q=hello"
  else
    warn "gateway is not running — start the stack with make up"
  fi
  if running prometheus; then
    printf '  %-26s %s%s%s\n' "Prometheus" "$C" "http://$HOST:$PROMETHEUS_PORT" "$N"
    printf '  %-26s %s%s%s\n' "  scrape targets" "$C" "http://$HOST:$PROMETHEUS_PORT/targets" "$N"
    printf '  %-26s %s%s%s\n' "  alert rules" "$C" "http://$HOST:$PROMETHEUS_PORT/alerts" "$N"
  else
    printf '  %-26s %s\n' "Prometheus" "${DIM}not running (make up starts it)${N}"
  fi
  if running ollama; then
    printf '  %-26s %s%s%s\n' "Local LLM (OpenAI API)" "$C" "http://$HOST:$OLLAMA_PORT/v1" "$N"
  else
    printf '  %-26s %s\n' "Local LLM" "${DIM}not running (make up starts it)${N}"
  fi

  if [ -n "${CONSOLE_STARTING:-}" ] || curl -fsS -o /dev/null "$CONSOLE_URL/api/files" 2>/dev/null; then
    printf '  %-26s %s%s%s\n' "Harness console (web UI)" "$C" "$CONSOLE_URL" "$N  API playground · harness runs · agent tasks"
    case "$CONSOLE_HOST" in
      127.*|localhost|::1) printf '  %-26s %s\n' "" "${DIM}no sign-in; this machine only (CONSOLE_HOST=$CONSOLE_HOST)${CONSOLE_STARTING:+; it starts below, Ctrl-C stops it}${N}" ;;
      *) printf '  %-26s %s\n' "" "${DIM}no sign-in${CONSOLE_STARTING:+; it starts below, Ctrl-C stops it}${N}"
         warn "the console listens on $CONSOLE_HOST (CONSOLE_HOST), has no sign-in and can run make targets: anyone who can reach this machine can use it" ;;
    esac
  else
    printf '  %-26s %s\n' "Harness console (web UI)" "${DIM}not running: make up starts it in the background, make console in the foreground${N}"
  fi

  printf '\n%sSign in%s %s(the first administrator, as configured)%s\n' "$B" "$N" "$DIM" "$N"
  printf '  %-26s %s%s%s  user %s%s%s  password %s%s%s\n' "Web portal, Sign in" "$C" "http://$HOST:$WEB_PORT" "$N" \
    "$B" "$ADMIN_USER" "$N" "$B" "$ADMIN_PASSWORD" "$N"
  printf '  %-26s %s\n' "" "${DIM}used once, when the first user is created: a password changed since then, or users that existed${N}"
  printf '  %-26s %s\n' "" "${DIM}before ADMIN_PASSWORD was set, are not shown here${N}"
  printf '  %-26s %s\n' "  the same over the API" \
    "curl -X POST $API/api/auth/login -H 'content-type: application/json' -d $(shell_quoted "{\"username\":$(json_string "$ADMIN_USER"),\"password\":$(json_string "$ADMIN_PASSWORD")}")"
  printf '  %-26s %s\n' "  then" "send the returned token as  Authorization: Bearer <token>"
  if [ "$AUTH_REQUIRED" = true ]; then
    printf '  %-26s %s\n' "Sign-in is required" "every /api call needs a token (AUTH_REQUIRED=true)"
  else
    printf '  %-26s %s\n' "Sign-in is optional" "the API also answers without a token (AUTH_REQUIRED=false)"
  fi
  printf '  %-26s %s\n' "More users" "an administrator adds them in the portal (Users) or with POST $API/api/users"
  printf '  %-26s %s\n' "Prometheus, local LLM" "no sign-in"
  printf '  %-26s %s\n' "Harness console" "no sign-in"
  [ "$ADMIN_PASSWORD" = admin-dev ] && warn "the administrator password is the development default: set ADMIN_PASSWORD in .env before anyone else can reach this machine"

  printf '\n%sDatabases%s %s(no host port: reach them through docker compose)%s\n' "$B" "$N" "$DIM" "$N"
  printf '  %-26s %s\n' "PostgreSQL (superuser)" "user postgres  password $(env_value POSTGRES_PASSWORD postgres-dev)  database $POSTGRES_DB"
  printf '  %-26s %s\n' "" "docker compose exec postgres psql -U postgres -d $POSTGRES_DB"
  local svc
  for svc in content search notify planner agent accounts; do
    printf '  %-26s %s\n' "  ${svc}_svc" "schema $svc  password $(env_value "$(printf '%s' "$svc" | tr a-z A-Z)_DB_PASSWORD" "$svc-dev")"
  done
  printf '  %-26s %s\n' "Neo4j (graph)" "user neo4j  password $(env_value GRAPH_DB_PASSWORD graph-dev)"
  printf '  %-26s %s\n' "" "docker compose exec neo4j cypher-shell -u neo4j -p $(env_value GRAPH_DB_PASSWORD graph-dev)"

  printf '\n%sSettings in effect%s %s(change them in .env; all of them: .env.example)%s\n' "$B" "$N" "$DIM" "$N"
  setting PUBLIC_HOST localhost "host name in the links above"
  setting GATEWAY_PORT 8080 "public API"
  setting WEB_PORT 8081 "web portal"
  setting PROMETHEUS_PORT 9090
  setting OLLAMA_PORT 11434 "local LLM"
  setting CONSOLE_PORT 8090
  setting AUTH_REQUIRED false "true: every /api call needs a sign-in"
  setting ADMIN_USER admin "first administrator"
  setting TOKEN_TTL_HOURS 8 "how long a sign-in lasts"
  if [ -n "$MODEL_URL" ]; then setting CHAT_LLM_URL http://ollama:11434/v1 "model for chat, planner and agents"
  else printf '  %-26s %-34s %s%s%s\n' CHAT_LLM_URL "(empty)" "$DIM" "set by you · no model: chat lists sources, the planner uses its rules" "$N"; fi
  setting CHAT_MODEL qwen3:8b "its model name"
  setting DATA_DIR /var/tmp/air-harness "where data is kept"
  if running agent && command -v curl >/dev/null && [ -n "$MODEL_URL" ]; then
    local state; state=$(curl -sS -m 3 -w '\n%{http_code}' "$API/api/agents/model" 2>/dev/null)
    case "$state" in
      *'"reachable":true'*) printf '  %-26s %s\n' "Model" "${G}answering${N} at $MODEL_URL" ;;
      *$'\n'401) printf '  %-26s %s\n' "Model" "its state needs a sign-in (AUTH_REQUIRED=true): see the portal, or GET $API/api/agents/model with a token" ;;
      *'"reachable":false'*) printf '  %-26s %s\n' "Model" "${Y}not reachable${N} at $MODEL_URL: chat lists sources, the planner uses its rules (make up starts one)" ;;
      *) printf '  %-26s %s\n' "Model" "${Y}state unknown${N}: the API did not answer" ;;
    esac
  fi

  printf '\n%sInternal only%s %s(no host port by design — reach them through the stack)%s\n' "$B" "$N" "$DIM" "$N"
  printf '  %-26s %s\n' "Services" "content, search, notify, graph, chat, planner, agent, mcp, accounts: http://<name>:8000"
  printf '  %-26s %s\n' "" "signed calls only (TRUSTED_CALLERS)"
  printf '  %-26s %s\n' "Kafka" "docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 --list"
  printf '  %-26s %s\n' "Logs" "make logs s=content"

  printf '\n%sReports and data%s\n' "$B" "$N"
  printf '  %-26s %s\n' "Harness report" ".harness/report.md$( [ -f .harness/report.md ] && printf ' (%s)' "$(head -1 .harness/report.md | sed 's/.*: //')")"
  printf '  %-26s %s\n' "Search eval report" ".harness/eval-report.md"
  printf '  %-26s %s\n' "Persistent data" "$DATA_DIR"
}

print_next() {
  printf '\n%sNext steps%s\n' "$B" "$N"
  printf '  1. Open the harness console:          %smake console%s → %s  (or the API docs: %s/docs)\n' "$C" "$N" "$CONSOLE_URL" "$API"
  printf '  2. Learn the loop:                    %smake guide%s  (or make guide t=harness)\n' "$C" "$N"
  printf '  3. Check the repo like an agent will: %smake harness-fast%s → .harness/report.md\n' "$C" "$N"
  printf '  4. Give a coding agent its first task: %smake guide t=prompts%s, then e.g.\n' "$C" "$N"
  printf '       %sclaude "$(./help.sh prompt 01)"%s        (or paste the text into any agent)\n' "$C" "$N"
  printf '  5. Stop everything:                   %smake down%s\n' "$C" "$N"
  printf '  %sEvery command is a make target: make help%s\n' "$DIM" "$N"
}

start_console() {
  python3 -c 'import yaml' 2>/dev/null || { warn "the console needs python3 with PyYAML: pip install pyyaml"; return 1; }
  stop_console
  mkdir -p .harness
  nohup python3 harness/console/server.py > .harness/console.log 2>&1 &
  echo $! > .harness/console.pid
  for _ in $(seq 1 20); do curl -fsS -o /dev/null "$CONSOLE_URL/api/files" 2>/dev/null && { ok "console on $CONSOLE_URL (log: .harness/console.log)"; return 0; }; sleep 0.25; done
  warn "the console did not start — see .harness/console.log"; return 1
}
stop_console() {
  [ -f .harness/console.pid ] && kill "$(cat .harness/console.pid)" 2>/dev/null; rm -f .harness/console.pid; return 0
}

# ------------------------------------------------------------------ preflight
preflight() {
  title "Preflight"
  command -v docker >/dev/null || die "docker is not installed" "https://docs.docker.com/engine/install/"
  docker info >/dev/null 2>&1 || die "the Docker daemon is not reachable" "start Docker Desktop / 'sudo systemctl start docker', then re-run"
  local v; v=$(docker compose version --short 2>/dev/null) || die "docker compose v2 is missing" "install the compose plugin"
  ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null), compose $v"
  command -v make >/dev/null || die "make is not installed" "apt install make / xcode-select --install"
  ok "make"
  if [ -f .env ]; then ok ".env found (overrides defaults)"; else ok "no .env — using defaults (cp .env.example .env to change them)"; fi
  if ! running gateway && command -v nc >/dev/null; then
    for p in "$GATEWAY_PORT" "$WEB_PORT" $( [ $OBS = 1 ] && echo "$PROMETHEUS_PORT"); do
      nc -z "$HOST" "$p" 2>/dev/null && die "port $p is already in use" "set GATEWAY_PORT / WEB_PORT / PROMETHEUS_PORT in .env"
    done
    ok "ports $GATEWAY_PORT, $WEB_PORT$( [ $OBS = 1 ] && echo ", $PROMETHEUS_PORT") free"
  fi
  if [ $LLM = 1 ] && ! running ollama && (exec 3<>"/dev/tcp/127.0.0.1/$OLLAMA_PORT") 2>/dev/null; then
    curl -fsS -m 3 -o /dev/null "http://127.0.0.1:$OLLAMA_PORT/api/tags" 2>/dev/null \
      || die "port $OLLAMA_PORT is used by another program, not Ollama" "free it, or set OLLAMA_PORT in .env"
    HOST_OLLAMA=1                    # an Ollama installed on this machine: use it instead of starting a second one
    [ "$(env_value CHAT_LLM_URL http://ollama:11434/v1)" = http://ollama:11434/v1 ] \
      && export CHAT_LLM_URL="http://host.docker.internal:$OLLAMA_PORT/v1"
    ok "Ollama is already running on port $OLLAMA_PORT: the review agent and Chat use it (no second one is started)"
  fi
  mkdir -p .harness
}

smoke_test() {
  title "Smoke test (create → read → search through the public API)"
  if ! command -v curl >/dev/null; then warn "curl not found — skipped"; return 0; fi
  local marker="smoke$(date +%s)" body id
  body=$(curl -fsS -X POST "$API/api/posts" -H 'content-type: application/json' \
         -d "{\"title\":\"Welcome to air-harness $marker\",\"body\":\"Created by run.sh\",\"author\":\"run-sh\"}") \
    || { fail "POST /api/posts failed"; return 1; }
  id=$(printf '%s' "$body" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
  ok "created post $id"
  curl -fsS "$API/api/posts/$id" >/dev/null && ok "read post $id" || { fail "GET /api/posts/$id failed"; return 1; }
  for _ in $(seq 1 40); do
    if curl -fsS "$API/api/search?q=$marker" | grep -q "\"id\":$id"; then ok "post $id found by search (indexed via Kafka)"; return 0; fi
    sleep 0.5
  done
  fail "post $id not searchable after 20s — check: make logs s=search"; return 1
}

harness_checks() {
  local rc=0
  title "Harness: seeded defects (every sensor can still fire)"
  run make -s harness-selftest | grep -vE '^\s*Container' || rc=1
  if python3 -c 'import yaml' 2>/dev/null; then
    run make -s harness-selftest-host || rc=1
  fi
  title "Harness: fast loop (what an agent runs after every change)"
  run make -s harness-fast | grep -E '^\[|report' || true
  head -1 .harness/report.md | grep -q GREEN && ok "pre-commit stage GREEN" || { fail "pre-commit stage RED — read .harness/report.md"; rc=1; }
  if python3 -c 'import yaml' 2>/dev/null; then
    title "Harness: integration (unit + contract against the running stack)"
    run make -s harness-integration | grep -E '^\[|report' || true
    head -1 .harness/report.md | grep -q GREEN && ok "integration stage GREEN" || { fail "integration stage RED — read .harness/report.md"; rc=1; }
    if [ $FULL = 1 ]; then
      title "Harness: pipeline (everything CI runs: + eval, alert rules)"
      run make -s harness-pipeline | grep -E '^\[|report' || true
      head -1 .harness/report.md | grep -q GREEN && ok "pipeline stage GREEN" || { fail "pipeline stage RED — read .harness/report.md"; rc=1; }
    fi
  else
    warn "host-plane stages need python3 + PyYAML (pip install pyyaml); running the contract suite directly"
    run make -s contract | tail -1 || rc=1
  fi
  return $rc
}

# ------------------------------------------------------------------ main
case "$MODE" in
  down)
    title "Stopping air-harness"
    stop_console
    run make -s down
    ok "stopped; data kept in $DATA_DIR (make purge deletes it)"
    exit 0 ;;
  console-stop)
    stop_console; ok "console stopped"; exit 0 ;;
  urls)
    docker info >/dev/null 2>&1 || die "the Docker daemon is not reachable"
    printf '%sair-harness%s\n' "$B" "$N"
    docker compose --profile observability --profile local-llm ps --format 'table {{.Service}}\t{{.Status}}' 2>/dev/null | sed 's/^/  /'
    print_urls; print_next; exit 0 ;;
esac

printf '%sair-harness%s — agent harness + reference system %s(./help.sh for the guide)%s\n' "$B" "$N" "$DIM" "$N"
preflight

title "Building and starting the stack (first run downloads images: a few minutes)"
start=$(date +%s)
if [ $OBS = 1 ]; then run make -s up-observability URLS=0; else run make -s up-core URLS=0; fi \
  || die "the stack did not become healthy" "see: docker compose ps -a; make logs s=<service>"
ok "all services healthy in $(( $(date +%s) - start ))s"
docker compose --profile observability ps --format 'table {{.Service}}\t{{.Status}}' | sed 's/^/    /'

status=0
smoke_test || status=1

if [ $LLM = 1 ]; then
  title "Local LLM for the review agent and Chat ($LLM_MODEL)"
  export LLM_BASE_URL="${LLM_BASE_URL:-$(env_value LLM_BASE_URL http://host.docker.internal:$OLLAMA_PORT/v1)}"
  if [ $HOST_OLLAMA = 1 ]; then
    tools/ollama-pull.sh "http://127.0.0.1:$OLLAMA_PORT" "$LLM_MODEL" host \
      && ok "your Ollama serves $LLM_MODEL (LLM_BASE_URL=$LLM_BASE_URL)" \
      || warn "no model yet: the review agent reports BLIND and Chat lists the sources until it is pulled"
    docker compose exec -T agent python -c "import urllib.request; urllib.request.urlopen('http://host.docker.internal:$OLLAMA_PORT/api/tags', timeout=3)" >/dev/null 2>&1 \
      || warn "the containers cannot reach your Ollama (it listens on 127.0.0.1 only, the Linux default): sudo systemctl edit ollama → Environment=OLLAMA_HOST=0.0.0.0, then restart it"
  else
    run make -s llm LLM_MODEL="$LLM_MODEL" URLS=0 && ok "model ready on http://$HOST:$OLLAMA_PORT/v1; this run reviews with it (LLM_BASE_URL=$LLM_BASE_URL)" \
      || warn "could not start or pull the model — the review agent will report BLIND (advisory, not blocking)"
  fi
  grep -qE '^LLM_BASE_URL=[^ #]' .env 2>/dev/null || warn "to keep the review agent on in later runs: echo 'LLM_BASE_URL=$LLM_BASE_URL' >> .env"
fi

if [ $CHECK = 1 ]; then harness_checks || status=1; fi
if [ $CONSOLE = 1 ]; then title "Harness console"; start_console || warn "continuing without the console (make console starts it later)"; fi

print_urls
print_next
if [ $status = 0 ]; then printf '\n%s✔ air-harness is up.%s\n' "$G" "$N"; else printf '\n%s✘ air-harness is up, but some checks failed (see above).%s\n' "$R" "$N"; fi
exit $status
