from collections.abc import Generator

from sqlalchemy import MetaData, Table, create_engine, event, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()

connect_args = {}
if settings.database_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
)

if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _quote(conn: Connection, identifier: str) -> str:
    return conn.dialect.identifier_preparer.quote(identifier)


_DEFAULT_COLUMNS = {
    "users": {
        "auth_id": "lower(hex(randomblob(16)))",
        "auto_stop_on_limit_default": "0",
        "created_at": "CURRENT_TIMESTAMP",
    },
    "aws_credentials": {
        "is_default": """old.id = (
            SELECT min(c.id) FROM aws_credentials c WHERE c.user_id = old.user_id
        )""",
        "created_at": "CURRENT_TIMESTAMP",
    },
    "instance_settings": {"auto_stop_on_limit": "0", "created_at": "CURRENT_TIMESTAMP"},
    "traffic_usage": {
        "network_in_bytes": "0",
        "network_out_bytes": "0",
        "last_synced_at": "CURRENT_TIMESTAMP",
    },
}


def _copy_expression(conn: Connection, table: Table, column: str, old_columns: set[str]) -> str:
    if table.name in {"instance_settings", "traffic_usage"} and column == "credential_id":
        if column in old_columns:
            return """(
                SELECT c.id FROM aws_credentials c
                WHERE c.id = old.credential_id AND c.user_id = old.user_id
            )"""
        return """(
            SELECT CASE WHEN count(*) = 1 THEN min(c.id) END
            FROM aws_credentials c WHERE c.user_id = old.user_id
        )"""
    fallback = _DEFAULT_COLUMNS.get(table.name, {}).get(column)
    if column in old_columns:
        if table.name == "users" and column == "auth_id":
            return "coalesce(nullif(old.auth_id, ''), lower(hex(randomblob(16))))"
        source = f"old.{_quote(conn, column)}"
        return f"coalesce({source}, {fallback})" if fallback is not None else source
    return fallback or "NULL"


def _rebuild_table(conn: Connection, table: Table, old_columns: set[str]) -> None:
    metadata = MetaData()
    for fk in table.foreign_keys:
        if fk.column.table.name not in metadata.tables:
            fk.column.table.to_metadata(metadata)
    replacement = table.to_metadata(metadata, name=f"_next_{table.name}")
    conn.execute(CreateTable(replacement))
    old_name = _quote(conn, table.name)
    new_name = _quote(conn, replacement.name)
    columns = ", ".join(_quote(conn, column.name) for column in table.columns)
    values = ", ".join(_copy_expression(conn, table, column.name, old_columns) for column in table.columns)

    sequence = None
    if table.dialect_options["sqlite"]["autoincrement"]:
        sequence = conn.exec_driver_sql(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (table.name,)
        ).scalar()
    conn.exec_driver_sql(f"INSERT INTO {new_name} ({columns}) SELECT {values} FROM {old_name} old")
    conn.exec_driver_sql(f"DROP TABLE {old_name}")
    conn.exec_driver_sql(f"ALTER TABLE {new_name} RENAME TO {old_name}")
    for index in table.indexes:
        conn.execute(CreateIndex(index))
    if sequence is not None:
        updated = conn.exec_driver_sql(
            "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (sequence, table.name)
        )
        if not updated.rowcount:
            conn.exec_driver_sql(
                "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table.name, sequence)
            )


def _needs_rebuild(conn: Connection, table: Table, old_columns: set[str]) -> bool:
    if not set(table.c.keys()).issubset(old_columns):
        return True

    existing = inspect(conn)
    if table.name == "aws_credentials":
        sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table.name,)
        ).scalar_one()
        return "AUTOINCREMENT" not in sql.upper() or any(
            constraint["column_names"] == ["user_id"]
            for constraint in existing.get_unique_constraints(table.name)
        )
    if table.name in {"instance_settings", "traffic_usage"}:
        identity_columns = {"user_id", "instance_arn"}
        if table.name == "traffic_usage":
            identity_columns.add("year_month")
        return not any(
            set(constraint["column_names"]) == identity_columns
            for constraint in existing.get_unique_constraints(table.name)
        ) or not any(
            key["constrained_columns"] == ["credential_id"]
            and key["referred_table"] == "aws_credentials"
            for key in existing.get_foreign_keys(table.name)
        )
    return False


def migrate_schema() -> None:
    """在一个 SQLite 写事务内迁移旧表，保留数据并检查外键。"""
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            existing_tables = set(inspect(conn).get_table_names())
            for table_name in ("users", "aws_credentials", "instance_settings", "traffic_usage"):
                table = Base.metadata.tables[table_name]
                legacy_name = f"{table_name}_old"
                if legacy_name in existing_tables:
                    if table_name in existing_tables:
                        raise RuntimeError(f"发现未完成的旧版迁移：{table_name}；请从升级前备份恢复")
                    conn.exec_driver_sql(
                        f"ALTER TABLE {_quote(conn, legacy_name)} RENAME TO {_quote(conn, table_name)}"
                    )
                    existing_tables.add(table_name)
                if table_name not in existing_tables:
                    table.create(conn)
                    continue
                old_columns = {column["name"] for column in inspect(conn).get_columns(table_name)}
                if _needs_rebuild(conn, table, old_columns):
                    _rebuild_table(conn, table, old_columns)
            Base.metadata.create_all(bind=conn)
            violations = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"数据库迁移发现 {len(violations)} 条无效外键，已取消迁移")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def init_db() -> None:
    from app import models  # noqa: F401

    if engine.dialect.name == "sqlite":
        migrate_schema()
    else:
        Base.metadata.create_all(bind=engine)
