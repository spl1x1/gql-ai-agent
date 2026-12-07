# GQL AI Agent (`spl1x/gql-ai-agent`)

Kontejner se sdíleným **PydanticAI agentem** a vestavěným **webovým AI chat rozhraním** (port `7932`).
Podporuje napojení na libovolný OpenAI-compatible LLM endpoint (Google Gemini, OpenAI, lokální modely), libovolný GraphQL subgraf založený na **`hrbolek/gql_evolution`** (dynamická introspekce schématu, Apollo Federation SDL `_service { sdl }`, automatické získání a obnova JWT tokenu přes `GQL_AUTO_AUTH`, `*Page` / `*ById` dotazy i libovolné mutace), čtení i editaci souborů připojeného repozitáře (`/workspace`), perzistentní dlouhodobou paměť (SQLite + FTS5), volitelnou správu Docker kontejnerů (`ENABLE_DOCKER_ACCESS`), headless prohlížeč **Playwright Chromium** a vzdálený **GitHub MCP server**.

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

### 2. `docker-compose.yml`

```yaml
services:
  ai_agent:
    image: spl1x/gql-ai-agent:latest
    container_name: gql-ai-agent
    shm_size: "1gb"
    ports:
      - "${AGENT_PORT:-7932}:7932"
    env_file:
      - .env
    environment:
      WORKSPACE_DIR: /workspace
      MEMORY_DIR: /data/memory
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
```

Spuštění:
```bash
docker compose up -d
```

---

## Proměnné prostředí (`.env`)

> **Pozor:** V souboru `.env` piš hodnoty **bez uvozovek** (např. `GQL_TOKEN=eyJ...`, ne `GQL_TOKEN="eyJ..."`). Po změně `.env` restartuj kontejner příkazem `docker compose up -d --force-recreate`.

