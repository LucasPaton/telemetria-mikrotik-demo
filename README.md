<p align="center"><img src="docs/banner.svg" width="100%" alt="Telemetria MikroTik: coletor assíncrono e painel ao vivo para roteadores RouterOS"></p>

<p align="center">
  <a href="https://github.com/LucasPaton/telemetria-mikrotik-demo/actions/workflows/ci.yml"><img src="https://github.com/LucasPaton/telemetria-mikrotik-demo/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Python_3.12-0F1419?style=flat-square&logo=python&logoColor=58A6FF" alt="Python 3.12">
  <img src="https://img.shields.io/badge/FastAPI_·_SSE-0F1419?style=flat-square&logo=fastapi&logoColor=58A6FF" alt="FastAPI e SSE">
  <img src="https://img.shields.io/badge/PostgreSQL_16-0F1419?style=flat-square&logo=postgresql&logoColor=58A6FF" alt="PostgreSQL 16">
  <img src="https://img.shields.io/badge/RouterOS_v7_REST-0F1419?style=flat-square&logo=mikrotik&logoColor=58A6FF" alt="RouterOS v7 REST">
</p>

**Monitorar uma frota de roteadores com links LTE instáveis sem que a queda de um trave a coleta dos outros.**
Um coletor assíncrono consulta os roteadores em paralelo, grava as amostras no PostgreSQL e um painel web mostra status, vazão e sinal LTE em tempo real.
Roda sem hardware (`docker compose up --build`): um simulador imita a API REST do RouterOS v7, com falhas reais de campo.

**[Arquitetura](#arquitetura) · [Como rodar](#como-rodar) · [Detalhes técnicos](docs/detalhes-tecnicos.md)**

![Painel ao vivo com 10 roteadores simulados: totais da frota, vazão, sparkline, sinal LTE e uptime](docs/painel.png)

## Visão geral

Versão aberta, escrita do zero e com dados fictícios, de um tipo de problema comum em redes: acompanhar muitos roteadores MikroTik com links LTE que caem e voltam. Aqui o foco é a engenharia do coletor (concorrência, tempo limite, backoff, watchdog, escrita em lote) e um painel que atualiza sozinho. Todos os nomes, IPs e dados são fictícios (faixas de documentação RFC 5737).

- Coleta de CPU, uptime, bytes da interface WAN e sinal LTE (RSRP e SINR) pela API REST do RouterOS v7.
- Vazão (bit/s) calculada a partir dos contadores, tratando volta de contador de 32 e 64 bits e reinício do equipamento.
- Status por roteador: `online`, `offline` (2 falhas seguidas) ou `stale` (sem amostra há mais de 60 s).
- Painel que atualiza sozinho por SSE, com totais da frota e uma linha por roteador.
- API REST com a última amostra de cada roteador e o histórico de um roteador.
- Simulador com 10 roteadores e 5 perfis: `ok`, `flaky`, `down`, `reboots` e `wrap32`.

## O que o projeto demonstra

- **Concorrência com asyncio**: uma task por roteador, tempo limite por coleta, backoff exponencial com jitter e watchdog que reinicia task travada.
- **Contadores de rede tratados direito**: vazão calculada com volta de contador de 32/64 bits e reinício do equipamento.
- **Escrita em lote** com fila limitada e um escritor único, sem derrubar a coleta quando o banco cai.
- **Tempo real sem biblioteca**: Server-Sent Events do FastAPI para um painel em HTML e JS puro.
- **Testável sem rede**: coleta e relógio injetados; teste ponta a ponta com o simulador via `httpx.ASGITransport`.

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

### Stack

| Camada | Tecnologia |
|---|---|
| Coletor | Python 3.12, asyncio, httpx |
| Banco | SQLAlchemy Core: PostgreSQL 16 com psycopg 3 (compose) ou SQLite (dev e testes) |
| API e painel | FastAPI, Server-Sent Events, HTML e JS sem build |
| Simulador | FastAPI imitando a API REST do RouterOS v7 |
| Entrega | Docker Compose e GitHub Actions (ruff, pytest, build da imagem) |

Fluxo de coleta, modelo do banco, consultas, detalhes de implementação e segurança: [docs/detalhes-tecnicos.md](docs/detalhes-tecnicos.md).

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

## Testes e CI

```bash
pytest -q                                   # 16 testes
ruff check . && ruff format --check .
```

- **Unitários** (`tests/test_collector.py`): delta de contador normal e com volta de 32 e 64 bits, taxa entre duas leituras, reinício sem taxa falsa, crescimento e teto do backoff, faixa do jitter, offline só depois do limite de falhas, reset das falhas após sucesso, coleta concorrente e watchdog reiniciando task travada e task morta.
- **Integração** (`tests/test_integration.py`): parsing de uptime e números, 401 com senha errada, e um ponta a ponta em que o coletor fala com o simulador via `httpx.ASGITransport` (sem rede), grava num SQLite temporário e a API devolve `rtr-01` online com vazão e RSRP, e `rtr-09` (perfil `down`) offline.
- O CI roda ruff, pytest, `docker compose config` e `docker build`. Os testes usam SQLite; o caminho do PostgreSQL é exercido pelo compose.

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

## Limitações e próximos passos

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
