from unittest.mock import Mock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.deps import get_current_user
from app.models import AwsCredential, InstanceSetting, TrafficUsage, User
from app.routers import instances
from app.services import lightsail, traffic

REGION = "us-east-1"
ACCOUNTS = {1: "111111111111", 2: "222222222222", 3: "333333333333"}


def arn(name, credential_id=1):
    return f"arn:aws:lightsail:{REGION}:{ACCOUNTS[credential_id]}:Instance/{name}"


@pytest.fixture()
def panel(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add_all([
            User(id=1, username="owner", password_hash="test", monthly_limit_gb=100),
            User(id=2, username="other", password_hash="test"),
            AwsCredential(id=1, user_id=1, access_key_id_enc="first", secret_access_key_enc="unused",
                          aws_account_id=ACCOUNTS[1], is_default=True),
            AwsCredential(id=2, user_id=1, access_key_id_enc="second", secret_access_key_enc="unused",
                          aws_account_id=ACCOUNTS[2]),
            AwsCredential(id=3, user_id=2, access_key_id_enc="other", secret_access_key_enc="unused",
                          aws_account_id=ACCOUNTS[3]),
        ])
        db.commit()
    monkeypatch.setattr(
        traffic, "get_credential_keys", lambda cred: (cred.access_key_id_enc, "test")
    )

    def session_override():
        with sessions() as db:
            yield db

    def user_override(db: Session = Depends(get_db)):
        return db.get(User, 1)

    app = FastAPI()
    app.include_router(instances.router)
    app.dependency_overrides.update({get_db: session_override, get_current_user: user_override})
    with TestClient(app) as client:
        yield client, sessions
    engine.dispose()


def target(name, credential_id=None):
    return {"name": name, "region": REGION, "credential_id": credential_id,
            "instance_arn": arn(name, credential_id or 1)}


def test_bulk_limits_preserve_fields_and_isolate_failed_targets(panel, monkeypatch):
    client, sessions = panel
    with sessions() as db:
        db.add(InstanceSetting(
            user_id=1, credential_id=1, region=REGION, instance_name="web", instance_arn=arn("web"),
            monthly_limit_gb=200, auto_stop_on_limit=True, note="keep this",
        ))
        db.commit()

    seen = []

    def verify(key, _, region, name, *, expected_arn):
        seen.append((key, region, name))
        if name == "missing":
            raise lightsail.LightsailError("实例不存在", code="NotFoundException")

    monkeypatch.setattr(lightsail, "ensure_instance_exists", verify)
    response = client.post("/instances/batch-settings", json={
        "targets": [
            target("web"), target("web", 1), target("web", 2),
            target("missing", 1), target("private", 3),
        ],
        "monthly_limit_gb": 0,
    })
    assert response.status_code == 200
    result = response.json()
    assert (result["total"], result["succeeded"], result["failed"]) == (4, 2, 2)
    assert sorted(seen) == [
        ("first", REGION, "missing"), ("first", REGION, "web"), ("second", REGION, "web"),
    ]
    with sessions() as db:
        saved = db.query(InstanceSetting).order_by(InstanceSetting.credential_id).all()
        assert [(row.monthly_limit_gb, row.auto_stop_on_limit, row.note) for row in saved] == [
            (0, True, "keep this"), (0, False, None),
        ]

    response = client.post("/instances/batch-settings", json={
        "targets": [target("web", 1)], "monthly_limit_gb": None, "auto_stop_on_limit": False,
    })
    assert response.json()["succeeded"] == 1
    with sessions() as db:
        saved = traffic.get_setting(db, 1, arn("web"))
        assert traffic.effective_limit_gb(db.get(User, 1), saved) == 100
        assert not saved.auto_stop_on_limit


def test_create_routes_pass_same_tags_and_ssh_policy_to_aws(panel, monkeypatch):
    client, _ = panel
    submitted = []

    def create(_, __, region, name, blueprint_id, bundle_id, **options):
        submitted.append((name, options["enable_ssh_password_auth"], options["tags"]))
        return {"name": name, "region": region, "arn": arn(name)}

    monkeypatch.setattr(lightsail, "create_instance", create)
    monkeypatch.setattr(lightsail, "get_lightsail_account_quotas", lambda *_: {})
    monkeypatch.setattr(lightsail, "get_bundles", lambda *_: [])
    tags = [{"key": "环境", "value": "生产"}]
    payload = {
        "region": REGION, "instance_name": "web", "blueprint_id": "os",
        "bundle_id": "small", "enable_ssh_password_auth": False, "tags": tags,
    }
    assert client.post("/instances", json=payload).status_code == 200
    result = client.post("/instances/batch", json={**payload, "count": 2}).json()
    assert result["succeeded"] == 2
    assert sorted(submitted) == [("web", False, tags), ("web-1", False, tags), ("web-2", False, tags)]
    assert client.post("/instances/batch", json={
        **payload, "instance_name": "a" * 63, "count": 2,
    }).status_code == 400
    assert len(submitted) == 3


def test_batch_tag_requests_only_requested_keys_and_reports_aws_failures(panel, monkeypatch):
    client, _ = panel
    requested = []

    class LightsailClient:
        def get_instance(self, *, instanceName):
            return {"instance": {
                "arn": arn(instanceName), "tags": [{"key": "keep", "value": "original"}],
            }}

        def tag_resource(self, **kwargs):
            requested.append(kwargs)
            if kwargs["resourceName"] == "denied":
                return {"operations": [{"status": "Failed", "errorDetails": "拒绝修改标签"}]}
            return {"operations": [{"status": "Succeeded"}]}

    monkeypatch.setattr(lightsail, "make_client", lambda *_: LightsailClient())
    tags = [{"key": "project", "value": ""}]
    response = client.post("/instances/batch-tags", json={
        "targets": [target("web", 1), target("denied", 1)], "tags": tags,
    })
    assert response.status_code == 200
    result = response.json()
    assert (result["succeeded"], result["failed"]) == (1, 1)
    assert result["items"][1]["message"] == "拒绝修改标签"
    assert sorted(requested, key=lambda item: item["resourceName"]) == [
        {"resourceName": "denied", "resourceArn": arn("denied"), "tags": tags},
        {"resourceName": "web", "resourceArn": arn("web"), "tags": tags},
    ]
    assert client.post("/instances/batch-tags", json={
        "targets": [target("web")],
        "tags": [{"key": "project", "value": "old"}, {"key": "project", "value": "new"}],
    }).status_code == 422
    assert len(requested) == 2


def test_partial_region_scan_keeps_rows_and_reports_coverage(panel, monkeypatch):
    client, _ = panel
    other_region = "us-west-2"
    monkeypatch.setattr(lightsail, "get_regions", lambda *_: [{"name": REGION}, {"name": other_region}])

    def list_region(_, __, region):
        if region == other_region:
            raise RuntimeError("request failed")
        return [{"region": region, "name": "web", "arn": arn("web"), "tags": [{"key": "project"}]}]

    monkeypatch.setattr(lightsail, "list_instances_in_region", list_region)
    response = client.get("/instances", params={"credential_id": 1})
    assert response.status_code == 200
    assert response.headers["X-Instance-Scan-Errors"] == "1"
    assert response.json()[0]["tags"] == [{"key": "project", "value": ""}]


@pytest.mark.parametrize("batch", [False, True])
def test_failed_aws_delete_preserves_settings_traffic_and_static_ip(panel, monkeypatch, batch):
    client, sessions = panel
    with sessions() as db:
        db.add(InstanceSetting(
            user_id=1, credential_id=1, region=REGION, instance_name="web", monthly_limit_gb=10,
            instance_arn=arn("web"),
        ))
        traffic.upsert_traffic(db, 1, 1, REGION, "web", traffic.current_year_month(), 1, 2,
                               instance_arn=arn("web"))
        db.commit()

    aws = Mock()
    aws.get_instance.return_value = {"instance": {"arn": arn("web")}}
    aws.get_static_ips.return_value = {
        "staticIps": [{"name": "web-ip", "isAttached": True, "attachedTo": "web"}],
    }
    aws.delete_instance.return_value = {"operations": [{
        "status": "Failed", "errorCode": "OperationFailureException", "errorDetails": "Delete denied",
    }]}
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    if batch:
        response = client.post("/instances/batch-action", json={
            "action": "delete", "targets": [target("web", 1)],
        })
        assert response.status_code == 200
        assert response.json()["items"][0]["message"] == "Delete denied"
        assert response.json()["failed"] == 1
    else:
        response = client.delete(f"/instances/{REGION}/web", params={"credential_id": 1, "instance_arn": arn("web")})
        assert response.status_code == 400
        assert response.json()["detail"] == "Delete denied"
    aws.release_static_ip.assert_not_called()
    with sessions() as db:
        assert db.query(InstanceSetting).one().monthly_limit_gb == 10
        assert db.query(TrafficUsage).one().network_out_bytes == 2


def test_replaced_instance_is_not_deleted(panel, monkeypatch):
    client, _ = panel
    aws = Mock()
    aws.get_instance.return_value = {"instance": {"arn": arn("replacement")}}
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    response = client.delete(f"/instances/{REGION}/web", params={"credential_id": 1, "instance_arn": arn("web")})

    assert response.status_code == 409
    aws.delete_instance.assert_not_called()


def test_unconfirmed_delete_preserves_local_settings(panel, monkeypatch):
    client, sessions = panel
    with sessions() as db:
        db.add(InstanceSetting(
            user_id=1, credential_id=1, region=REGION, instance_name="web", monthly_limit_gb=10,
            instance_arn=arn("web"),
        ))
        db.commit()

    aws = Mock()
    aws.get_instance.return_value = {"instance": {"arn": arn("web")}}
    aws.get_static_ips.return_value = {"staticIps": []}
    aws.delete_instance.return_value = {"operations": [{"status": "Started"}]}
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)
    response = client.delete(f"/instances/{REGION}/web", params={"credential_id": 1, "instance_arn": arn("web")})

    assert response.status_code == 409
    assert response.headers["X-Instance-Operation-State"] == "unknown"
    aws.release_static_ip.assert_not_called()
    with sessions() as db:
        assert traffic.get_setting(db, 1, arn("web")).monthly_limit_gb == 10


