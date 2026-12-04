# Sdílený PydanticAI Agent (větev `AIAgent`)

Samostatná větev obsahující **pouze definice a nástroje sdíleného PydanticAI agenta** (bez DB/Service/GQL kódu konkrétního subgrafu). Díky tomu si může agenta snadno naklonovat a spouštět libovolný tým ve skupině nad vlastním repozitářem i GraphQL subgrafem — lokálně i v Docker kontejneru (`spl1x/gql-ai-agent`) s webovým AI rozhraním, editací souborů a headless prohlížečem **Playwright Chromium**.

## Struktura

```text
.
├── Dockerfile                    # Kontejner s PydanticAI Web UI (port 7932) + Playwright Chromium
├── docker-compose.yml            # Jednoduché spuštění kontejneru + připojení workspace
├── DOCKERHUB.md                  # Poznámky a dokumentace proměnných pro Docker Hub
├── .dockerignore
├── .github/workflows/
│   └── docker-ai-agent.yml       # Automatický build, push na spl1x/gql-ai-agent a sync DOCKERHUB.md
├── main.py                       # Vstupní bod (CLI i --web UI)
├── context.py                    # AgentContext a GraphQL executor (HTTP / in-process)
├── instructions.md               # Systémové instrukce agenta
├── toolsets/
│   ├── repo_toolset.py           # Čtení, vyhledávání, vytváření, editace a mazání souborů ve workspace
│   ├── browser_toolset.py        # Headless Playwright Chromium (otevření stránky, HTML, kontrola chyb, interakce, screenshot)
│   ├── gql_toolset.py            # Introspekce, obecné GQL dotazy + gql_personalities dotazy
│   └── github_mcp.py             # Napojení na GitHub MCP server (PydanticAI v1 i v2)
├── tests/
│   └── test_agent_toolsets.py    # Unit testy
├── requirements.txt              # Závislosti agenta
└── .env.example                  # Šablona proměnných prostředí
```

---

## Konfigurace `.env`

Před prvním spuštěním zkopíruj šablonu `.env.example` do `.env`:

```bash
cp .env.example .env
```

> **Důležité:**
> - Soubor `.env` obsahuje API klíče a tokeny – **nikdy ho necommituj do Gitu** (je uvedený v `.gitignore`).
> - Hodnoty piš **bez uvozovek** (např. `GQL_TOKEN=eyJ...`, nikoli `GQL_TOKEN="eyJ..."`), aby je Docker `env_file` předal čistě bez literálních znaků `"`.
> - Po každé úpravě `.env` u běžícího kontejneru znovu načti konfiguraci příkazem `docker compose up -d --force-recreate`.

### Přehled proměnných v `.env`

| Proměnná | Povinná | Výchozí hodnota | Popis |
|---|---|---|---|
| `AI_MODEL` | Ano | `gpt-4o-mini` | Název modelu na zvoleném OpenAI-compatible API (např. `gemini-2.5-flash`, `gpt-4o-mini`). |
| `AI_BASE_URL` | Ano | `https://api.openai.com/v1` | Base URL OpenAI-compatible endpointu (pro Google Gemini: `https://generativelanguage.googleapis.com/v1beta/openai/`). |
| `AI_API_KEY` | Ano | – | API klíč k modelu. |
| `GQL_ENDPOINT` | Ne | `http://localhost:33008/gql` | URL GraphQL endpointu. **V Dockeru** proti serveru běžícímu na hostiteli použij `http://host.docker.internal:33008/gql`. Nech prázdné, pokud nechceš GQL připojovat. |
| `GQL_TOKEN` | Ne | *(prázdné)* | JWT token pro autorizaci proti GraphQL serveru (**bez** prefixu `Bearer `, ten se doplňuje automaticky). |
| `SUBGRAPH_NAME` | Ne | `gql_personalities` | Název cílového subgrafu v `AgentContext`. |
| `GITHUB_TOKEN` | Ne | *(prázdné)* | GitHub Personal Access Token. Při vyplnění se automaticky aktivuje GitHub MCP server; prázdné = MCP vypnuto. |
| `GITHUB_MCP_URL` | Ne | `https://api.githubcopilot.com/mcp/` | URL vzdáleného GitHub MCP serveru. |
| `GITHUB_MCP_TOOLSETS` | Ne | `repos,issues,pull_requests` | Čárkou oddělený seznam povolených MCP sad nástrojů. |
| `GITHUB_MCP_READONLY` | Ne | `true` | `true` = bezpečný read-only režim pro GitHub MCP; `false` = povolí i zápisové nástroje. |
| `WORKSPACE_DIR` | Ne | `.` | Cesta k pracovnímu repozitáři při lokálním běhu bez Dockeru (v Dockeru se vždy mapuje na `/workspace`). |
| `WORKSPACE_READONLY` | Ne | `false` | `false` = povoluje agentovi vytvářet, editovat a mazat soubory (a ukládat screenshoty) ve workspace; `true` = jen čtení. |
| `ENABLE_BROWSER` | Ne | `true` | `true` = aktivní headless Playwright Chromium toolset; `false` = vypnuto. |
| `WORKSPACE_HOST_DIR` | Ne | `.` | Cesta na hostitelském počítači, která se v Dockeru připojí jako `/workspace` (např. `../gql_evolution-personalities-app`). |
| `AGENT_PORT` | Ne | `7932` | Port na hostiteli pro webové AI rozhraní. Pokud je `7932` obsazený jiným kontejnerem, změň např. na `7933`. |

