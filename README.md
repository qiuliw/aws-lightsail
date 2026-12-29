# AWS Lightsail 管理平台

集中管理多个 AWS 账户中的 Lightsail 实例。支持搜索、筛选、批量开通、标签和月流量限额。

## 启动

安装 Docker Compose v2。首次启动前，参照 [.env.example](.env.example) 创建本地 `.env`，填写新密钥和至少 12 个字符的管理员密码。初始管理员只在用户表为空时创建。

如需生成两种密钥，请分别执行并将输出填入 `.env`。

```sh
openssl rand -hex 32
openssl rand -base64 32 | tr '/+' '_-'
```

在仓库根目录启动并检查服务。

```sh
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8080/api/health
```

打开 [面板](http://localhost:8080)，登录后在「AWS 凭证」绑定账户。默认仅监听本机 `8080`，公网访问由 HTTPS 反代提供。

## 使用

在「实例」勾选目标后，可批量设置限额、添加标签或执行实例操作。「开通实例」可查看批量记录和重试失败项。导出密码和私钥时需验证面板密码。

流量按 UTC 自然月估算。超限自动关机只处理身份已确认的实例。旧库中无法确认身份的限额仍保留，需在实例列表重新设置后生效。

## 更新与备份

在原 Compose 项目中更新。更新前备份 `ls_data` 数据卷中的 `/data/app.db`，并单独保存对应的 `.env`。运行中可用 [SQLite 在线备份](https://www.sqlite.org/backup.html) 生成一致的数据库副本。

升级曾使用仓库内密钥的部署时，先运行 `docker compose stop backend`。在 `.env` 中填写新的签名密钥、加密密钥和管理员密码，再执行轮换。命令会提示输入旧加密密钥。

```sh
docker compose build backend
docker compose run --rm --no-deps backend python -m app.rotate_secrets --reset-admin
docker compose up -d --build --wait
```

```sh
docker compose ps
docker compose logs --tail=100 backend frontend
```

## 本地开发

后端使用 Python 3.12，前端使用 Node.js 24。以下命令从仓库根目录执行，后端和前端分别在两个终端运行。

```sh
cd backend
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt pytest
DATABASE_URL=sqlite:///./dev.db .venv/bin/uvicorn app.main:app --env-file ../.env --reload
```

```sh
cd frontend
npm ci
npm run dev
```

Vite 代理 `/api` 到 `127.0.0.1:8000`。本地 API 文档在 [Swagger UI](http://127.0.0.1:8000/docs)。提交前从根目录运行检查。

```sh
(cd backend && .venv/bin/python -m pytest -q)
(cd frontend && npx tsc --noEmit && npm run build)
```
