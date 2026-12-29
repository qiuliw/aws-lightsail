import io
import json
import zipfile
from hashlib import sha256
from secrets import token_hex
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import config, security
from app.config import Settings
from app.database import Base, get_db
from app.models import AwsCredential, InstanceSetting, OperationLog, User
from app.rotate_secrets import rotate_stored_secrets
from app.routers import auth, instances, users
from app.services import lightsail, traffic

REGION = "us-east-1"


@pytest.fixture()
def sessions():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture()
def panel(sessions, monkeypatch):
    signing_settings = Settings(secret_key=token_hex(32), encryption_key=Fernet.generate_key().decode())
    monkeypatch.setattr(security, "get_settings", lambda: signing_settings)
    with sessions.begin() as db:
        db.add_all([
            User(id=1, username="admin", is_admin=True, password_hash=security.hash_password("test-admin-password")),
            User(id=2, username="operator", password_hash=security.hash_password("test-operator-password")),
        ])

    def db_override():
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(instances.router)
    app.include_router(users.router)
    app.dependency_overrides[get_db] = db_override
    with TestClient(app) as client:
        yield client


def login(client, username, password):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_password_change_revokes_original_session(panel):
    original = login(panel, "admin", "test-admin-password")
    changed = panel.post("/auth/change-password", headers=original, json={
        "old_password": "test-admin-password", "new_password": "test-replacement-password",
    })
    assert changed.status_code == 200
    assert panel.get("/auth/me", headers=original).status_code == 401
    assert panel.get("/auth/me", headers=login(panel, "admin", "test-replacement-password")).status_code == 200


def test_admin_reset_and_user_recreation_invalidate_previous_sessions(panel, sessions):
    administrator = login(panel, "admin", "test-admin-password")
    original = login(panel, "operator", "test-operator-password")
    reset = panel.patch("/users/2", headers=administrator, json={"password": "test-operator-reset"})
    assert reset.status_code == 200
    assert panel.get("/auth/me", headers=original).status_code == 401

    before_recreation = login(panel, "operator", "test-operator-reset")
    assert panel.delete("/users/2", headers=administrator).status_code == 200
    with sessions.begin() as db:
        db.add(User(id=2, username="operator", password_hash=security.hash_password("test-operator-reset")))
    assert panel.get("/auth/me", headers=before_recreation).status_code == 401
    assert panel.get("/auth/me", headers=login(panel, "operator", "test-operator-reset")).status_code == 200


def test_key_validation_rejects_missing_and_retired_configuration(monkeypatch):
    private_signing_key = token_hex(32)
    data_key = Fernet.generate_key().decode()
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Settings(secret_key="", encryption_key=data_key).validate_keys()
    with pytest.raises(RuntimeError, match="ENCRYPTION_KEY"):
        Settings(secret_key=private_signing_key, encryption_key="bad-key").validate_keys()
    Settings(secret_key=private_signing_key, encryption_key=data_key).validate_keys()

    monkeypatch.setattr(config, "_PUBLISHED_SIGNING_KEY", sha256(private_signing_key.encode()).hexdigest())
    with pytest.raises(RuntimeError, match="SECRET_KEY.*历史"):
        Settings(secret_key=private_signing_key, encryption_key=data_key).validate_keys()
    monkeypatch.setattr(config, "_PUBLISHED_ENCRYPTION_KEY", sha256(data_key.encode()).hexdigest())
    with pytest.raises(RuntimeError, match="ENCRYPTION_KEY.*历史"):
        Settings(secret_key=token_hex(32), encryption_key=data_key).validate_keys()


def test_encryption_rotation_preserves_records_and_can_retry(sessions):
    previous = Fernet.generate_key()
    replacement = Fernet.generate_key()
    before = Fernet(previous)
    after = Fernet(replacement)
    with sessions.begin() as db:
        db.add(User(id=3, username="demo", password_hash="test-hash"))
        db.flush()
        db.add(AwsCredential(
            id=3, user_id=3, access_key_id_enc=before.encrypt(b"test-key-id").decode(),
            secret_access_key_enc=before.encrypt(b"test-key-secret").decode(),
        ))
        db.flush()
        db.add(InstanceSetting(
            id=3, user_id=3, credential_id=3, region="us-east-1", instance_name="demo",
            password_enc=before.encrypt(b"test-instance-password").decode(),
        ))

    for _ in range(2):
        with sessions.begin() as db:
            assert rotate_stored_secrets(db, previous.decode(), replacement.decode()) == (1, 1)
    with sessions() as db:
        credential = db.get(AwsCredential, 3)
        assert after.decrypt(credential.access_key_id_enc.encode()) == b"test-key-id"
        assert after.decrypt(credential.secret_access_key_enc.encode()) == b"test-key-secret"
        assert after.decrypt(db.get(InstanceSetting, 3).password_enc.encode()) == b"test-instance-password"


