# GQL AI Agent (`spl1x/gql-ai-agent`)

Kontejner se sdíleným **PydanticAI agentem** a vestavěným **webovým AI chat rozhraním** (port `7932`).
Podporuje napojení na libovolný OpenAI-compatible LLM endpoint (Google Gemini, OpenAI, lokální modely), libovolný GraphQL subgraf založený na **`hrbolek/gql_evolution`** (dynamická introspekce schématu, Apollo Federation SDL `_service { sdl }`, automatické získání a obnova JWT tokenu přes `GQL_AUTO_AUTH`, `*Page` / `*ById` dotazy i libovolné mutace), čtení i editaci souborů připojeného repozitáře (`/workspace`), perzistentní dlouhodobou paměť (SQLite + FTS5) včetně automatického i ručního indexování externích Git repozitářů (`index_repositories` / `AUTO_INDEX_REPOS` s porovnáním commitu/tagu / `--ingest-repos`), OpenTelemetry observability (**Arize Phoenix** / OTLP / Logfire), volitelnou správu Docker kontejnerů (`ENABLE_DOCKER_ACCESS`), headless prohlížeč **Playwright Chromium** a vzdálený **GitHub MCP server**.

---

## Rychlé spuštění

### 1. `docker run`

```bash
docker run --rm --shm-size=1g -p 7932:7932 \
  --env-file .env \
  --group-add 0 \
  -v /cesta/k/repozitaru:/workspace \
  -v gql-ai-agent-memory:/data/memory \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --add-host=host.docker.internal:host-gateway \
  spl1x/gql-ai-agent:latest
```

Webové rozhraní poběží na **http://localhost:7932**.

### 2. `docker-compose.yml` (včetně lokální Arize Phoenix observability)

```yaml
services:
  phoenix:
    image: arizephoenix/phoenix:latest
    container_name: gql-ai-agent-phoenix
    ports:
      - "${PHOENIX_PORT:-6006}:6006"
      - "${PHOENIX_GRPC_PORT:-4317}:4317"
    environment:
      PHOENIX_WORKING_DIR: /phoenix-data
      PHOENIX_ENABLE_AUTH: "${PHOENIX_ENABLE_AUTH:-false}"
    volumes:
      - "phoenix_data:/phoenix-data"
    restart: unless-stopped

  ai_agent:
    image: spl1x/gql-ai-agent:latest
    container_name: gql-ai-agent
    shm_size: "1gb"
    depends_on:
      - phoenix
    ports:
      - "${AGENT_PORT:-7932}:7932"
    env_file:
      - .env
    environment:
      WORKSPACE_DIR: /workspace
      MEMORY_DIR: /data/memory
      OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_EXPORTER_OTLP_ENDPOINT:-http://phoenix:6006/v1/traces}
    group_add:
      - "${DOCKER_GID:-0}"
    volumes:
      - "${WORKSPACE_HOST_DIR:-.}:/workspace"
      - "agent_memory:/data/memory"
      - "${DOCKER_SOCKET_PATH:-/var/run/docker.sock}:/var/run/docker.sock"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    restart: unless-stopped

volumes:
  agent_memory:
  phoenix_data:
```

Spuštění:
```bash
docker compose up -d
```
- Agent Web UI: **http://localhost:7932**
- Arize Phoenix UI: **http://localhost:6006**

---

## Proměnné prostředí (`.env`)

> **Pozor:** V souboru `.env` piš hodnoty **bez uvozovek** (např. `GQL_TOKEN=eyJ...`, ne `GQL_TOKEN="eyJ..."`). Po změně `.env` restartuj kontejner příkazem `docker compose up -d --force-recreate`.

