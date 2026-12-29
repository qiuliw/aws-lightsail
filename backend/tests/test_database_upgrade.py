import sqlite3

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app import database
from app.models import AwsCredential, InstanceSetting, TrafficUsage, User


@pytest.mark.parametrize("children", ["old", "bound", "missing", "broken_reference"])
def test_upgrade_preserves_legacy_data_and_repairs_foreign_keys(tmp_path, monkeypatch, children):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as legacy:
        legacy.executescript("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY, username VARCHAR(64) UNIQUE NOT NULL,
                password_hash VARCHAR(255) NOT NULL, is_admin BOOLEAN NOT NULL,
                monthly_limit_gb FLOAT, created_at DATETIME NOT NULL
            );
            INSERT INTO users VALUES (1, 'fixture', 'test-hash', 0, 20, '2025-01-01');
            CREATE TABLE aws_credentials (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL UNIQUE,
                access_key_id_enc TEXT NOT NULL, secret_access_key_enc TEXT NOT NULL,
                account_label VARCHAR(128), vcpu_quota FLOAT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            INSERT INTO aws_credentials VALUES (5, 1, 'fixture-ak', 'fixture-sk', 'test', 24);
        """)
        if children != "missing":
            parent = "aws_credentials_old" if children == "broken_reference" else "aws_credentials"
            binding = "" if children == "old" else f"credential_id INTEGER REFERENCES {parent}(id) ON DELETE CASCADE,"
            value = "" if children == "old" else "5,"
            legacy.executescript(f"""
                CREATE TABLE instance_settings (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, {binding}
                    region VARCHAR(32) NOT NULL, instance_name VARCHAR(128) NOT NULL,
                    monthly_limit_gb FLOAT, auto_stop_on_limit BOOLEAN DEFAULT 0 NOT NULL,
                    note VARCHAR(255), password_enc TEXT, created_at DATETIME NOT NULL
                );
                INSERT INTO instance_settings VALUES
                    (9, 1, {value} 'us-east-1', 'legacy', 50, 1, 'test note', 'fixture-encrypted', '2025-01-01');
                CREATE TABLE traffic_usage (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, {binding}
                    region VARCHAR(32) NOT NULL, instance_name VARCHAR(128) NOT NULL,
                    year_month VARCHAR(7) NOT NULL, network_in_bytes BIGINT NOT NULL,
                    network_out_bytes BIGINT NOT NULL, last_synced_at DATETIME NOT NULL
                );
                INSERT INTO traffic_usage VALUES
                    (7, 1, {value} 'us-east-1', 'legacy', '2025-01', 10, 12, '2025-01-01');
            """)

    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    monkeypatch.setattr(database, "engine", engine)
    database.init_db()
    database.init_db()
    with Session(engine) as db:
        user = db.get(User, 1)
        assert len(user.auth_id) == 32
        old_cred = db.get(AwsCredential, 5)
        assert old_cred.vcpu_quota == 24
        assert old_cred.is_default
        assert old_cred.aws_account_id is None
        if children != "missing":
            setting = db.get(InstanceSetting, 9)
            assert setting.credential_id == 5
            assert setting.instance_arn is None
            assert setting.password_enc == "fixture-encrypted"
            assert setting.monthly_limit_gb == 50
            assert setting.auto_stop_on_limit
            traffic = db.get(TrafficUsage, 7)
            assert traffic.network_in_bytes == 10
            assert traffic.credential_id == 5

        fresh = AwsCredential(user_id=1, access_key_id_enc="another-ak", secret_access_key_enc="another-sk")
        db.add(fresh)
        db.flush()
        new_id = fresh.id
        db.delete(fresh)
        db.flush()
        fresh = AwsCredential(user_id=1, access_key_id_enc="new-ak", secret_access_key_enc="new-sk")
        db.add(fresh)
        db.flush()
        assert fresh.id > new_id
        db.add(InstanceSetting(
            user_id=1, credential_id=fresh.id, region="us-east-1", instance_name="legacy",
            instance_arn="arn:aws:lightsail:us-east-1:123456789012:Instance/new",
        ))
        db.commit()

    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
    engine.dispose()
