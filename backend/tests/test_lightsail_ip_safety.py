from copy import deepcopy

import pytest
from botocore.exceptions import ClientError

from app.services import lightsail


INSTANCE_ARN = "arn:aws:lightsail:us-east-1:123456789012:Instance/example"
CONFIRMED = {"operations": [{"status": "Succeeded", "isTerminal": True}]}


class StaticIpClient:
    def __init__(self, *, full=False, fail_attach=False):
        self.full = full
        self.fail_attach = fail_attach
        self.ips = {
            "old": {"name": "old", "arn": "old-arn", "isAttached": True, "attachedTo": "web",
                    "ipAddress": "192.0.2.1"},
        }
        self.calls = []

    def get_instance(self, *, instanceName):
        return {"instance": {
            "arn": INSTANCE_ARN, "name": instanceName, "state": {"name": "running"},
            "publicIpAddress": "192.0.2.1", "isStaticIp": True,
        }}

    def get_static_ips(self, **kwargs):
        return {"staticIps": deepcopy(list(self.ips.values()))}

    def get_static_ip(self, *, staticIpName):
        return {"staticIp": deepcopy(self.ips.get(staticIpName))}

    def allocate_static_ip(self, *, staticIpName):
        self.calls.append(("allocate", staticIpName))
        if self.full:
            raise ClientError({"Error": {"Code": "LimitExceededException", "Message": "Static IP quota"}},
                              "AllocateStaticIp")
        self.ips[staticIpName] = {"name": staticIpName, "arn": "new-arn", "isAttached": False,
                                  "ipAddress": "192.0.2.2"}
        return CONFIRMED

    def detach_static_ip(self, *, staticIpName):
        self.calls.append(("detach", staticIpName))
        self.ips[staticIpName].update(isAttached=False, attachedTo=None)
        return CONFIRMED

    def attach_static_ip(self, *, staticIpName, instanceName):
        self.calls.append(("attach", staticIpName))
        if self.fail_attach and staticIpName != "old":
            return {"operations": [{"status": "Failed", "isTerminal": True, "errorDetails": "Denied"}]}
        self.ips[staticIpName].update(isAttached=True, attachedTo=instanceName)
        return CONFIRMED

    def release_static_ip(self, *, staticIpName):
        self.calls.append(("release", staticIpName))
        del self.ips[staticIpName]
        return CONFIRMED


def test_change_ip_allocates_before_detaching_and_releases_after_new_bind(monkeypatch):
    aws = StaticIpClient()
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    result = lightsail.change_static_ip("ak", "sk", "us-east-1", "web", expected_arn=INSTANCE_ARN)

    new = result["static_ip_name"]
    assert aws.calls == [("allocate", new), ("detach", "old"), ("attach", new), ("release", "old")]
    assert result["new_ip"] == "192.0.2.2"


def test_full_static_ip_quota_keeps_the_old_address_attached(monkeypatch):
    aws = StaticIpClient(full=True)
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    with pytest.raises(lightsail.LightsailError, match="配额不足"):
        lightsail.change_static_ip("ak", "sk", "us-east-1", "web", expected_arn=INSTANCE_ARN)

    assert [call[0] for call in aws.calls] == ["allocate"]
    assert aws.ips["old"]["attachedTo"] == "web"


def test_change_ip_restores_old_address_after_confirmed_attach_failure(monkeypatch):
    aws = StaticIpClient(fail_attach=True)
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    with pytest.raises(lightsail.LightsailError, match="已恢复旧地址"):
        lightsail.change_static_ip("ak", "sk", "us-east-1", "web", expected_arn=INSTANCE_ARN)

    new = aws.calls[0][1]
    assert aws.calls == [("allocate", new), ("detach", "old"), ("attach", new), ("attach", "old"), ("release", new)]
    assert aws.ips["old"]["attachedTo"] == "web"


def test_failed_create_ip_allocation_never_releases_an_unowned_ip(monkeypatch):
    aws = StaticIpClient(full=True)
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)
    monkeypatch.setattr(aws, "create_instances", lambda **_: CONFIRMED, raising=False)

    created = lightsail.create_instance("ak", "sk", "us-east-1", "web", "linux", "small", "us-east-1a")

    assert created["arn"] == INSTANCE_ARN
    assert created["static_ip_name"] is None
    assert "静态 IP 配置失败" in created["message"]
    assert [call[0] for call in aws.calls] == ["allocate"]


def test_unknown_attach_keeps_both_allocations_for_reconciliation(monkeypatch):
    aws = StaticIpClient()
    monkeypatch.setattr(lightsail, "make_client", lambda *_: aws)

    def unknown_attach(*, staticIpName, instanceName):
        aws.calls.append(("attach", staticIpName))
        return {"operations": [{"status": "Started"}]}

    monkeypatch.setattr(aws, "attach_static_ip", unknown_attach)
    with pytest.raises(lightsail.LightsailOperationPending, match="旧地址 old 已保留"):
        lightsail.change_static_ip("ak", "sk", "us-east-1", "web", expected_arn=INSTANCE_ARN)

    new = aws.calls[0][1]
    assert set(aws.ips) == {"old", new}
    assert aws.calls == [("allocate", new), ("detach", "old"), ("attach", new)]