| Proměnná | Povinná | Výchozí hodnota | Popis |
|---|---|---|---|
| `AI_MODEL` | **Ano** | – | Název modelu (např. `gemini-2.5-flash`, `gpt-4o-mini`). |
| `AI_BASE_URL` | **Ano** | – | Base URL OpenAI-compatible API (např. `https://generativelanguage.googleapis.com/v1beta/openai/` nebo `https://api.openai.com/v1`). |
| `AI_API_KEY` | **Ano** | – | API klíč ke zvolenému LLM providerovi. |
| `AI_MODELS` | Ne | *(prázdné)* | Další LLM modely pro přepínač ve Web UI (`auto` načte z `GET {AI_BASE_URL}/models`, nebo čárkou oddělený seznam `gpt-5.4,gpt-6-luna`). |
| `AI_MODELS_JSON` | Ne | *(prázdné)* | JSON pole nebo cesta k `.json` souboru pro kombinaci více různých LLM providerů/endpointů. |
| `GQL_ENDPOINT` | Ne | `http://localhost:33008/gql` | URL GraphQL subgrafu (`hrbolek/gql_evolution`). Pro server běžící na hostiteli použij `http://host.docker.internal:33008/gql`. Prázdná hodnota = GQL toolset vypnut. |
| `GQL_TOKEN` | Ne | *(prázdné)* | Volitelný statický JWT token (**bez** prefixu `Bearer `). Pokud zůstane prázdný a `GQL_AUTO_AUTH=true`, získá se automaticky. |
| `GQL_AUTO_AUTH` | Ne | `true` | `true` = lazy automatické přihlášení a obnova JWT tokenu v RAM (z `.env` nebo `docker-compose.yml` ve `/workspace`). |
| `GQL_AUTH_URL` | Ne | *(autodetekce)* | Volitelná URL auth/frontend služby (např. `http://host.docker.internal:33001`). |
| `GQL_AUTH_USERNAME` | Ne | *(autodetekce)* | Volitelný uživatel/e-mail pro auto-login (prázdné = vyčte se z `docker-compose.yml` nebo výchozí dev účet). |
| `GQL_AUTH_PASSWORD` | Ne | *(autodetekce)* | Volitelné heslo pro auto-login (prázdné = vyčte se z `docker-compose.yml` nebo výchozí dev heslo). |
| `SUBGRAPH_NAME` | Ne | *(autodetekce)* | Volitelný název subgrafu. Když zůstane prázdný, zjistí se automaticky z `pyproject.toml` ve `/workspace`, názvu složky, nebo použije `gql_evolution`. |
| `PROJECT_REPO_URL` | Ne | *(prázdné)* | Volitelný odkaz na Git repozitář cílového projektu (např. `https://github.com/org/muj-gql-projekt.git`). Předává se agentovi do běhového kontextu (včetně `owner/repo` pro GitHub MCP). |
| `GITHUB_TOKEN` | Ne | *(prázdné)* | GitHub Personal Access Token. Po vyplnění se automaticky připojí GitHub MCP server a přístup k privátním repozitářům pro `index_repositories`. |
| `GITHUB_MCP_URL` | Ne | `https://api.githubcopilot.com/mcp/` | URL vzdáleného GitHub MCP serveru. |
| `GITHUB_MCP_TOOLSETS` | Ne | `repos,issues,pull_requests` | Čárkou oddělený seznam aktivních GitHub MCP toolsetů. |
| `GITHUB_MCP_READONLY` | Ne | `true` | `true` = bezpečný read-only režim pro GitHub MCP; `false` = povolí i zápisové operace. |
| `WORKSPACE_DIR` | Ne | `/workspace` | Cesta uvnitř kontejneru, kterou agent čte/upravuje přes workspace nástroje. |
| `WORKSPACE_READONLY` | Ne | `false` | `false` = povoluje editaci, vytváření a mazání souborů (a screenshoty); `true` = režim jen pro čtení. |
| `ENABLE_MEMORY` | Ne | `true` | `true` = zapnutá perzistentní SQLite dlouhodobá paměť a nástroj `index_repositories`; `false` = vypnuto. |
| `MEMORY_DIR` | Ne | `/data/memory` | Adresář pro `memory.db` uvnitř kontejneru (připojený na perzistentní volume). |
| `MEMORY_READONLY` | Ne | `false` | `true` = agent může paměť pouze číst a vyhledávat. |
| `MEMORY_PROMPT_MAX_CHARS` | Ne | `3000` | Maximální délka souhrnu paměti automaticky vkládaného do instrukcí agenta. |
| `AUTO_INDEX_REPOS` | Ne | `true` | `true` = při spuštění na pozadí zkontroluje repozitáře z `instructions.md` podle commitu/tagu a zaindexuje jen nové/změněné; `false` = vypnuto. |
| `ENABLE_OBSERVABILITY` | Ne | `true` | `true` = zapne OpenTelemetry instrumentaci PydanticAI (`Agent.instrument_all()`). |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Ne | *(Compose: `http://phoenix:6006/v1/traces`)* | OTLP/HTTP endpoint pro export traců (v Compose výchozí lokální Arize Phoenix). |
| `OTEL_EXPORTER_OTLP_HEADERS` | Ne | *(prázdné)* | Volitelné hlavičky pro OTLP export (`key=value,...`). |
| `LOGFIRE_TOKEN` | Ne | *(prázdné)* | Volitelný token pro Pydantic Logfire. |
| `OBSERVABILITY_PROJECT_NAME` | Ne | `gql-ai-agent` | Název projektu ve Phoenixu (`openinference.project.name`). |
| `OBSERVABILITY_INCLUDE_CONTENT` | Ne | `true` | `true` = zahrnout obsah promptů/odpovědí; `false` = jen metadata a tokeny. |
| `OBSERVABILITY_CONSOLE` | Ne | `false` | `true` = vypisovat spany také do `docker logs`. |
| `ENABLE_DOCKER_ACCESS` | Ne | `false` | `true` = povolí agentovi spouštět, restartovat a znovusestavovat kontejnery přes `/var/run/docker.sock`. |
| `DOCKER_COMPOSE_PROJECT` | Ne | *(prázdné)* | Volitelný výchozí název Docker Compose projektu (`-p`). |
| `DOCKER_GID` | Ne | `0` | *(Docker Compose)* GID skupiny `/var/run/docker.sock` na hostiteli (`0` na macOS Docker Desktop; Linux: `stat -c '%g' /var/run/docker.sock`). |
| `ENABLE_BROWSER` | Ne | `true` | `true` = aktivní headless Playwright Chromium toolset; `false` = vypnuto. |
| `WORKSPACE_HOST_DIR` | Ne | `.` | *(Docker Compose)* Složka na hostiteli připojená do `/workspace`. |
| `AGENT_PORT` | Ne | `7932` | *(Docker Compose)* Port na hostiteli (změň např. na `7933`, pokud je `7932` obsazený). |
| `PHOENIX_PORT` | Ne | `6006` | *(Docker Compose)* Port na hostiteli pro Arize Phoenix UI (`http://localhost:6006`). |

