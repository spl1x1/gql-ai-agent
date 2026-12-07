# Sdílený PydanticAI Agent (větev `AIAgent`)

Samostatná větev obsahující **pouze definice a nástroje sdíleného PydanticAI agenta** (bez DB/Service/GQL kódu konkrétního subgrafu). Díky tomu si může agenta snadno naklonovat a spouštět libovolný tým ve skupině nad vlastním repozitářem i libovolným GraphQL subgrafem postaveným na **`hrbolek/gql_evolution`** — lokálně i v Docker kontejneru (`spl1x/gql-ai-agent`) s webovým AI rozhraním, editací souborů, spouštěním terminálových příkazů (`pytest`, `git`, `pip`), strukturovaným plánováním úkolů, perzistentní dlouhodobou pamětí (SQLite + FTS5), volitelným řízením Docker kontejnerů a headless prohlížečem **Playwright Chromium**.

## Struktura

```text
.
├── Dockerfile                    # Kontejner s PydanticAI Web UI (port 7932), Docker CLI/Compose a Playwright Chromium
├── docker-compose.yml            # Jednoduché spuštění kontejneru + připojení workspace, memory volume a Docker socketu
├── DOCKERHUB.md                  # Poznámky a dokumentace proměnných pro Docker Hub
├── .dockerignore
├── .github/workflows/
│   └── docker-ai-agent.yml       # Automatický build, push na spl1x/gql-ai-agent a sync DOCKERHUB.md
├── main.py                       # Vstupní bod (CLI i --web UI)
├── context.py                    # AgentContext, autodetekce subgrafu a GraphQL executor (HTTP + auto-auth / in-process)
├── instructions.md               # Systémové instrukce agenta pro hrbolek/gql_evolution projekty
├── toolsets/
│   ├── repo_toolset.py           # Čtení, vyhledávání (substring + regex grep), vytváření, editace a mazání souborů ve workspace
│   ├── shell_toolset.py          # Spouštění terminálových příkazů ve workspace (pytest, git, pip, server)
│   ├── task_toolset.py           # Strukturované plánování víceúrovňových úkolů (uloženo v .agent_plan.json)
│   ├── browser_toolset.py        # Headless Playwright Chromium (otevření stránky, HTML, kontrola chyb, interakce, screenshot)
│   ├── gql_auth.py               # Automatické lazy získání & RAM cache + obnova JWT tokenu (z .env nebo docker-compose.yml)
│   ├── gql_toolset.py            # Obecný schema-driven GQL toolset pro jakýkoli hrbolek/gql_evolution subgraf
│   ├── memory_toolset.py         # Perzistentní dlouhodobá paměť (SQLite + FTS5, izolace podle subgrafu)
│   ├── docker_toolset.py         # Volitelná správa Docker/Compose kontejnerů přes Docker socket (ENABLE_DOCKER_ACCESS)
│   └── github_mcp.py             # Napojení na GitHub MCP server (PydanticAI v1 i v2)
├── tests/
│   └── test_agent_toolsets.py    # Unit testy
├── requirements.txt              # Závislosti agenta
└── .env.example                  # Šablona proměnných prostředí
```

## Obecný GraphQL toolset (`hrbolek/gql_evolution`)

`toolsets/gql_toolset.py` neobsahuje žádné natvrdo zakódované doménové modely. Místo toho se dynamicky přizpůsobuje připojenému GraphQL subgrafu podle konvencí `hrbolek/gql_evolution` (`strawberry.federation.Schema`, `*Page`, `*ById`, `*Insert`, `*Update`, `*Delete`, `InputFilter`, error uniony, `lastchange`):

- `list_graphql_operations` – introspekce `__schema`, výpis Query/Mutation operací a automatické seskupení CRUD entit (`*Page`, `*ById`, `*Insert`, `*Update`, `*Delete`),
- `get_subgraph_sdl` – stažení kompletního Apollo Federation SDL přes `_service { sdl }` včetně `@relation` direktiv,
- `describe_graphql_type` – detailní popis libovolného Object, Interface, InputObject, Union nebo Enum typu,
- `query_entity_page` – dynamické dotazování libovolného `*Page` resolveru (automaticky detekuje `skip`, `limit`, `where`, `orderby` a skalární pole entity),
- `get_entity_by_id` – dynamické načtení záznamu přes libovolný `*ById` resolver,
- `execute_graphql_query` – spuštění libovolného vlastního dotazu nebo mutace.

