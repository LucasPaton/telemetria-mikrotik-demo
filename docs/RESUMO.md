# Resumo da branch `feat/demo-inicial`

Demo aberta de telemetria para frota MikroTik, escrita do zero, só com dados fictícios
(roteadores `rtr-01`…`rtr-10`, IPs de documentação RFC 5737). Nada foi publicado: sem remoto,
sem push, tudo local nesta branch.

## O que foi construído

| Parte | Arquivo | Situação |
|---|---|---|
| Cliente REST RouterOS v7 (resource, interface, lte/monitor) | `telemetria/routeros.py` | pronto, testado contra o simulador |
| Coletor asyncio: task por roteador, timeout, backoff com jitter, offline após 2 falhas, watchdog, escritor em lote | `telemetria/collector.py` | pronto, testado |
| Banco (SQLAlchemy Core; PostgreSQL ou SQLite) | `telemetria/db.py` | SQLite testado; SQL do PostgreSQL só compilado (ver abaixo) |
| API FastAPI + SSE + painel HTML/JS | `telemetria/api.py`, `telemetria/static/index.html` | pronto, verificado no navegador |
| Simulador com 10 roteadores e perfis de falha (ok, flaky, down, reboots, wrap32) | `telemetria/simulator.py` | pronto |
| 16 testes pytest (unitários + ponta a ponta sem rede) | `tests/` | passando |
| Dockerfile único + `docker-compose.yml` (db, simulator, collector, api) | raiz | **não executado** (sem Docker nesta máquina) |
| CI GitHub Actions (ruff, pytest, `docker compose config`, `docker build`) | `.github/workflows/ci.yml` | escrito, nunca rodou |
| README PT-BR com diagrama mermaid, como rodar, decisões | `README.md` | pronto, com print real do painel em `docs/painel.png` |

## Decisões (resumo; detalhes no README)

- **API REST do RouterOS** em vez da API binária/SSH: JSON sobre HTTPS no v7, e o mesmo cliente
  fala com o simulador e com hardware real. Por isso não há uma "interface de adaptador" com
  duas implementações: o coletor recebe a função `fetch` por injeção, e os testes passam
  funções falsas.
- **Uma imagem Docker para os três serviços**, o compose só troca o comando.
- **SQLAlchemy Core** para o mesmo código servir PostgreSQL (compose) e SQLite (dev/testes).
- **SSE + HTML/JS puro** no painel: sem etapa de build, sem dependência de front-end.
- **Reinício detectado pelo uptime**, não pelo contador: um contador de 32 bits que dá a volta
  e um contador zerado por reboot parecem iguais olhando só os bytes.
- Amostras offline têm menos campos que as online; `db.insert` normaliza as chaves porque o
  `executemany` exige todas iguais (bug encontrado pelo teste ponta a ponta e corrigido).

## Comandos executados e resultados

Ambiente: Windows 11, Python 3.12.10, venv em `.venv`.

```
python -m venv .venv
.venv/Scripts/python -m pip install -e . pytest ruff
```

```
.venv/Scripts/ruff check .            -> All checks passed!
.venv/Scripts/ruff format --check .   -> 9 files already formatted
.venv/Scripts/python -m pytest -v     -> 16 passed in 3.03s
```

Smoke test sem Docker (SQLite, intervalo 2 s, timeout 1 s), três processos:

```
uvicorn telemetria.simulator:app --port 8081
uvicorn telemetria.api:create_app --factory --port 8000
python -m telemetria.collector
```

- `GET /healthz` -> `{"ok":true}`
- `GET /api/routers` -> 10 roteadores; `rtr-09` (perfil *down*) `offline` com `TimeoutError`,
  os demais `online` com vazão, RSRP, CPU e uptime; `rtr-03` (*flaky*) oscila como esperado.
- `GET /api/stream` -> eventos `data: [...]` a cada 2 s.
- Painel aberto no navegador: atualiza ao vivo, com sparklines (print em `docs/painel.png`).
- Volta do contador ao vivo: o `rx-byte` do `rtr-07` (*wrap32*) passou de 2³² e voltou a
  ~46 MB; as taxas calculadas ficaram entre 6,7 e 18,9 Mbps em 27 amostras, sem pico falso.

Docker: **não está instalado nesta máquina** (`docker` não encontrado), então
`docker compose config` e `docker compose up` não foram executados. O YAML foi validado só
estruturalmente (carregado com PyYAML: 4 serviços, comandos e variáveis corretos). O SQL do
PostgreSQL foi conferido compilando o schema e as consultas com o dialeto `postgresql`
(gera `BIGSERIAL` e o `IN (SELECT max(id) … GROUP BY router)` esperado), mas não rodou contra
um PostgreSQL de verdade.

## O que falta / próximos passos

1. Rodar `docker compose config` e `docker compose up --build` numa máquina com Docker e
   conferir o painel em <http://localhost:8000>. Ponto de atenção: coletor e API chamam
   `create_all` ao subir; se os dois criarem a tabela ao mesmo tempo, um pode falhar uma vez
   e o `restart: unless-stopped` o reinicia.
2. Criar o repositório no GitHub e ver o CI rodar pela primeira vez (as versões das actions
   `checkout@v4`/`setup-python@v5` não foram conferidas online).
3. Testar o cliente contra um RouterOS v7 real (formato exato dos campos de
   `interface/lte/monitor` varia entre modems; o parser aceita `-95` e `-95dBm`).
4. Opcionais citados no README: retenção de dados, `LISTEN/NOTIFY` no lugar do polling do SSE,
   autenticação no painel.
