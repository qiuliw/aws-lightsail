from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredential, InstanceSetting, User
from app.routers import credentials
from app.schemas import CredentialUpdate
from app.services import aws_identity
from app.services.traffic import (
    build_traffic_summary,
    current_year_month,
    effective_auto_stop,
    get_or_create_setting,
    get_setting,
    upsert_traffic,
)


@pytest.fixture
def account_db():
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(username="test", password_hash="test-hash", auto_stop_on_limit_default=True)
        user.credentials = [
            AwsCredential(
                access_key_id_enc="old-access-key", secret_access_key_enc="old-secret-key",
                aws_account_id="123456789012", is_default=True,
            ),
            AwsCredential(
                access_key_id_enc="alias-access-key", secret_access_key_enc="alias-secret-key",
                aws_account_id="123456789012",
            ),
        ]
        db.add(user)
        db.commit()
        yield db, user
    engine.dispose()


def test_key_rotation_preserves_account_binding(account_db, monkeypatch):
    db, user = account_db
    cred = user.default_credential
    monkeypatch.setattr(credentials, "encrypt_secret", lambda secret: secret)
    monkeypatch.setattr(credentials, "decrypt_secret", lambda ciphertext: ciphertext)
    monkeypatch.setattr(credentials.ls, "validate_credentials", lambda *_: None)
    monkeypatch.setattr(credentials, "_apply_quota_to_cred", lambda *_: None)
    new_key = CredentialUpdate(access_key_id="replacement-access-1", secret_access_key="replacement-secret-1")

    monkeypatch.setattr(credentials, "get_aws_account_id", lambda *_: "210987654321")
    with pytest.raises(HTTPException) as error:
        credentials.update_credential(cred.id, new_key, user, db)
    assert error.value.status_code == 409
    assert cred.access_key_id_enc == "old-access-key"
    assert cred.aws_account_id == "123456789012"

    monkeypatch.setattr(credentials, "get_aws_account_id", lambda *_: "123456789012")
    credentials.update_credential(cred.id, new_key, user, db)
    assert cred.access_key_id_enc == "replacement-access-1"
    assert cred.aws_account_id == "123456789012"


def test_sts_identity_uses_explicit_keys_and_closes_client(monkeypatch):
    client = Mock()
    client.get_caller_identity.return_value = {"Account": "123456789012"}
    factory = Mock(return_value=client)
    monkeypatch.setattr(aws_identity.boto3, "client", factory)

    assert aws_identity.get_aws_account_id("fixture-ak", "fixture-sk") == "123456789012"
    assert factory.call_args.args == ("sts",)
    assert factory.call_args.kwargs["aws_access_key_id"] == "fixture-ak"
    assert factory.call_args.kwargs["aws_secret_access_key"] == "fixture-sk"
    client.close.assert_called_once()

def test_aliases_share_arn_but_not_legacy_names(account_db):
    db, user = account_db
    first, alias = user.credentials
    region = "us-east-1"
    name = "web"
    arn = "arn:aws:lightsail:us-east-1:123456789012:Instance/current"
    other_arn = "arn:aws:lightsail:us-east-1:123456789012:Instance/replacement"

    legacy = InstanceSetting(
        user_id=user.id, credential_id=first.id, region=region, instance_name=name,
        monthly_limit_gb=1, auto_stop_on_limit=True, password_enc="legacy-fixture",
    )
    db.add(legacy)
    db.commit()
    assert get_setting(db, user.id, arn) is None
    assert not effective_auto_stop(user, legacy)

    setting = get_or_create_setting(db, user, first.id, region, name, arn)
    db.flush()
    assert get_or_create_setting(db, user, alias.id, region, name, arn) is setting
    assert get_setting(db, user.id, other_arn) is None

    month = current_year_month()
    for cred in (first, alias):
        upsert_traffic(db, user.id, cred.id, region, name, month, 4 * 1024**2, 0, instance_arn=arn)
        db.flush()
    upsert_traffic(db, user.id, first.id, region, "other", month, 4 * 1024**2, 0, instance_arn=other_arn)
    db.commit()

    summary = build_traffic_summary(db, user)
    assert len(summary["instances"]) == 2
    assert all(row["total_gb"] == 0 for row in summary["instances"])
    assert summary["by_region"] == [{"region": region, "total_gb": 0.01, "instance_count": 2}]


def test_removing_alias_keeps_bound_instance_data(account_db):
    db, user = account_db
    first, alias = user.credentials
    first_id, alias_id = first.id, alias.id
    region = "us-east-1"
    arn = "arn:aws:lightsail:us-east-1:123456789012:Instance/persistent"
    setting = get_or_create_setting(db, user, first.id, region, "web", arn)
    setting.monthly_limit_gb = 15
    upsert_traffic(db, user.id, first.id, region, "web", current_year_month(), 2, 1, instance_arn=arn)
    db.commit()

    credentials.delete_credential(first_id, user, db)
    setting = get_setting(db, user.id, arn)
    assert setting.monthly_limit_gb == 15
    assert setting.credential_id == alias_id
    row, = build_traffic_summary(db, user)["instances"]
    assert row["credential_id"] == alias_id
