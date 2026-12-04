# Sdílený PydanticAI Agent (větev `AIAgent`)

Samostatná větev obsahující **pouze definice a nástroje sdíleného PydanticAI agenta** (bez DB/Service/GQL kódu konkrétního subgrafu). Díky tomu si může agenta snadno naklonovat a spouštět libovolný tým ve skupině nad vlastním repozitářem i GraphQL subgrafem — lokálně i v Docker kontejneru s webovým AI rozhraním.

## Struktura

```text
.
├── Dockerfile                    # Kontejner s PydanticAI webovým rozhraním (port 7932)
├── docker-compose.yml            # Jednoduché spuštění kontejneru + připojení workspace
├── .dockerignore
├── main.py                       # Vstupní bod (CLI i --web UI)
├── context.py                    # AgentContext a GraphQL executor (HTTP / in-process)
├── instructions.md               # Systémové instrukce agenta
├── toolsets/
│   ├── gql_toolset.py            # Introspekce, obecné GQL dotazy + gql_personalities dotazy
│   ├── github_mcp.py             # Napojení na GitHub MCP server (PydanticAI v1 i v2)
│   └── repo_toolset.py           # Read-only prohlížení a vyhledávání ve zvoleném workspace
├── tests/
│   └── test_agent_toolsets.py    # Unit testy
├── requirements.txt              # Závislosti agenta
└── .env.example                  # Šablona proměnných prostředí
```

## Spuštění v Dockeru (AI Web Interface)

1. Zkopíruj šablonu proměnných a vyplň `AI_MODEL`, `AI_BASE_URL`, `AI_API_KEY` (případně `GITHUB_TOKEN`, `GQL_ENDPOINT`, `WORKSPACE_HOST_DIR`):
   ```bash
   cp .env.example .env
   ```
   > Pokud ti GraphQL server běží na hostitelském počítači, nastav v `.env` `GQL_ENDPOINT=http://host.docker.internal:33008/gql`.

2. Sestav a spusť kontejner:
   ```bash
   docker compose up --build
   ```

3. Otevři webové AI rozhraní v prohlížeči:
   **http://localhost:7932**

### Ruční build a běh bez Docker Compose
```bash
docker build -t shared-ai-agent:latest .
docker run --rm -p 7932:7932 \
  --env-file .env \
  -v /cesta/k/repozitaru-tymu:/workspace:ro \
  shared-ai-agent:latest
```

## Lokální instalace a spuštění (bez Dockeru)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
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
- `--disable-github-mcp` – vypne GitHub MCP i když je v `.env` nastaven `GITHUB_TOKEN`
- `--disable-gql` – vypne GraphQL toolset (pokud neběží žádný GQL server)
- `--host` / `--port` – adresa a port pro `--web` režim

## Připojení GitHub MCP serveru

Stačí v `.env` nastavit `GITHUB_TOKEN` (GitHub Personal Access Token). Agent se automaticky připojí na vzdálený GitHub MCP server (`https://api.githubcopilot.com/mcp/`):
- Výchozí sady nástrojů: `GITHUB_MCP_TOOLSETS=repos,issues,pull_requests`
- Výchozí režim: `GITHUB_MCP_READONLY=true` (bezpečný režim jen pro čtení; pro zápis nastav `false`)

## Testy

```bash
python3 -m unittest discover -s tests -v
# nebo s pytest:
pytest tests/ -v
```