---

## Ukázkový `.env`

```env
# LLM (Google Gemini přes OpenAI-compatible API)
AI_MODEL=gemini-2.5-flash
AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
AI_API_KEY=tvuj-api-klic

# GraphQL subgraf (hrbolek/gql_evolution) běžící na hostiteli
GQL_ENDPOINT=http://host.docker.internal:33008/gql
GQL_TOKEN=
GQL_AUTO_AUTH=true
GQL_AUTH_URL=
GQL_AUTH_USERNAME=
GQL_AUTH_PASSWORD=
SUBGRAPH_NAME=
PROJECT_REPO_URL=https://github.com/org/muj-gql-projekt.git

# Volitelný GitHub MCP server
GITHUB_TOKEN=
GITHUB_MCP_URL=https://api.githubcopilot.com/mcp/
GITHUB_MCP_TOOLSETS=repos,issues,pull_requests
GITHUB_MCP_READONLY=true

# Workspace, paměť, observability, Docker socket a headless browser
WORKSPACE_READONLY=false
ENABLE_MEMORY=true
MEMORY_READONLY=false
AUTO_INDEX_REPOS=true
ENABLE_OBSERVABILITY=true
OBSERVABILITY_PROJECT_NAME=gql-ai-agent
ENABLE_DOCKER_ACCESS=false
DOCKER_GID=0
ENABLE_BROWSER=true

# Docker Compose
AGENT_PORT=7932
PHOENIX_PORT=6006
WORKSPACE_HOST_DIR=../muj-gql-projekt
```

---

## Porty, svazky a CLI režim

- **Porty:**
  - `7932` – HTTP Web UI agenta + healthcheck na `/`
  - `6006` – Arize Phoenix Observability Web UI + OTLP/HTTP (`4317` pro OTLP/gRPC)
- **Svazky:**
  - `/workspace` – zdrojový kód cílového projektu (pro editaci read-write; pro read-only připoj `:ro` a nastav `WORKSPACE_READONLY=true`),
  - `/data/memory` – perzistentní SQLite databáze dlouhodobé paměti agenta (`memory.db`),
  - `/phoenix-data` – perzistentní databáze traců v Arize Phoenix,
  - `/var/run/docker.sock` – volitelný přístup k Docker daemonu (aktivuje se proměnnou `ENABLE_DOCKER_ACCESS=true`).
- **Spuštění v interaktivním CLI režimu místo Web UI:**
  ```bash
  docker run --rm -it --shm-size=1g --env-file .env \
    -v /cesta/k/repozitaru:/workspace \
    -v gql-ai-agent-memory:/data/memory \
    spl1x/gql-ai-agent:latest \
    python main.py --workspace /workspace
  ```
- **Dávkové zaindexování externích repozitářů do paměti kontejneru:**
  ```bash
  docker exec gql-ai-agent python main.py --ingest-repos https://github.com/hrbolek/gql_evolution https://github.com/hrbolek/uoishelpers
  ```