def test_batch_job_retries_only_confirmed_failures_and_deduplicates_requests(panel, monkeypatch):
    client, _ = panel
    submitted = []

    def create(_, __, region, name, blueprint_id, bundle_id, **options):
        submitted.append(name)
        if name == "web-2" and submitted.count(name) == 1:
            raise lightsail.LightsailError("已拒绝")
        if name == "web-3":
            raise lightsail.LightsailOperationPending()
        options["on_created"]({"arn": arn(name)})
        return {"name": name, "region": region, "arn": arn(name)}

    monkeypatch.setattr(lightsail, "create_instance", create)
    monkeypatch.setattr(lightsail, "get_lightsail_account_quotas", lambda *_: {})
    monkeypatch.setattr(lightsail, "get_bundles", lambda *_: [])
    payload = {"region": REGION, "instance_name": "web", "blueprint_id": "os", "bundle_id": "small", "count": 3}

    first = client.post("/instances/batch-jobs", json=payload, headers={"Idempotency-Key": "first-job"})
    assert first.status_code == 202
    job_id = first.json()["job_id"]
    replay = client.post("/instances/batch-jobs", json=payload, headers={"Idempotency-Key": "first-job"})
    assert replay.json()["job_id"] == job_id
    result = client.get(f"/instances/batch-jobs/{job_id}").json()
    assert result["status"] == "completed"
    assert {item["name"]: item["status"] for item in result["items"]} == {
        "web-1": "success", "web-2": "error", "web-3": "unknown",
    }
    retry = client.post(f"/instances/batch-jobs/{job_id}/retry", json={})
    assert retry.status_code == 202
    retried = client.get(f"/instances/batch-jobs/{retry.json()['job_id']}").json()
    assert retried["succeeded"] == 1
    assert sorted(submitted) == ["web-1", "web-2", "web-2", "web-3"]