### Příklad `.env` pro Google Gemini + lokální GQL stack v Dockeru

```env
AI_MODEL=gemini-2.5-flash
AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
AI_API_KEY=tvuj-gemini-api-klic

GQL_ENDPOINT=http://host.docker.internal:33008/gql
GQL_TOKEN=eyJhbGciOiJSUzI1NiIs...
SUBGRAPH_NAME=gql_personalities

GITHUB_TOKEN=
GITHUB_MCP_URL=https://api.githubcopilot.com/mcp/
GITHUB_MCP_TOOLSETS=repos,issues,pull_requests
GITHUB_MCP_READONLY=true

WORKSPACE_DIR=.
WORKSPACE_READONLY=false
ENABLE_BROWSER=true
AGENT_PORT=7933
WORKSPACE_HOST_DIR=../gql_evolution-personalities-app
```

### Jak získat `GQL_TOKEN` (JWT)

1. Spusť backendový GraphQL + auth stack (např. ve druhé složce vytvořené přes `git worktree add ../gql_evolution-personalities-app personalities1` příkazem `docker compose up --build`).
2. V prohlížeči otevři **http://localhost:33001** a přihlas se výchozím účtem (`john.newbie@world.com` / `john.newbie@world.com`).
3. V DevTools (`F12`) → **Application / Storage → Cookies → `http://localhost:33001`** zkopíruj hodnotu cookie **`authorization`**.
4. Vlož ji do `.env` jako `GQL_TOKEN=<hodnota>` (bez uvozovek a bez `Bearer `).
   *(Token má standardní platnost 1 hodinu – po vypršení zkopíruj nový a restartuj kontejner příkazem `docker compose up -d --force-recreate`.)*

---

## Spuštění v Dockeru (AI Web Interface)

1. Připrav soubor `.env` podle sekce výše.
2. Sestav a spusť kontejner (součástí imagu je i předinstalovaný Playwright Chromium):
   ```bash
   docker compose up -d --build
   ```
3. Otevři webové AI rozhraní v prohlížeči na **http://localhost:7932** (nebo na portu nastaveném v `AGENT_PORT`, např. `http://localhost:7933`).
4. Logy zkontroluješ příkazem:
   ```bash
   docker logs -f gql-ai-agent
   ```

### Ruční build a běh bez Docker Compose
```bash
docker build -t spl1x/gql-ai-agent:latest .
docker run --rm --shm-size=1g -p 7932:7932 \
  --env-file .env \
  -v /cesta/k/repozitaru-tymu:/workspace \
  spl1x/gql-ai-agent:latest
```

---

## Lokální instalace a spuštění (bez Dockeru)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp .env.example .env
```

### Interaktivní CLI
```bash
python main.py --env-file .env --workspace /cesta/k/repozitaru-tymu
```

### Webové rozhraní (`http://localhost:7932`)
```bash
python main.py --env-file .env --workspace /cesta/k/repozitaru-tymu --web
```

### Volitelné přepínače
- `--instructions cesta/k/instrukcim.md` – vlastní soubor se systémovým promptem
- `--workspace-readonly` – zakáže editaci, vytváření a mazání souborů (i ukládání screenshotů)
- `--disable-browser` – vypne headless Playwright prohlížeč
- `--disable-github-mcp` – vypne GitHub MCP i když je v `.env` nastaven `GITHUB_TOKEN`
- `--disable-gql` – vypne GraphQL toolset (pokud neběží žádný GQL server)
- `--host` / `--port` – adresa a port pro `--web` režim

---

## Testy

```bash
python3 -m unittest discover -s tests -v
# nebo s pytest:
pytest tests/ -v
```
