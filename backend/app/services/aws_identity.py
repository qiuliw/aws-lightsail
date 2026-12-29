import re
from contextlib import closing

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.services.lightsail import LightsailError

_AWS_ACCOUNT_ID = re.compile(r"[0-9]{12}")


def get_aws_account_id(access_key_id: str, secret_access_key: str) -> str:
    if not access_key_id or not secret_access_key:
        raise LightsailError("请输入完整的 AWS 凭证")
    try:
        client = boto3.client(
            "sts",
            region_name="us-east-1",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 2}),
        )
        with closing(client):
            account_id = client.get_caller_identity().get("Account")
    except (BotoCoreError, ClientError) as exc:
        raise LightsailError("无法确认 AWS 账户，请检查凭证后重试") from exc
    if not isinstance(account_id, str) or not _AWS_ACCOUNT_ID.fullmatch(account_id):
        raise LightsailError("AWS 未返回有效账户 ID")
    return account_id


def account_id_from_instance_arn(arn: str | None) -> str | None:
    if not isinstance(arn, str):
        return None
    parts = arn.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[2] != "lightsail":
        return None
    account_id = parts[4]
    if not _AWS_ACCOUNT_ID.fullmatch(account_id):
        return None
    return account_id
