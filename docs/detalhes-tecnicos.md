# Detalhes técnicos

Complemento do [README](../README.md): fluxo de coleta, banco de dados, detalhes de implementação, segurança e estrutura do projeto.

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
- O painel e a API **não têm autenticação** (ver [Limitações](../README.md#limitações-e-próximos-passos)).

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