## Automatické získávání a obnova JWT tokenu (`GQL_AUTO_AUTH`)

`toolsets/gql_auth.py` (`GQLTokenManager`) řeší autorizaci proti `hrbolek/gql_evolution` bez nutnosti ručně kopírovat cookie `authorization` každou hodinu:

- Při `GQL_AUTO_AUTH=true` (výchozí) a prázdném `GQL_TOKEN` se token získá **lazy** až při prvním GQL požadavku.
- Přihlašovací údaje a URL auth služby (`:33001`) se určí v pořadí: explicitní `.env` (`GQL_AUTH_URL`, `GQL_AUTH_USERNAME`, `GQL_AUTH_PASSWORD`) → automatické vyčtení z `docker-compose.yml` ve `/workspace` (`ADMIN_DEFAULT_EMAIL`, `ADMIN_DEFAULT_PASSWORD`, `DEMOUSER`, mapování portů `frontend`) → výchozí dev účet `gql_evolution`.
- Přihlášení probíhá primárně rychle přes HTTP (`aiohttp`), s volitelným fallbackem přes headless Playwright Chromium.
- Token se ukládá pouze do **RAM paměti procesu** (nikoli do SQLite paměti ani do LLM promptu) a při vypršení (`exp`) nebo odpovědi `401`/`Unauthorized` se automaticky obnoví a dotaz zopakuje.

## Perzistentní dlouhodobá paměť (SQLite + FTS5)

`toolsets/memory_toolset.py` ukládá dlouhodobé poznatky agenta (konvence projektu, rozhodnutí, odhalené vazby ve schématu, preference) do lokální SQLite databáze (`memory.db`) s full-text vyhledáváním FTS5 a automatickým oddělením podle `SUBGRAPH_NAME` (`subgraph:<name>` + `global`):

- `memory_remember` – uloží nebo aktualizuje (upsert podle `key`) poznatek; automaticky blokuje ukládání tajných údajů (JWT, API klíče, GitHub tokeny, privátní klíče),
- `memory_recall` – full-textové vyhledávání nad uloženou pamětí,
- `memory_list` – přehled připnutých i nedávných záznamů,
- `memory_forget` – smazání zastaralého záznamu podle ID nebo klíče.

Připnuté (`pinned=True`) a nejnovější záznamy se automaticky vkládají do kontextu agenta přes dynamické `@agent.instructions` (limit řídí `MEMORY_PROMPT_MAX_CHARS`). V Docker Compose je databáze uložena v perzistentním volume `agent_memory:/data/memory`, takže přežije restart i rebuild kontejneru a nezanáší `/workspace`.

## Správa Docker kontejnerů (`ENABLE_DOCKER_ACCESS`)

Volitelný `toolsets/docker_toolset.py` (z bezpečnostních důvodů výchozí `ENABLE_DOCKER_ACCESS=false`) dává agentovi přístup k Docker socketu (`/var/run/docker.sock`) pomocí vestavěného Docker CLI a Docker Compose v2:

- `docker_list_containers` – výpis kontejnerů včetně `compose_project` a `compose_service`,
- `docker_container_logs` – čtení posledních logů kontejneru,
- `docker_start_container` / `docker_stop_container` / `docker_restart_container` – řízení jednotlivých kontejnerů (s ochranou proti zastavení/restartu samotného kontejneru `gql-ai-agent`),
- `docker_compose_ps` / `docker_compose_restart` / `docker_compose_rebuild` – kontrola, restart a znovusestavení (`up -d --build --force-recreate` / `build --no-cache`) služeb připojeného projektu.

