"""Round 5 debugging, cluster pg5: an upgrade from the first schema ends with a fresh install's keys."""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    func,
    inspect,
    select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateIndex, DDLElement

from singulr import db as db_module
from singulr.models import Profile


def _first_schema() -> MetaData:
    """The tables of commit 5bbc267, the first version."""
    meta = MetaData()
    features = JSON().with_variant(JSONB, "postgresql")

    def number(name: str = "id") -> Column:
        return Column(name, Integer, primary_key=True, autoincrement=True)

    def user(**kwargs) -> Column:
        return Column("telegram_user_id", BigInteger, **kwargs)

    def hashed(name: str, **kwargs) -> Column:
        return Column(name, String(66), index=True, **kwargs)

    def stamp(name: str) -> Column:
        return Column(name, DateTime(timezone=True), server_default=func.now(), nullable=False)

    Table(
        "tokens",
        meta,
        Column("token", String(64), primary_key=True),
        user(index=True, nullable=False),
        Column("channel_id", BigInteger, index=True, nullable=False),
        stamp("created_at"),
        Column("expires_at", DateTime(timezone=True), nullable=False),
        Column("used", Boolean, nullable=False),
    )
    Table(
        "profiles",
        meta,
        number(),
        user(unique=True, index=True, nullable=False),
        hashed("fingerprint_hash", nullable=False),
        Column("keystroke_profile", features, nullable=False),
        Column("device_type", String(16), nullable=False),
        hashed("ip_hash"),
        Column("status", String(32), nullable=False),
        stamp("created_at"),
    )
    Table(
        "bans",
        meta,
        number(),
        user(index=True),
        hashed("fingerprint_hash", unique=True, nullable=False),
        hashed("stylometry_hash"),
        hashed("ip_hash"),
        Column("reason", Text, nullable=False),
        stamp("banned_at"),
        Column("chain_tx", String(80)),
    )
    Table(
        "stylometry",
        meta,
        user(primary_key=True, autoincrement=False),
        Column("feature_vector", features, nullable=False),
        Column("message_count", Integer, nullable=False),
        stamp("last_updated"),
    )
    Table(
        "messages",
        meta,
        number(),
        user(index=True, nullable=False),
        Column("message_features", features, nullable=False),
        stamp("timestamp"),
    )
    Table(
        "ip_sessions",
        meta,
        number(),
        hashed("ip_hash", nullable=False),
        user(index=True, nullable=False),
        Column("channel_id", BigInteger, nullable=False),
        Column("action", String(32), nullable=False),
        stamp("timestamp"),
    )
    return meta


def _keys(sync_conn) -> set[tuple]:
    """Every index and unique key of the database, by table, columns and uniqueness."""
    reader = inspect(sync_conn)
    found: set[tuple] = set()
    for table in reader.get_table_names():
        for index in reader.get_indexes(table):
            found.add((table, index["name"], tuple(index["column_names"]), bool(index["unique"])))
        for unique in reader.get_unique_constraints(table):
            found.add((table, unique["name"], tuple(unique["column_names"]), True))
    return found


async def _init(engine, monkeypatch) -> None:
    current = db_module.SessionLocal.kw["bind"]
    monkeypatch.setattr(db_module, "engine", engine)
    db_module.SessionLocal.configure(bind=engine)
    try:
        await db_module.init_db()
        await db_module.init_db()
    finally:
        db_module.SessionLocal.configure(bind=current)


async def test_the_first_schema_ends_with_the_keys_of_a_fresh_install(
    tmp_path, monkeypatch
) -> None:
    fresh = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'new.db').as_posix()}")
    old = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}")
    first = _first_schema()
    profiles = first.tables["profiles"]
    async with old.begin() as conn:
        await conn.run_sync(first.create_all)
        await conn.execute(
            profiles.insert().values(
                telegram_user_id=42,
                fingerprint_hash="0xaa",
                keystroke_profile={},
                device_type="desktop",
                status="approved",
            )
        )
    try:
        await _init(fresh, monkeypatch)
        await _init(old, monkeypatch)
        async with fresh.connect() as conn:
            wanted = await conn.run_sync(_keys)
        async with old.begin() as conn:
            assert await conn.run_sync(_keys) == wanted
            await conn.execute(
                Profile.__table__.insert().values(
                    telegram_user_id=42,
                    channel_id=-100123,
                    fingerprint_hash="0xbb",
                    keystroke_profile={},
                    device_type="mobile",
                )
            )
            assert await conn.scalar(select(func.count()).select_from(profiles)) == 2
    finally:
        await fresh.dispose()
        await old.dispose()


class _PostgresRecorder:
    """Takes the upgrade's statements as a Postgres connection would and keeps their text."""

    dialect = postgresql.dialect()

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement) -> None:
        if isinstance(statement, DDLElement):
            self.statements.append(str(statement.compile(dialect=self.dialect)))
        else:
            self.statements.append(str(statement))


async def test_the_postgres_upgrade_makes_the_keys_of_a_fresh_install() -> None:
    conn = _PostgresRecorder()

    await db_module._apply_schema_patches(conn)

    [drop] = [
        at
        for at, sql in enumerate(conn.statements)
        if "DROP INDEX ix_profiles_telegram_user_id" in sql
    ]
    # Only while it is unique: a fresh install's index has the same name and stays.
    assert "to_regclass('ix_profiles_telegram_user_id') AND indisunique" in conn.statements[drop]
    after = conn.statements[drop + 1 :]
    for table in db_module.Base.metadata.tables.values():
        for index in table.indexes:
            wanted = CreateIndex(index, if_not_exists=True).compile(dialect=conn.dialect)
            assert str(wanted) in after, index.name