| Proměnná | Povinná | Výchozí hodnota | Popis |
|---|---|---|---|
| `AI_MODEL` | **Ano** | – | Název modelu (např. `gemini-2.5-flash`, `gpt-4o-mini`). |
| `AI_BASE_URL` | **Ano** | – | Base URL OpenAI-compatible API (např. `https://generativelanguage.googleapis.com/v1beta/openai/` nebo `https://api.openai.com/v1`). |
| `AI_API_KEY` | **Ano** | – | API klíč ke zvolenému LLM providerovi. |
| `GQL_ENDPOINT` | Ne | `http://localhost:33008/gql` | URL GraphQL subgrafu (`hrbolek/gql_evolution`). Pro server běžící na hostiteli použij `http://host.docker.internal:33008/gql`. Prázdná hodnota = GQL toolset vypnut. |
| `GQL_TOKEN` | Ne | *(prázdné)* | Volitelný statický JWT token (**bez** prefixu `Bearer `). Pokud zůstane prázdný a `GQL_AUTO_AUTH=true`, získá se automaticky. |
| `GQL_AUTO_AUTH` | Ne | `true` | `true` = lazy automatické přihlášení a obnova JWT tokenu v RAM (z `.env` nebo `docker-compose.yml` ve `/workspace`). |
| `GQL_AUTH_URL` | Ne | *(autodetekce)* | Volitelná URL auth/frontend služby (např. `http://host.docker.internal:33001`). |
| `GQL_AUTH_USERNAME` | Ne | *(autodetekce)* | Volitelný uživatel/e-mail pro auto-login (prázdné = vyčte se z `docker-compose.yml` nebo výchozí dev účet). |
| `GQL_AUTH_PASSWORD` | Ne | *(autodetekce)* | Volitelné heslo pro auto-login (prázdné = vyčte se z `docker-compose.yml` nebo výchozí dev heslo). |
| `SUBGRAPH_NAME` | Ne | *(autodetekce)* | Volitelný název subgrafu. Když zůstane prázdný, zjistí se automaticky z `pyproject.toml` ve `/workspace`, názvu složky, nebo použije `gql_evolution`. |
| `PROJECT_REPO_URL` | Ne | *(prázdné)* | Volitelný odkaz na Git repozitář cílového projektu (např. `https://github.com/org/muj-gql-projekt.git`). Předává se agentovi do běhového kontextu (včetně `owner/repo` pro GitHub MCP). |
| `GITHUB_TOKEN` | Ne | *(prázdné)* | GitHub Personal Access Token. Po vyplnění se automaticky připojí GitHub MCP server. |
| `GITHUB_MCP_URL` | Ne | `https://api.githubcopilot.com/mcp/` | URL vzdáleného GitHub MCP serveru. |
| `GITHUB_MCP_TOOLSETS` | Ne | `repos,issues,pull_requests` | Čárkou oddělený seznam aktivních GitHub MCP toolsetů. |
| `GITHUB_MCP_READONLY` | Ne | `true` | `true` = bezpečný read-only režim pro GitHub MCP; `false` = povolí i zápisové operace. |
| `WORKSPACE_DIR` | Ne | `/workspace` | Cesta uvnitř kontejneru, kterou agent čte/upravuje přes workspace nástroje. |
| `WORKSPACE_READONLY` | Ne | `false` | `false` = povoluje editaci, vytváření a mazání souborů (a screenshoty); `true` = režim jen pro čtení. |
| `ENABLE_MEMORY` | Ne | `true` | `true` = zapnutá perzistentní SQLite dlouhodobá paměť; `false` = vypnuto. |
| `MEMORY_DIR` | Ne | `/data/memory` | Adresář pro `memory.db` uvnitř kontejneru (připojený na perzistentní volume). |
| `MEMORY_READONLY` | Ne | `false` | `true` = agent může paměť pouze číst a vyhledávat. |
| `MEMORY_PROMPT_MAX_CHARS` | Ne | `3000` | Maximální délka souhrnu paměti automaticky vkládaného do instrukcí agenta. |
| `ENABLE_DOCKER_ACCESS` | Ne | `false` | `true` = povolí agentovi spouštět, restartovat a znovusestavovat kontejnery přes `/var/run/docker.sock`. |
| `DOCKER_COMPOSE_PROJECT` | Ne | *(prázdné)* | Volitelný výchozí název Docker Compose projektu (`-p`). |
| `DOCKER_GID` | Ne | `0` | *(Docker Compose)* GID skupiny `/var/run/docker.sock` na hostiteli (`0` na macOS Docker Desktop; Linux: `stat -c '%g' /var/run/docker.sock`). |
| `ENABLE_BROWSER` | Ne | `true` | `true` = aktivní headless Playwright Chromium toolset; `false` = vypnuto. |
| `WORKSPACE_HOST_DIR` | Ne | `.` | *(Docker Compose)* Složka na hostiteli připojená do `/workspace`. |
| `AGENT_PORT` | Ne | `7932` | *(Docker Compose)* Port na hostiteli (změň např. na `7933`, pokud je `7932` obsazený). |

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

# Workspace, paměť, Docker socket a headless browser
WORKSPACE_READONLY=false
ENABLE_MEMORY=true
MEMORY_READONLY=false
ENABLE_DOCKER_ACCESS=false
DOCKER_GID=0
ENABLE_BROWSER=true

# Docker Compose
AGENT_PORT=7932
WORKSPACE_HOST_DIR=../muj-gql-projekt
```

---

## Porty, svazky a CLI režim

- **Port:** `7932` (HTTP Web UI + healthcheck na `/`)
- **Svazky:**
  - `/workspace` – zdrojový kód cílového projektu (pro editaci read-write; pro read-only připoj `:ro` a nastav `WORKSPACE_READONLY=true`),
  - `/data/memory` – perzistentní SQLite databáze dlouhodobé paměti agenta (`memory.db`),
  - `/var/run/docker.sock` – volitelný přístup k Docker daemonu (aktivuje se proměnnou `ENABLE_DOCKER_ACCESS=true`).
- **Spuštění v interaktivním CLI režimu místo Web UI:**
  ```bash
  docker run --rm -it --shm-size=1g --env-file .env \
    -v /cesta/k/repozitaru:/workspace \
    -v gql-ai-agent-memory:/data/memory \
    spl1x/gql-ai-agent:latest \
    python main.py --workspace /workspace
  ```