> **Bezpečnostní upozornění:** Připojení `/var/run/docker.sock` poskytuje vysoká oprávnění nad hostitelským Docker daemonem. Nastav `ENABLE_DOCKER_ACCESS=true` pouze v důvěryhodném lokálním vývojovém prostředí; na Linuxu případně nastav `DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)`.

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
| `GQL_TOKEN` | Ne | *(prázdné)* | Volitelný statický JWT token pro autorizaci proti GraphQL serveru (**bez** prefixu `Bearer `). Když zůstane prázdný a `GQL_AUTO_AUTH=true`, získá se automaticky. |
| `GQL_AUTO_AUTH` | Ne | `true` | `true` = agent si JWT token sám lazy získá a uloží v RAM (s automatickou obnovou při expiraci / `401`); `false` = používá se jen statický `GQL_TOKEN`. |
| `GQL_AUTH_URL` | Ne | *(autodetekce)* | Volitelná URL auth/frontend služby (např. `http://host.docker.internal:33001`). Prázdné = odvodí se z `docker-compose.yml` nebo `GQL_ENDPOINT` (port `33001`). |
| `GQL_AUTH_USERNAME` | Ne | *(autodetekce)* | Volitelný e-mail/uživatel pro auto-login. Prázdné = vyčte se z `docker-compose.yml` (`ADMIN_DEFAULT_EMAIL` / `DEMOUSER`) nebo výchozí `john.newbie@world.com`. |
| `GQL_AUTH_PASSWORD` | Ne | *(autodetekce)* | Volitelné heslo pro auto-login. Prázdné = vyčte se z `docker-compose.yml` (`ADMIN_DEFAULT_PASSWORD`) nebo výchozí dev heslo. |
| `SUBGRAPH_NAME` | Ne | *(autodetekce)* | Volitelný název cílového subgrafu. Když zůstane prázdný, zjistí se automaticky z `pyproject.toml`, názvu složky workspace, nebo použije výchozí `gql_evolution`. |
| `PROJECT_REPO_URL` | Ne | *(prázdné)* | Volitelný odkaz na Git repozitář cílového projektu (např. `https://github.com/org/muj-gql-projekt.git`). Předává se agentovi do běhového kontextu (včetně `owner/repo` pro GitHub MCP). |
| `GITHUB_TOKEN` | Ne | *(prázdné)* | GitHub Personal Access Token. Při vyplnění se automaticky aktivuje GitHub MCP server; prázdné = MCP vypnuto. |
| `GITHUB_MCP_URL` | Ne | `https://api.githubcopilot.com/mcp/` | URL vzdáleného GitHub MCP serveru. |
| `GITHUB_MCP_TOOLSETS` | Ne | `repos,issues,pull_requests` | Čárkou oddělený seznam povolených MCP sad nástrojů. |
| `GITHUB_MCP_READONLY` | Ne | `true` | `true` = bezpečný read-only režim pro GitHub MCP; `false` = povolí i zápisové nástroje. |
| `WORKSPACE_DIR` | Ne | `.` | Cesta k pracovnímu repozitáři při lokálním běhu bez Dockeru (v Dockeru se vždy mapuje na `/workspace`). |
| `WORKSPACE_READONLY` | Ne | `false` | `false` = povoluje agentovi vytvářet, editovat a mazat soubory (a ukládat screenshoty) ve workspace; `true` = jen čtení. |
| `ENABLE_MEMORY` | Ne | `true` | `true` = zapnutá perzistentní SQLite dlouhodobá paměť; `false` = vypnuto. |
| `MEMORY_DIR` | Ne | `.agent_memory` | Adresář pro `memory.db` při lokálním běhu (v Dockeru se mapuje na `/data/memory`). |
| `MEMORY_READONLY` | Ne | `false` | `true` = agent může paměť pouze číst a vyhledávat, bez zápisu/mazání. |
| `MEMORY_PROMPT_MAX_CHARS` | Ne | `3000` | Maximální délka souhrnu paměti automaticky vkládaného do instrukcí agenta (`0` = vypnout auto-injekci). |
| `ENABLE_DOCKER_ACCESS` | Ne | `false` | `true` = povolí agentovi nástroje pro spouštění, restart a rebuild Docker/Compose kontejnerů přes Docker socket. |
| `DOCKER_COMPOSE_PROJECT` | Ne | *(prázdné)* | Volitelný výchozí název Docker Compose projektu (`-p`) pro `docker_compose_*` nástroje. |
| `DOCKER_GID` | Ne | `0` | *(Docker Compose)* GID skupiny `/var/run/docker.sock` na hostiteli (`0` na macOS Docker Desktop; na Linuxu `stat -c '%g' /var/run/docker.sock`). |
| `ENABLE_BROWSER` | Ne | `true` | `true` = aktivní headless Playwright Chromium toolset; `false` = vypnuto. |
| `WORKSPACE_HOST_DIR` | Ne | `.` | Cesta na hostitelském počítači, která se v Dockeru připojí jako `/workspace` (např. `../muj-gql-projekt`). |
| `AGENT_PORT` | Ne | `7932` | Port na hostiteli pro webové AI rozhraní. Pokud je `7932` obsazený jiným kontejnerem, změň např. na `7933`. |

