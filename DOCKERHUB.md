# GQL AI Agent (`spl1x/gql-ai-agent`)

Kontejner se sdíleným **PydanticAI agentem** a vestavěným **webovým AI chat rozhraním** (port `7932`).
Podporuje napojení na libovolný OpenAI-compatible LLM endpoint (Google Gemini, OpenAI, lokální modely), libovolný GraphQL subgraf založený na **`hrbolek/gql_evolution`** (dynamická introspekce schématu, Apollo Federation SDL `_service { sdl }`, automatické `*Page` / `*ById` dotazy i libovolné mutace), čtení i editaci souborů připojeného repozitáře (`/workspace`), headless prohlížeč **Playwright Chromium** a vzdálený **GitHub MCP server**.

---

## Rychlé spuštění

### 1. `docker run`

```bash
docker run --rm --shm-size=1g -p 7932:7932 \
  --env-file .env \
  -v /cesta/k/repozitaru:/workspace \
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
    volumes:
      - "${WORKSPACE_HOST_DIR:-.}:/workspace"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    restart: unless-stopped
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
| `GQL_TOKEN` | Ne | *(prázdné)* | JWT token pro autorizaci proti GraphQL endpointu (**bez** prefixu `Bearer `, doplňuje se automaticky). |
| `SUBGRAPH_NAME` | Ne | *(autodetekce)* | Volitelný název subgrafu. Když zůstane prázdný, zjistí se automaticky z `pyproject.toml` ve `/workspace`, názvu složky, nebo použije `gql_evolution`. |
| `GITHUB_TOKEN` | Ne | *(prázdné)* | GitHub Personal Access Token. Po vyplnění se automaticky připojí GitHub MCP server. |
| `GITHUB_MCP_URL` | Ne | `https://api.githubcopilot.com/mcp/` | URL vzdáleného GitHub MCP serveru. |
| `GITHUB_MCP_TOOLSETS` | Ne | `repos,issues,pull_requests` | Čárkou oddělený seznam aktivních GitHub MCP toolsetů. |
| `GITHUB_MCP_READONLY` | Ne | `true` | `true` = bezpečný read-only režim pro GitHub MCP; `false` = povolí i zápisové operace. |
| `WORKSPACE_DIR` | Ne | `/workspace` | Cesta uvnitř kontejneru, kterou agent čte/upravuje přes workspace nástroje. |
| `WORKSPACE_READONLY` | Ne | `false` | `false` = povoluje editaci, vytváření a mazání souborů (a screenshoty); `true` = režim jen pro čtení. |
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
GQL_TOKEN=eyJhbGciOiJSUzI1NiIs...
SUBGRAPH_NAME=

# Volitelný GitHub MCP server
GITHUB_TOKEN=
GITHUB_MCP_URL=https://api.githubcopilot.com/mcp/
GITHUB_MCP_TOOLSETS=repos,issues,pull_requests
GITHUB_MCP_READONLY=true

# Workspace a headless browser
WORKSPACE_READONLY=false
ENABLE_BROWSER=true

# Docker Compose
AGENT_PORT=7932
WORKSPACE_HOST_DIR=../muj-gql-projekt
```

---

## Porty, svazky a CLI režim

- **Port:** `7932` (HTTP Web UI + healthcheck na `/`)
- **Svazek:** `/workspace` (pro editaci souborů připojit read-write; pro čistě read-only režim připoj `:ro` a nastav `WORKSPACE_READONLY=true`)
- **Spuštění v interaktivním CLI režimu místo Web UI:**
  ```bash
  docker run --rm -it --shm-size=1g --env-file .env \
    -v /cesta/k/repozitaru:/workspace \
    spl1x/gql-ai-agent:latest \
    python main.py --workspace /workspace
  ```