@pytest.fixture()
def export_targets(panel, sessions, monkeypatch):
    targets = []
    with sessions.begin() as db:
        for credential_id in (11, 12):
            account_id = f"{credential_id:012d}"
            arn = f"arn:aws:lightsail:{REGION}:{account_id}:Instance/demo"
            targets.append({
                "name": "demo", "region": REGION, "credential_id": credential_id, "instance_arn": arn,
            })
            db.add(AwsCredential(
                id=credential_id, user_id=1, account_label="Shared label", aws_account_id=account_id,
                access_key_id_enc=str(credential_id), secret_access_key_enc="test-key",
            ))
            db.flush()
            db.add(InstanceSetting(
                user_id=1, credential_id=credential_id, region=REGION, instance_name="demo",
                instance_arn=arn, note=f"Saved note {credential_id}",
                password_enc=security.encrypt_secret(f"test-instance-password-{credential_id}"),
            ))

    monkeypatch.setattr(traffic, "get_credential_keys", lambda cred: (cred.access_key_id_enc, "test-key"))
    by_access_key = {str(target["credential_id"]): target for target in targets}

    def fetch_instance(ak, sk, region, name):
        return {
            "arn": by_access_key[ak]["instance_arn"], "name": name, "region": region,
            "public_ip": "203.0.113.10", "ssh_key_name": "LightsailDefaultKeyPair",
            "state": "running", "username": "ubuntu", "blueprint_id": "ubuntu_24_04",
        }

    requester = Mock(side_effect=fetch_instance)
    key_fetcher = Mock(side_effect=lambda ak, sk, region: f"test-pem-{ak}")
    monkeypatch.setattr(lightsail, "get_instance", requester)
    monkeypatch.setattr(lightsail, "get_default_key_pair_pem", key_fetcher)
    return targets, requester, key_fetcher


def test_metadata_export_uses_verified_instance_without_secrets(panel, export_targets):
    targets, _, key_fetcher = export_targets
    headers = login(panel, "admin", "test-admin-password")
    response = panel.post("/instances/export/bundle", headers=headers, json={
        "targets": targets[:1], "format": "json",
    })
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    record, = response.json()
    assert record["arn"] == targets[0]["instance_arn"]
    assert record["public_ip"] == "203.0.113.10"
    assert record["note"] == "Saved note 11"
    assert not any(record.get(field) for field in ("password", "ssh_private_key", "ssh_key_file"))
    key_fetcher.assert_not_called()

    replaced = {**targets[0], "instance_arn": targets[0]["instance_arn"].replace("/demo", "/previous")}
    response = panel.post("/instances/export/bundle", headers=headers, json={
        "targets": [replaced], "format": "json",
    })
    assert response.status_code == 409


def test_secret_export_requires_password_and_separates_keys_by_credential(panel, export_targets, sessions):
    targets, requester, key_fetcher = export_targets
    headers = login(panel, "admin", "test-admin-password")
    payload = {"targets": targets, "format": "zip", "include_secrets": True}
    assert panel.post("/instances/export/bundle", headers=headers, json=payload).status_code == 403
    requester.assert_not_called()
    key_fetcher.assert_not_called()

    response = panel.post("/instances/export/bundle", headers=headers, json={
        **payload, "password": "test-admin-password",
    })
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        rows = json.loads(archive.read("servers.json"))
        assert len(rows) == 2
        for row, credential_id in zip(rows, (11, 12)):
            path = f"keys/credential-{credential_id}-{REGION}.pem"
            assert row["ssh_key_file"] == path
            assert row["password"] == f"test-instance-password-{credential_id}"
            assert archive.read(path).decode() == f"test-pem-{credential_id}"
    with sessions() as db:
        assert db.query(OperationLog).filter_by(action="export_instance_secrets", user_id=1).count() == 1
