# Sdílený PydanticAI Agent (větev `AIAgent`)

Samostatná větev obsahující **pouze definice a nástroje sdíleného PydanticAI agenta** (bez DB/Service/GQL kódu konkrétního subgrafu). Díky tomu si může agenta snadno naklonovat a spouštět libovolný tým ve skupině nad vlastním repozitářem i GraphQL subgrafem.

## Struktura

```text
.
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

## Instalace

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Vyplň v `.env` alespoň `AI_MODEL`, `AI_BASE_URL` a `AI_API_KEY`.

## Spuštění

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
