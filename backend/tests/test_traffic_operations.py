from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredential, InstanceSetting, TrafficUsage, User
from app.routers.credentials import delete_credential
from app.services import collector, lightsail
from app.services.instance_operations import lock_for_instance
from app.services.traffic import build_traffic_summary, current_year_month, upsert_traffic


@pytest.fixture
def account():
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as db:
        user = User(username="operator", password_hash="unused")
        user.credentials = [
            AwsCredential(access_key_id_enc="one", secret_access_key_enc="key", is_default=True,
                          aws_account_id="111111111111"),
            AwsCredential(access_key_id_enc="two", secret_access_key_enc="key",
                          aws_account_id="222222222222"),
        ]
        db.add(user)
        db.commit()
        yield db, user, user.credentials[0], user.credentials[1]
    engine.dispose()


def test_scoped_sync_uses_exact_byte_limit_and_avoids_duplicate_sync(account, monkeypatch):
    db, user, first, selected = account
    region = "us-east-1"
    selected_id = selected.id
    arn = f"arn:aws:lightsail:{region}:{selected.aws_account_id}:Instance/web-current"
    created = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.add(InstanceSetting(
        user_id=user.id, credential_id=selected_id, region=region, instance_name="web",
        instance_arn=arn, monthly_limit_gb=0, auto_stop_on_limit=True,
    ))
    db.commit()

    def get_regions(access_key, secret_key):
        assert access_key == "two"
        with pytest.raises(collector.TrafficSyncInProgress):
            collector.sync_user_traffic(db, user, first.id)
        return [{"name": region}]

    monkeypatch.setattr(collector, "get_credential_keys", lambda cred: (cred.access_key_id_enc, "key"))
    monkeypatch.setattr(lightsail, "get_regions", get_regions)
    monkeypatch.setattr(lightsail, "list_instances_in_region", lambda *_, **kwargs: [
        {"name": "web", "state": "running", "created_at": created, "arn": arn},
    ])
    metric = Mock(return_value=1)
    stop = Mock()
    monkeypatch.setattr(lightsail, "get_metric_sum_bytes", metric)
    monkeypatch.setattr(lightsail, "ensure_instance_exists", Mock(return_value=arn))
    monkeypatch.setattr(lightsail, "stop_instance", stop)

    lock = lock_for_instance(user.id, selected_id, region, "web", selected.aws_account_id)
    with lock:
        blocked = collector.sync_user_traffic(db, user, selected_id)
    assert blocked.updated == 0
    assert len(blocked.errors) == 1
    metric.assert_not_called()

    result = collector.sync_user_traffic(db, user, selected_id)
    assert result.updated == 1
    assert result.errors == []
    assert all(call.args[5] >= created for call in metric.call_args_list)
    stop.assert_called_once_with("two", "key", region, "web", expected_arn=arn)
    row, = build_traffic_summary(db, user)["instances"]
    assert row["credential_id"] == selected_id
    assert row["over_limit"] is True


def test_delete_credential_cascades_only_its_traffic_and_settings(account):
    db, user, first, remaining = account
    remaining_id = remaining.id
    for credential in (first, remaining):
        arn = f"arn:aws:lightsail:us-east-1:{credential.aws_account_id}:Instance/web"
        db.add(InstanceSetting(
            user_id=user.id, credential_id=credential.id, region="us-east-1", instance_name="web",
            instance_arn=arn,
        ))
        upsert_traffic(
            db, user.id, credential.id, "us-east-1", "web", current_year_month(), 1, 2,
            instance_arn=arn,
        )
    db.commit()

    delete_credential(first.id, user, db)

    assert db.query(InstanceSetting.credential_id).all() == [(remaining_id,)]
    assert db.query(TrafficUsage.credential_id).all() == [(remaining_id,)]
    assert db.get(AwsCredential, remaining_id).is_default


@pytest.mark.parametrize("reported_in_body", [False, True])
def test_delete_instance_releases_only_its_associated_static_ip(monkeypatch, reported_in_body):
    client = Mock()
    ips = [
        {"name": "frontend-sip-1", "arn": "one", "isAttached": True, "attachedTo": "web"},
        {"name": "web-ip-helper", "arn": "two", "isAttached": True, "attachedTo": "helper"},
        {"name": "possibly-moved", "arn": "three", "isAttached": True, "attachedTo": "web"},
    ]
    refreshed = {"frontend-sip-1": dict(ips[0], isAttached=False, attachedTo=None),
                 "possibly-moved": dict(ips[2], attachedTo="another")}
    monkeypatch.setattr(lightsail, "make_client", lambda *_: client)
    client.get_static_ips.return_value = {"staticIps": ips}
    client.get_static_ip.side_effect = lambda staticIpName: {"staticIp": refreshed[staticIpName]}
    instance = {"instance": {"arn": "arn:aws:lightsail:us-east-1:123456789012:Instance/web"}}
    client.get_instance.side_effect = [instance, instance, ClientError(
        {"Error": {"Code": "NotFoundException", "Message": "Deleted"}}, "GetInstance",
    )]
    client.delete_instance.return_value = {"operations": [{"status": "Started", "id": "operation-id"}]}
    client.get_operation.return_value = {"operation": {"status": "Succeeded", "isTerminal": True}}
    if reported_in_body:
        client.release_static_ip.return_value = {"operations": [{
            "status": "Failed", "errorCode": "AccessDeniedException", "errorDetails": "Denied",
        }]}
    else:
        client.release_static_ip.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "Denied"}}, "ReleaseStaticIp",
        )

    result = lightsail.delete_instance_and_static_ips("ak", "sk", "us-east-1", "web")

    client.delete_instance.assert_called_once_with(instanceName="web", forceDeleteAddOns=False)
    client.get_operation.assert_called_once_with(operationId="operation-id")
    client.release_static_ip.assert_called_once_with(staticIpName="frontend-sip-1")
    assert result["released_static_ips"] == []
    assert "frontend-sip-1" in result["warning"]


@pytest.mark.parametrize("operation", ["start_instance", "stop_instance", "reboot_instance"])
def test_lifecycle_operations_report_failures_returned_in_body(monkeypatch, operation):
    client = Mock()
    getattr(client, operation).return_value = {"operations": [{
        "status": "Failed", "errorCode": "OperationFailureException", "errorDetails": "Denied",
    }]}
    monkeypatch.setattr(lightsail, "make_client", lambda *_: client)

    with pytest.raises(lightsail.LightsailError, match="Denied") as error:
        getattr(lightsail, operation)("ak", "sk", "us-east-1", "web")
    assert error.value.code == "OperationFailureException"
