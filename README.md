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

## Arquitetura

```mermaid
flowchart LR
    subgraph Frota
        R1[rtr-01 … rtr-10<br/>simulador ou RouterOS real]
    end
    subgraph Coletor["coletor (asyncio)"]
        T[1 task por roteador<br/>timeout + backoff]
        W[watchdog]
        Q[(fila)]
        G[escritor em lote]
    end
    R1 -- "REST /rest/... (HTTP Basic)" --> T
    W -. "reinicia task travada ou morta" .-> T
    T --> Q --> G --> DB[(PostgreSQL)]
    DB --> API[FastAPI]
    API -- "SSE /api/stream" --> UI[Painel web]
```

| Componente | Arquivo | Papel |
|---|---|---|
| Cliente RouterOS | `telemetria/routeros.py` | Lê `system/resource`, contadores da interface WAN e `interface/lte/monitor` |
| Coletor | `telemetria/collector.py` | Uma task por roteador, timeout, backoff exponencial com jitter, watchdog, escritor em lote |
| Banco | `telemetria/db.py` | SQLAlchemy Core: PostgreSQL no compose, SQLite em dev e testes |
| API + painel | `telemetria/api.py`, `telemetria/static/index.html` | REST, SSE e um painel em HTML/JS puro |
| Simulador | `telemetria/simulator.py` | API REST RouterOS falsa com 10 roteadores e perfis de falha |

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

### Testes e lint

```bash
pytest -q
ruff check . && ruff format --check .
```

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
e aponte `ROUTERS_FILE` para a lista de equipamentos.

## Stack

| Camada | Tecnologia |
|---|---|
| Coletor | Python 3.12, asyncio, httpx |
| Banco | SQLAlchemy Core: PostgreSQL 16 (compose) ou SQLite (dev e testes) |
| API e painel | FastAPI, Server-Sent Events, HTML e JS sem build |
| Simulador | FastAPI imitando a API REST do RouterOS v7 |
| Entrega | Docker Compose e GitHub Actions (ruff, pytest, build da imagem) |

## Decisões técnicas

- **Uma task asyncio por roteador** em vez de um laço sequencial: um roteador lento ou fora do
  ar não atrasa os outros. Cada coleta tem `asyncio.timeout`, então nada fica pendurado para sempre.
- **Backoff exponencial com jitter** (1 s, 2 s, 4 s… até 30 s, multiplicado por 0,5–1): roteador
  caído não é martelado e as tentativas da frota não sincronizam. O status só vira *offline*
  após 2 falhas seguidas, para uma perda pontual não piscar no painel.
- **Watchdog**: cada task registra um "batimento" a cada ciclo. Se uma task morre por exceção
  inesperada ou fica sem bater além do prazo, o watchdog a cancela e recria. É a rede de
  proteção para o que o timeout não cobre (um bug fora do `try`, um `await` que nunca volta).
- **Taxa a partir de contadores**: o RouterOS expõe bytes acumulados; a vazão é a diferença
  entre duas leituras. O cálculo trata a volta do contador (32 ou 64 bits) e usa o **uptime**
  para detectar reinício, quando o contador zera e a diferença não significa nada.
- **Escritor único em lote**: as tasks só colocam amostras numa fila; um escritor grava em lotes.
  Se o banco cair, o lote é mantido e regravado; a fila é limitada para não estourar memória.
- **API REST do RouterOS em vez da API binária (porta 8728)**: é JSON sobre HTTPS, padrão no
  v7, e o mesmo cliente serve para o simulador e para hardware real. O coletor recebe a função
  de coleta por injeção, então os testes usam coletas falsas sem rede.
- **SSE em vez de WebSocket**: o fluxo é só servidor → navegador, SSE reconecta sozinho e não
  precisa de biblioteca. O painel é HTML + JS puro, sem etapa de build.
- **SQLAlchemy Core** (sem ORM) para o mesmo SQL rodar em PostgreSQL e SQLite.

## Limitações conhecidas

- A API lê o banco a cada 2 s para alimentar o SSE; com muitos clientes, um `LISTEN/NOTIFY`
  do PostgreSQL ou um cache em memória seria melhor.
- Sem retenção/agregação de dados antigos (TimescaleDB ou um job de limpeza resolveriam).
- Painel sem autenticação: é uma demo local.

## Autor

Lucas Paton · [LinkedIn](https://www.linkedin.com/in/lucas-paton-120620268) · [GitHub](https://github.com/LucasPaton)