### Příklad `.env` pro Google Gemini + lokální `gql_evolution` stack v Dockeru

```env
AI_MODEL=gemini-2.5-flash
AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
AI_API_KEY=tvuj-gemini-api-klic

GQL_ENDPOINT=http://host.docker.internal:33008/gql
GQL_TOKEN=
GQL_AUTO_AUTH=true
GQL_AUTH_URL=
GQL_AUTH_USERNAME=
GQL_AUTH_PASSWORD=
SUBGRAPH_NAME=
PROJECT_REPO_URL=https://github.com/org/muj-gql-projekt.git

GITHUB_TOKEN=
GITHUB_MCP_URL=https://api.githubcopilot.com/mcp/
GITHUB_MCP_TOOLSETS=repos,issues,pull_requests
GITHUB_MCP_READONLY=true

WORKSPACE_DIR=.
WORKSPACE_READONLY=false
ENABLE_MEMORY=true
MEMORY_DIR=.agent_memory
MEMORY_READONLY=false
MEMORY_PROMPT_MAX_CHARS=3000
ENABLE_DOCKER_ACCESS=false
DOCKER_COMPOSE_PROJECT=
DOCKER_GID=0
ENABLE_BROWSER=true
AGENT_PORT=7933
WORKSPACE_HOST_DIR=../muj-gql-projekt
```

### Ruční získání `GQL_TOKEN` (volitelné — pokud nechceš použít `GQL_AUTO_AUTH=true`)

1. Spusť backendový `gql_evolution` GraphQL + auth stack (např. ve druhé složce přes `docker compose up --build`).
2. V prohlížeči otevři **http://localhost:33001** a přihlas se výchozím účtem (`john.newbie@world.com` / `john.newbie@world.com`).
3. V DevTools (`F12`) → **Application / Storage → Cookies → `http://localhost:33001`** zkopíruj hodnotu cookie **`authorization`**.
4. Vlož ji do `.env` jako `GQL_TOKEN=<hodnota>` (bez uvozovek a bez `Bearer `).
   *(Token má standardní platnost 1 hodinu – s `GQL_AUTO_AUTH=true` se po vypršení obnoví automaticky.)*

---

## Spuštění v Dockeru (AI Web Interface)

1. Připrav soubor `.env` podle sekce výše.
2. Sestav a spusť kontejner (součástí imagu je i předinstalovaný Playwright Chromium a Docker CLI):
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
  --group-add 0 \
  -v /cesta/k/repozitaru-tymu:/workspace \
  -v gql-ai-agent-memory:/data/memory \
  -v /var/run/docker.sock:/var/run/docker.sock \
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
- `--project-repo-url URL` – odkaz na Git repozitář cílového projektu (přepíše `PROJECT_REPO_URL`)
- `--instructions cesta/k/instrukcim.md` – vlastní soubor se systémovým promptem
- `--workspace-readonly` – zakáže editaci, vytváření a mazání souborů (i ukládání screenshotů)
- `--memory-dir cesta/ke/slozce` – vlastní adresář pro SQLite soubor `memory.db`
- `--memory-readonly` – zakáže ukládání a mazání v perzistentní paměti (jen čtení)
- `--disable-memory` – vypne perzistentní dlouhodobou paměť
- `--enable-docker-access` / `--disable-docker-access` – zapne nebo vypne nástroje pro správu Docker kontejnerů
- `--gql-auto-auth` / `--disable-gql-auto-auth` – zapne nebo vypne automatické získávání a obnovu GQL JWT tokenu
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
