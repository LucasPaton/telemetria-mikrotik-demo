"""Persistência das amostras: SQLAlchemy Core, PostgreSQL em produção, SQLite em dev/testes."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Engine,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    select,
)

metadata = MetaData()

samples = Table(
    "samples",
    metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
    Column("router", String(64), nullable=False),
    Column("ts", Float, nullable=False),  # epoch em segundos
    Column("online", Boolean, nullable=False),
    Column("cpu", Integer),
    Column("uptime_s", Integer),
    Column("rx_bps", Float),
    Column("tx_bps", Float),
    Column("rsrp", Float),
    Column("sinr", Float),
    Column("error", String(200)),
    Index("ix_samples_router_id", "router", "id"),
)


def connect(url: str) -> Engine:
    engine = create_engine(url, pool_pre_ping=True)
    metadata.create_all(engine)
    return engine


_FIELDS = [c.name for c in samples.columns if c.name != "id"]


def insert(engine: Engine, rows: list[dict]) -> None:
    # executemany exige as mesmas chaves em todas as linhas (amostra offline tem menos campos)
    rows = [{k: row.get(k) for k in _FIELDS} for row in rows]
    with engine.begin() as conn:
        conn.execute(samples.insert(), rows)


def latest(engine: Engine) -> list[dict]:
    """Última amostra de cada roteador."""
    last = select(func.max(samples.c.id)).group_by(samples.c.router).scalar_subquery()
    query = select(samples).where(samples.c.id.in_(last)).order_by(samples.c.router)
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(query)]


def history(engine: Engine, router: str, since: float) -> list[dict]:
    query = (
        select(samples)
        .where(samples.c.router == router, samples.c.ts >= since)
        .order_by(samples.c.id)
    )
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(query)]
