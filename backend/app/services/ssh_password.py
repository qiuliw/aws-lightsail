"""通过 Lightsail 默认 SSH 私钥远程修改 Linux 实例登录密码。"""

from __future__ import annotations

import io
import shlex

import paramiko

from app.services.lightsail import LightsailError


def _load_private_key(pem_text: str) -> paramiko.PKey:
    last_exc: Exception | None = None
    for key_cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            return key_cls.from_private_key(io.StringIO(pem_text))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    raise LightsailError(f"无法解析默认 SSH 私钥: {last_exc}", code="InvalidSSHKey")


def change_instance_ssh_password(
    host: str,
    username: str,
    pem_text: str,
    new_password: str,
    port: int = 22,
    timeout: float = 15.0,
) -> None:
    if not host:
        raise LightsailError("实例没有公网 IP", code="NoPublicIP")
    if not username:
        raise LightsailError("无法确定 SSH 用户名", code="NoSSHUsername")
    if not new_password or "\n" in new_password or "\r" in new_password or "\x00" in new_password:
        raise LightsailError("密码格式无效", code="InvalidPassword")

    pkey = _load_private_key(pem_text)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host,
            port=port,
            username=username,
            pkey=pkey,
            timeout=timeout,
            auth_timeout=timeout,
            banner_timeout=timeout,
            look_for_keys=False,
            allow_agent=False,
        )
        # 密码通过 stdin 传给 chpasswd，避免出现在命令行参数或进程列表中
        quoted_user = shlex.quote(username)
        remote_cmd = (
            "sudo -n bash -c "
            + shlex.quote(
                f"set -e; "
                f"IFS= read -r PASS; "
                f"printf '%s:%s\\n' {quoted_user} \"$PASS\" | chpasswd; "
                f"if [ -d /etc/ssh/sshd_config.d ]; then "
                f"  printf 'PasswordAuthentication yes\\nKbdInteractiveAuthentication no\\n' > /etc/ssh/sshd_config.d/00-lightsail-password.conf; "
                f"else "
                f"  sed -i 's/^#*PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config; "
                f"fi; "
                f"if command -v systemctl >/dev/null 2>&1; then "
                f"  systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true; "
                f"else "
                f"  service ssh reload 2>/dev/null || service sshd reload 2>/dev/null || true; "
                f"fi"
            )
        )
        stdin, stdout, stderr = client.exec_command(remote_cmd, timeout=25)
        stdin.write(new_password + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        exit_code = stdout.channel.recv_exit_status()
        err_out = stderr.read().decode("utf-8", errors="replace").strip()
        if exit_code != 0:
            raise LightsailError(
                f"远程修改密码失败（退出码 {exit_code}）{': ' + err_out if err_out else ''}",
                code="SSHChpasswdFailed",
            )
    except LightsailError:
        raise
    except paramiko.AuthenticationException as exc:
        raise LightsailError("默认 SSH 私钥认证失败（实例可能未使用默认密钥）", code="SSHAuthFailed") from exc
    except Exception as exc:  # noqa: BLE001
        raise LightsailError(f"SSH 连接失败: {exc}", code="SSHConnectFailed") from exc
    finally:
        client.close()
