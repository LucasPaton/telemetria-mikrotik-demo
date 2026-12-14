# Telemetria de frota MikroTik

[![CI](https://github.com/LucasPaton/telemetria-mikrotik-demo/actions/workflows/ci.yml/badge.svg)](https://github.com/LucasPaton/telemetria-mikrotik-demo/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![RouterOS](https://img.shields.io/badge/RouterOS-v7%20REST-293239)

Demo aberta de um sistema de telemetria para frotas de roteadores **MikroTik RouterOS**:
um coletor assíncrono consulta dezenas de roteadores em paralelo, grava as amostras no
PostgreSQL e um painel web mostra status, vazão e sinal LTE em tempo real.

Roda sem hardware: um **simulador** imita a API REST do RouterOS v7 e reproduz os problemas
do mundo real (roteador fora do ar, link instável, reinício, contador de 32 bits dando a volta).
Todos os nomes, IPs e dados são fictícios (faixas de documentação RFC 5737).

![Painel](docs/painel.jpg)

## Sobre

Versão aberta, escrita do zero, de um problema que resolvo no trabalho: monitorar uma frota de roteadores MikroTik com links LTE instáveis sem travar o coletor quando parte da frota cai. Aqui o foco é a engenharia do coletor (concorrência, tempo limite, backoff, watchdog, escrita em lote) e um painel que atualiza sozinho.

## Funcionalidades

- Coleta de CPU, uptime, bytes da interface WAN e sinal LTE (RSRP e SINR) pela API REST do RouterOS v7.
- Vazão (bit/s) calculada a partir dos contadores, tratando volta de contador de 32 e 64 bits e reinício do equipamento.
- Status por roteador: `online`, `offline` (2 falhas seguidas) ou `stale` (sem amostra há mais de 60 s).
- Painel que atualiza sozinho por SSE, com totais da frota e uma linha por roteador.
- API REST com a última amostra de cada roteador e o histórico de um roteador.
- Simulador com 10 roteadores e 5 perfis: `ok`, `flaky`, `down`, `reboots` e `wrap32`.

## Arquitetura

```mermaid
flowchart LR
    subgraph Frota
        R1["rtr-01 a rtr-10<br/>simulador ou RouterOS real"]
    end
    subgraph Coletor["coletor asyncio"]
        T["1 task por roteador<br/>timeout + backoff"]
        W["watchdog"]
        Q[("fila limitada")]
        G["escritor em lote"]
    end
    R1 -- "REST /rest/... HTTP Basic" --> T
    W -. "reinicia task travada ou morta" .-> T
    T --> Q --> G --> DB[("PostgreSQL")]
    DB --> API["FastAPI"]
    API -- "SSE /api/stream" --> UI["Painel web"]
```

| Componente | Arquivo | Papel |
|---|---|---|
| Cliente RouterOS | `telemetria/routeros.py` | Lê `system/resource`, contadores da interface WAN e `interface/lte/monitor` |
| Coletor | `telemetria/collector.py` | Uma task por roteador, timeout, backoff exponencial com jitter, watchdog, escritor em lote |
| Banco | `telemetria/db.py` | SQLAlchemy Core: PostgreSQL no compose, SQLite em dev e testes |
| API + painel | `telemetria/api.py`, `telemetria/static/index.html` | REST, SSE e um painel em HTML/JS puro |
| Simulador | `telemetria/simulator.py` | API REST RouterOS falsa com 10 roteadores e perfis de falha |

No compose, os serviços Python (`simulator`, `collector`, `api`) usam a mesma imagem; só o comando muda. O coletor e a API esperam o `pg_isready` do PostgreSQL passar (`depends_on: condition: service_healthy`).

## Fluxo de coleta

```mermaid
sequenceDiagram
    participant Task as task do roteador
    participant RTR as RouterOS REST
    participant Fila as asyncio.Queue
    participant Esc as escritor
    participant PG as PostgreSQL
    participant API as FastAPI
    participant UI as painel
    loop a cada POLL_INTERVAL ou backoff
        Task->>RTR: GET /rest/system/resource
        Task->>RTR: GET /rest/interface?name=lte1
        Task->>RTR: POST /rest/interface/lte/monitor once
        alt resposta dentro do timeout
            RTR-->>Task: uptime, cpu-load, rx-byte, tx-byte, rsrp, sinr
            Task->>Task: delta dos contadores dividido pelo tempo monotonico
            Task->>Fila: amostra online
        else timeout ou erro
            Task->>Fila: amostra offline a partir da 2a falha
            Task->>Task: espera backoff com jitter
        end
    end
    Esc->>Fila: junta ate 500 amostras
    Esc->>PG: INSERT em lote numa transacao
    loop a cada SSE_INTERVAL
        API->>PG: ultima amostra de cada roteador
        API-->>UI: evento data com a frota em JSON
    end
```

As três chamadas ao roteador ficam dentro de um único `asyncio.timeout(POLL_TIMEOUT)`: se qualquer uma travar, a coleta inteira conta como falha.

## Banco de dados (PostgreSQL)

Uma tabela de séries temporais, definida em SQLAlchemy Core (`telemetria/db.py`) e criada com `metadata.create_all` na subida do coletor e da API. No PostgreSQL ela vira:

```sql
CREATE TABLE samples (
    id       BIGSERIAL NOT NULL PRIMARY KEY,
    router   VARCHAR(64) NOT NULL,
    ts       FLOAT NOT NULL,          -- epoch em segundos (double precision)
    online   BOOLEAN NOT NULL,
    cpu      INTEGER,
    uptime_s INTEGER,
    rx_bps   FLOAT,
    tx_bps   FLOAT,
    rsrp     FLOAT,
    sinr     FLOAT,
    error    VARCHAR(200)
);
CREATE INDEX ix_samples_router_id ON samples (router, id);
```

```mermaid
erDiagram
    SAMPLES {
        bigserial id PK
        varchar router "indice router, id"
        float ts "epoch em segundos"
        boolean online
        int cpu
        int uptime_s
        float rx_bps
        float tx_bps
        float rsrp
        float sinr
        varchar error
    }
```

- **Uma linha por coleta**, inclusive as que falharam (`online = false`, métricas nulas, `error` com a exceção truncada em 200 caracteres). Assim o histórico mostra os buracos.
- **`id` como ordem de chegada**: `BIGSERIAL` cresce na ordem de gravação e serve para achar a amostra mais recente sem comparar `ts`. No SQLite, o mesmo tipo vira `INTEGER` (`with_variant`), que é o que o SQLite exige para autoincremento.
- **Índice composto `(router, id)`**: atende as duas consultas da API, que sempre filtram ou agrupam por roteador e ordenam por `id`.
- **Inserção em lote**: `db.insert` normaliza todas as linhas para as mesmas chaves (amostra offline tem menos campos) e manda um `executemany` dentro de `engine.begin()`, ou seja, uma transação por lote.
- **`pool_pre_ping=True`** no engine: conexão morta no pool (banco reiniciado) é descartada antes de ser usada.

Consultas que alimentam o painel e a API (SQL gerado para PostgreSQL):

```sql
-- /api/routers e /api/stream: última amostra de cada roteador
SELECT * FROM samples
WHERE id IN (SELECT max(id) FROM samples GROUP BY router)
ORDER BY router;

-- /api/routers/{name}/history?minutes=15
SELECT * FROM samples
WHERE router = %(router)s AND ts >= %(since)s
ORDER BY id;
```

Os parâmetros vão como bind (`%(router)s`), nunca concatenados. O status (`online`, `offline`, `stale`) não é guardado: a API calcula na leitura comparando `ts` com o relógio.

## Detalhes de implementação

- **Backoff com jitter** numa linha: `min(cap, base * 2 ** (failures - 1)) * (0.5 + rand() / 2)`, ou seja, 1 s, 2 s, 4 s... até 30 s, multiplicado por 0,5 a 1. A função de aleatoriedade é parâmetro, então o teste fixa o valor.
- **Vazão a partir de contadores**, com volta e reinício tratados:

```python
def counter_delta(prev: int, cur: int) -> int:
    if cur >= prev:
        return cur - prev
    modulus = 2**32 if prev < 2**32 else 2**64
    return cur + modulus - prev


# em poll_once: uptime menor que o anterior = reiniciou, não calcula taxa
if st.prev and reading.uptime_s >= st.prev.uptime_s and now > st.prev_mono:
    dt = now - st.prev_mono
    rx_bps = counter_delta(st.prev.rx_bytes, reading.rx_bytes) * 8 / dt
```

  O intervalo usa `time.monotonic` (não sofre com ajuste de relógio); o `ts` gravado usa `time.time`.
- **Watchdog**: cada task grava `last_beat` antes e depois de cada coleta. A cada 5 s, `check()` cancela e recria a task que morreu por exceção ou ficou calada por mais de `2 * (timeout + max(interval, backoff_cap))`, o maior intervalo legítimo com folga.
- **Escritor único**: só ele fala com o banco, via `asyncio.to_thread(db.insert, ...)` para não bloquear o event loop. Se o `INSERT` falhar, segura o mesmo lote e tenta de novo a cada 2 s. A fila tem `maxsize=10_000`; cheia, a amostra nova é descartada com aviso no log.
- **Parsing do RouterOS**: o REST devolve tudo como string. Uptime no formato `1w2d3h4m5s` vira segundos por regex, e sinais como `-95dBm` viram número com `-?\d+(?:\.\d+)?`.
- **Injeção da coleta**: o `Collector` recebe a função `fetch` e o `sink` por parâmetro. Os testes passam coletas falsas e um relógio controlado, sem rede nem banco.
- **SSE**: `StreamingResponse` com `text/event-stream`, `Cache-Control: no-cache` e `X-Accel-Buffering: no` (para proxy não segurar o fluxo). A consulta ao banco roda em thread e o laço para quando o navegador desconecta.

## Segurança

- **TLS verificado por padrão** no cliente do RouterOS (`ROUTEROS_VERIFY_TLS=1`); desligar é opção explícita para certificado autoassinado.
- **Credenciais por variável de ambiente** (`ROUTEROS_USER`, `ROUTEROS_PASSWORD`, `DATABASE_URL`); `routers.example.json` não tem senha.
- O coletor só faz leitura (o `POST` em `lte/monitor` com `once` é uma consulta), então um **usuário só-leitura** no RouterOS basta.
- O simulador compara usuário e senha com `secrets.compare_digest` (tempo constante) e responde 401 como o RouterOS.
- A imagem roda como usuário sem privilégio (`USER app`).
- No compose, o PostgreSQL usa `trust` **sem porta publicada**: só os containers da rede interna alcançam o banco. É aceitável para demo local, não para produção.
- O painel e a API **não têm autenticação** (ver Limitações).

## Stack

| Camada | Tecnologia |
|---|---|
| Coletor | Python 3.12, asyncio, httpx |
| Banco | SQLAlchemy Core: PostgreSQL 16 com psycopg 3 (compose) ou SQLite (dev e testes) |
| API e painel | FastAPI, Server-Sent Events, HTML e JS sem build |
| Simulador | FastAPI imitando a API REST do RouterOS v7 |
| Entrega | Docker Compose e GitHub Actions (ruff, pytest, build da imagem) |

## Como rodar

### Com Docker

```bash
docker compose up --build
```

- Painel: <http://localhost:8000>
- API: <http://localhost:8000/api/routers> e <http://localhost:8000/docs>
- Simulador: <http://localhost:8081/docs>

### Sem Docker (SQLite)

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

uvicorn telemetria.simulator:app --port 8081                   # terminal 1
python -m telemetria.collector                                 # terminal 2
uvicorn telemetria.api:create_app --factory --port 8000        # terminal 3
```

Para usar um PostgreSQL local sem Docker: `pip install -e ".[postgres]"` e
`DATABASE_URL=postgresql+psycopg://usuario:senha@localhost:5432/telemetria` no coletor e na API.

### Configuração (variáveis de ambiente)

| Variável | Padrão | Uso |
|---|---|---|
| `DATABASE_URL` | `sqlite:///telemetria.db` | URL SQLAlchemy (`postgresql+psycopg://...` no compose) |
| `SIMULATOR_URL` / `SIM_ROUTERS` | `http://127.0.0.1:8081` / `10` | Frota gerada a partir do simulador |
| `ROUTERS_FILE` | – | JSON com roteadores reais (ver `routers.example.json`); tem prioridade sobre o simulador |
| `ROUTEROS_USER` / `ROUTEROS_PASSWORD` | `admin` / `demo` | Credenciais da API REST |
| `ROUTEROS_VERIFY_TLS` | `1` | `0` para aceitar certificado autoassinado do roteador |
| `POLL_INTERVAL` / `POLL_TIMEOUT` | `5` / `3` | Segundos entre coletas e limite de cada coleta |
| `STALE_AFTER` / `SSE_INTERVAL` | `60` / `2` | Quando a API considera um roteador "sem dados" e a cadência do SSE |

Para hardware real, habilite o serviço `www-ssl` no RouterOS v7, crie um usuário só-leitura
e aponte `ROUTERS_FILE` para a lista de equipamentos. Cada item aceita `wan` (padrão `lte1`);
o sinal LTE só é lido quando a interface começa com `lte`.

## Testes

```bash
pytest -q                                   # 16 testes
ruff check . && ruff format --check .
```

- **Unitários** (`tests/test_collector.py`): delta de contador normal e com volta de 32 e 64 bits, taxa entre duas leituras, reinício sem taxa falsa, crescimento e teto do backoff, faixa do jitter, offline só depois do limite de falhas, reset das falhas após sucesso, coleta concorrente e watchdog reiniciando task travada e task morta.
- **Integração** (`tests/test_integration.py`): parsing de uptime e números, 401 com senha errada, e um ponta a ponta em que o coletor fala com o simulador via `httpx.ASGITransport` (sem rede), grava num SQLite temporário e a API devolve `rtr-01` online com vazão e RSRP, e `rtr-09` (perfil `down`) offline.
- O CI roda ruff, pytest, `docker compose config` e `docker build`. Os testes usam SQLite; o caminho do PostgreSQL é exercido pelo compose.

## Estrutura do projeto

```
telemetria/
├── routeros.py         # cliente REST do RouterOS v7 e parsing
├── collector.py        # tasks, backoff, watchdog, fila e escritor em lote
├── db.py               # tabela samples, índice e consultas (SQLAlchemy Core)
├── api.py              # FastAPI: /api/routers, /history, /api/stream, /healthz
├── simulator.py        # RouterOS falso com perfis de falha
└── static/index.html   # painel (HTML + JS, EventSource)
tests/                  # unitários e ponta a ponta
docker-compose.yml      # db, simulator, collector, api
Dockerfile              # imagem única para os três serviços Python
```

## Decisões técnicas

- **Uma task asyncio por roteador** em vez de um laço sequencial: um roteador lento ou fora do
  ar não atrasa os outros. Custo: estado por roteador e um watchdog para cuidar das tasks.
- **Backoff exponencial com jitter** e **offline só após 2 falhas**: roteador caído não é
  martelado, as tentativas da frota não sincronizam e uma perda pontual não pisca no painel.
  Custo: uma queda real leva até um ciclo a mais para aparecer.
- **Watchdog** além do timeout: cobre o que o `asyncio.timeout` não cobre (um bug fora do `try`,
  um `await` que nunca volta). Custo: um prazo de "travada" que precisa acompanhar
  `POLL_TIMEOUT` e o teto do backoff (por isso é calculado a partir deles).
- **Escritor único em lote com fila limitada** em vez de cada task gravar: menos conexões e
  transações, e banco fora não derruba a coleta. Custo: com o banco fora por muito tempo, a
  fila enche e amostras novas são descartadas.
- **API REST do RouterOS em vez da API binária (porta 8728)**: é JSON sobre HTTPS, padrão no
  v7, e o mesmo cliente serve para o simulador e para hardware real. Custo: três requisições
  HTTP por coleta e só funciona no v7.
- **SSE em vez de WebSocket**: o fluxo é só servidor → navegador, SSE reconecta sozinho e não
  precisa de biblioteca. Custo: cada cliente conectado gera uma consulta a cada 2 s.
- **SQLAlchemy Core** (sem ORM) para o mesmo código rodar em PostgreSQL e SQLite. Custo: fica
  de fora o que é específico do PostgreSQL (`DISTINCT ON`, `timestamptz`, particionamento).

## Limitações conhecidas

- **"Última amostra" fica mais cara com o tempo**: `max(id) ... GROUP BY router` percorre a
  tabela (ou o índice inteiro) a cada evento SSE. Com muitos dados, uma tabela `latest` atualizada
  por upsert, ou `DISTINCT ON (router) ... ORDER BY router, id DESC`, resolveria.
- A API lê o banco a cada 2 s por cliente SSE; com muitos clientes, um `LISTEN/NOTIFY`
  do PostgreSQL ou um cache em memória seria melhor.
- Sem retenção/agregação de dados antigos (TimescaleDB ou um job de limpeza resolveriam).
- `ts` é `double precision` com epoch, não `timestamptz`: funciona igual no SQLite, mas consultas
  por data no PostgreSQL precisam de `to_timestamp(ts)`. A consulta de histórico filtra `ts` sem
  índice próprio, depois de filtrar por `router`.
- O endpoint `/api/routers/{name}/history` existe, mas o painel ainda não o usa (só o SSE).
- Painel e API sem autenticação: é uma demo local.

## Autor

Lucas Paton · [LinkedIn](https://www.linkedin.com/in/lucas-paton-120620268) · [GitHub](https://github.com/LucasPaton)
