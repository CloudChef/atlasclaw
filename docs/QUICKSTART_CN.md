# AtlasClaw 快速开始指南

[English](QUICKSTART.md) | **简体中文**

本文档介绍如何在一台全新环境上**从零开始部署和配置 AtlasClaw**——无需在启动服务前预先绑定大模型 Token，启动后通过 Web 控制台即可完成模型接入、连通性测试与多轮对话。

---

## 整体流程概览：零 Token 启动到开启对话

AtlasClaw 支持**无 Token 启动（Tokenless Startup）**，首次安装无需在配置文件中预置任何大模型 API Key：

```text
1. 启动服务（0 模型 Token） ──► 2. 管理员登录 Web UI ──► 3. 配置模型与 Token + 测试连接 ──► 4. 免重启立即开启对话
```

- **全新安装推荐流程**：先完成服务部署与启动 $\rightarrow$ 使用初始管理员账号登录 Web UI $\rightarrow$ 在 **「模型管理」（`#/models`）** 中选择提供商、填写 API Key 并点击 **「测试连接」** $\rightarrow$ 保存后**无需重启服务**即可直接开始对话。
- **自动化 / 存量配置兼容**：如果你习惯在 `atlasclaw.json` 或环境变量中预先配置 LLM，原有方式完全保持兼容；配置文件中的模型将在启动时自动加载，并在 `#/models` 页面中以「配置文件（只读）」形式与数据库模型并存生效。

---

## 1. 环境准备

| 组件 | 最低配置 | 推荐配置 | 说明 |
|------|----------|----------|------|
| **操作系统** | Linux（RHEL / Rocky 8+、Ubuntu 22.04+、Debian 12+）、macOS、Windows | Linux x86_64 / ARM64 LTS | 生产环境建议使用 Linux |
| **CPU / 内存** | 2 核 / 4 GB | 4+ 核 / 8+ GB | 启用复杂文档解析类技能时建议 8 GB+ |
| **磁盘空间** | 20 GB SSD | 50+ GB SSD | 用于存放工作区、会话附件与运行日志 |
| **运行环境** | Docker 24.0+ 与 Compose v2 **或** Python 3.11+ | Docker Compose v2 / Python 3.11+ | 容器部署或源码/`systemd` 部署二选一 |
| **数据库** | SQLite（内置）**或** MySQL 8.0+ | 生产环境推荐 MySQL 8.0+（`utf8mb4`） | 服务启动时 Alembic 自动完成建表与迁移 |
| **网络端口** | 开放入站 TCP `8000`（或反向代理 `80/443`） | Nginx / Ingress HTTPS | 出站可访问所选大模型 API 地址 |

---

## 2. 部署与启动服务（三选一）

以下三种部署方式任选其一，**启动阶段均无需配置任何大模型密钥**。

### 方式 A：Docker 一键脚本安装（SQLite —— 最快体验）

在已安装 Docker 与 Docker Compose 的 Linux 主机上执行：

```bash
curl -fsSL https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/install.sh | sudo bash
```

`install.sh` 默认会自动完成以下操作：
1. 创建 `/opt/atlasclaw/{workspace,data,extensions}` 目录，拉取 `docker-compose.yml` 与官方扩展包（`atlasclaw-providers`）。
2. 生成无预置模型的 `/opt/atlasclaw/workspace/atlasclaw.json`（`"tokens": []`）及本地管理员账号（默认 `admin` / `admin`）。
3. 启动容器并自动轮询 `http://localhost:8000/api/health` 直至健康检查通过。

> **生产建议：安装时自定义初始管理员密码与 JWT 密钥**：
> ```bash
> curl -fsSL https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/install.sh \
>   | sudo ADMIN_USERNAME=admin ADMIN_PASSWORD='ChangeMe_StrongPass1!' JWT_SECRET_KEY="$(openssl rand -hex 32)" bash
> ```

---

### 方式 B：Docker Compose + MySQL 8.x（企业级容器生产部署）

1. **创建部署目录与 MySQL 密钥文件**：

   ```bash
   sudo mkdir -p /opt/atlasclaw/{workspace,data,secrets,extensions/{providers,skills,channels}}
   cd /opt/atlasclaw

   printf '%s' "$(openssl rand -hex 16)" | sudo tee /opt/atlasclaw/secrets/mysql_root_password.txt >/dev/null
   MYSQL_APP_PASS="$(openssl rand -hex 16)"
   printf '%s' "$MYSQL_APP_PASS" | sudo tee /opt/atlasclaw/secrets/mysql_password.txt >/dev/null
   sudo chmod 600 /opt/atlasclaw/secrets/*.txt
   ```

2. **下载企业版 Compose 编排文件**：

   ```bash
   sudo curl -fsSL -o /opt/atlasclaw/docker-compose.yml \
     https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/docker-compose.enterprise.yml
   ```

3. **创建 `/opt/atlasclaw/atlasclaw.env` 与 `/opt/atlasclaw/workspace/atlasclaw.json`（无需配置 LLM）**：

   ```bash
   sudo tee /opt/atlasclaw/atlasclaw.env >/dev/null <<EOF
   ATLASCLAW_JWT_SECRET=$(openssl rand -hex 32)
   ATLASCLAW_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr -d '\n')
   EOF
   sudo chmod 600 /opt/atlasclaw/atlasclaw.env

   sudo tee /opt/atlasclaw/workspace/atlasclaw.json >/dev/null <<EOF
   {
     "workspace": {
       "path": "/app/workspace"
     },
     "database": {
       "type": "mysql",
       "mysql": {
         "host": "mysql",
         "port": 3306,
         "database": "atlasclaw",
         "user": "atlasclaw",
         "password": "${MYSQL_APP_PASS}",
         "charset": "utf8mb4",
         "tls": true
       }
     },
     "providers_root": "/app/extensions/providers",
     "skills_root": "/app/extensions/skills",
     "model": {
       "tokens": []
     },
     "auth": {
       "enabled": true,
       "provider": "local",
       "local": {
         "enabled": true,
         "default_admin_username": "admin",
         "default_admin_password": "ChangeMe_StrongPass1!"
       },
       "jwt": {
         "secret_key": "\${ATLASCLAW_JWT_SECRET}",
         "expires_minutes": 480
       }
     }
   }
   EOF
   sudo chmod 600 /opt/atlasclaw/workspace/atlasclaw.json
   ```

4. **启动 MySQL 与 AtlasClaw**：

   ```bash
   cd /opt/atlasclaw
   sudo docker compose up -d
   ```

   容器启动时会自动执行 `alembic upgrade head` 完成 MySQL 全量建表、创建默认管理员账号，并以「待配置模型模式」完成服务启动。

---

### 方式 C：源码 / Linux `systemd` 原生部署（支持 SQLite 或主机 MySQL 8.0+）

1. **拉取代码并初始化 Python 3.11+ 虚拟环境**：

   ```bash
   sudo mkdir -p /opt/atlasclaw/{workspace,data,logs,extensions}
   git clone https://github.com/CloudChef/atlasclaw.git /tmp/atlasclaw-src
   sudo cp -r /tmp/atlasclaw-src/{app,migrations,alembic.ini,requirements.txt} /opt/atlasclaw/

   # 可选：安装官方 Providers、Skills 与 IM Channels 扩展
   git clone https://github.com/CloudChef/atlasclaw-providers.git /tmp/atlasclaw-providers
   sudo mkdir -p /opt/atlasclaw/extensions/{providers,skills,channels}
   sudo cp -r /tmp/atlasclaw-providers/providers/* /opt/atlasclaw/extensions/providers/ 2>/dev/null || true
   sudo cp -r /tmp/atlasclaw-providers/skills/* /opt/atlasclaw/extensions/skills/ 2>/dev/null || true
   sudo cp -r /tmp/atlasclaw-providers/channels/* /opt/atlasclaw/extensions/channels/ 2>/dev/null || true

   python3.11 -m venv /opt/atlasclaw/env
   /opt/atlasclaw/env/bin/pip install --upgrade pip
   /opt/atlasclaw/env/bin/pip install -r /opt/atlasclaw/requirements.txt
   ```

2. **（使用 MySQL 8.0+ 时）创建 `atlasclaw` 数据库与账号**：

   ```sql
   CREATE DATABASE IF NOT EXISTS atlasclaw
     CHARACTER SET utf8mb4
     COLLATE utf8mb4_unicode_ci;

   CREATE USER IF NOT EXISTS 'atlasclaw'@'127.0.0.1' IDENTIFIED BY 'YourStrongMysqlPassword!';
   GRANT ALL PRIVILEGES ON atlasclaw.* TO 'atlasclaw'@'127.0.0.1';
   FLUSH PRIVILEGES;
   ```

3. **创建 `/opt/atlasclaw/.env` 与 `/opt/atlasclaw/atlasclaw.json`**：

   `/opt/atlasclaw/.env`（权限 `600`，密钥可用 `openssl rand -hex 32` 与 `openssl rand -base64 32` 生成）：
   ```ini
   ATLASCLAW_MYSQL_PASSWORD=YourStrongMysqlPassword!
   ATLASCLAW_ADMIN_PASSWORD=ChangeMe_StrongPass1!
   ATLASCLAW_JWT_SECRET=
   ATLASCLAW_ENCRYPTION_KEY=
   ```

   `/opt/atlasclaw/atlasclaw.json`（权限 `600`）—— **MySQL 配置示例**（若使用 SQLite，只需将 `"database"` 替换为 `{"type": "sqlite", "sqlite": {"path": "/opt/atlasclaw/data/atlasclaw.db"}}`）：
   ```json
   {
     "workspace": {
       "path": "/opt/atlasclaw/workspace"
     },
     "database": {
       "type": "mysql",
       "mysql": {
         "host": "127.0.0.1",
         "port": 3306,
         "database": "atlasclaw",
         "user": "atlasclaw",
         "password": "${ATLASCLAW_MYSQL_PASSWORD}",
         "charset": "utf8mb4",
         "tls": true
       }
     },
     "providers_root": "/opt/atlasclaw/extensions/providers",
     "skills_root": "/opt/atlasclaw/extensions/skills",
     "model": {
       "tokens": []
     },
     "auth": {
       "enabled": true,
       "provider": "local",
       "local": {
         "enabled": true,
         "default_admin_username": "admin",
         "default_admin_password": "${ATLASCLAW_ADMIN_PASSWORD}"
       },
       "jwt": {
         "secret_key": "${ATLASCLAW_JWT_SECRET}",
         "expires_minutes": 480
       }
     }
   }
   ```

4. **前台启动（开发调试）或注册 `systemd` 服务（生产常驻）**：

   **开发调试前台启动**：
   ```bash
   cd /opt/atlasclaw
   set -a && source /opt/atlasclaw/.env && set +a
   ATLASCLAW_CONFIG=/opt/atlasclaw/atlasclaw.json \
     /opt/atlasclaw/env/bin/uvicorn app.atlasclaw.main:app --host 0.0.0.0 --port 8000
   ```

   **生产环境 `systemd` 托管**（`/etc/systemd/system/atlasclaw.service`）：
   ```bash
   sudo useradd -r -m -d /opt/atlasclaw -s /sbin/nologin atlasclaw 2>/dev/null || true
   sudo chmod 755 /opt/atlasclaw /opt/atlasclaw/logs
   sudo chmod 600 /opt/atlasclaw/.env /opt/atlasclaw/atlasclaw.json
   sudo chown -R atlasclaw:atlasclaw /opt/atlasclaw
   # RHEL / Rocky Linux 开启 SELinux Enforcing 时，授权 systemd 写入日志目录：
   sudo chcon -R -t var_log_t /opt/atlasclaw/logs 2>/dev/null || true

   sudo tee /etc/systemd/system/atlasclaw.service >/dev/null <<'EOF'
   [Unit]
   Description=AtlasClaw Service
   After=network-online.target mysqld.service
   Wants=network-online.target

   [Service]
   Type=simple
   User=atlasclaw
   Group=atlasclaw
   WorkingDirectory=/opt/atlasclaw
   EnvironmentFile=/opt/atlasclaw/.env
   Environment=PYTHONUNBUFFERED=1
   Environment=ATLASCLAW_CONFIG=/opt/atlasclaw/atlasclaw.json
   ExecStart=/opt/atlasclaw/env/bin/uvicorn app.atlasclaw.main:app --host 0.0.0.0 --port 8000 --workers 1 --log-level info
   StandardOutput=append:/opt/atlasclaw/logs/atlasclaw.log
   StandardError=append:/opt/atlasclaw/logs/atlasclaw.log
   Restart=on-failure
   RestartSec=5
   LimitNOFILE=65535

   [Install]
   WantedBy=multi-user.target
   EOF

   sudo systemctl daemon-reload
   sudo systemctl enable --now atlasclaw

   # 若启用了 firewalld，放行 8000/tcp 端口
   sudo firewall-cmd --permanent --add-port=8000/tcp 2>/dev/null && sudo firewall-cmd --reload || true
   ```

---

## 3. 验证服务启动状态

服务启动后，执行健康检查接口验证运行状态：

```bash
curl -s http://localhost:8000/api/health
```

全新无 LLM 启动后的预期返回：

```json
{
  "status": "healthy",
  "model_ready": false,
  "active_model_count": 0,
  "timestamp": "2026-12-16T08:00:00.000000+00:00"
}
```

- `"status": "healthy"`：表示 API 服务、工作区、认证模块与数据库表迁移均已就绪。
- `"model_ready": false`：表示当前尚未绑定可用大模型，等待管理员在 Web UI 中完成首次配置。

---

## 4. 登录 Web UI 动态配置首个模型与 Token（免重启）

1. **登录控制台**：
   浏览器访问 `http://<服务器IP>:8000`，使用初始管理员账号（如 `admin`）登录。

2. **进入模型创建页**：
   - 登录后在对话首页会看到 **「尚未配置可用大模型」** 引导卡片，直接点击 **「前往配置模型与 Token」** 按钮即可自动跳转并展开新建模型表单（`/models?setup=first`）；
   - 或从左侧导航栏进入 **「模型管理」（`#/models`）**，点击右上角 **`+ 部署新模型`**。

3. **填写核心参数**：
   - **提供商（Provider）**：按需选择内置预设（`OpenCode`、`OpenRouter`、`DeepSeek`、`OpenAI`、`Anthropic`、`Google Gemini`、`Qwen`、`ZhipuAI`、`Ollama`、`vLLM`）或 `Custom（自定义）`：
     - 内置提供商会自动填充标准 **接口地址（Base URL）** 与 **API 类型**。
     - **私有化部署 / 禁用深度思考（Non-Thinking）模型选型提示**：如果客户现场使用的是自建 OpenAI 兼容网关或禁用了深度思考（Reasoning）的私有化模型，建议提供商优先选择 **`vLLM`**、**`Ollama`** 或 **`Custom`** 并填入网关地址，平台全链路不会注入任何推理扩展字段，兼容性最稳。
   - **模型 ID（Model ID）**：
     - 直接从下拉框选择预置模型（`OpenCode` 与 `OpenRouter` 还会自动拉取最新在线模型目录；其他云厂商填入 API Key 后也会自动拉取可用列表），或选择 **「自定义...」** 手动输入模型 ID。
   - **API 密钥（API Key）**：
     - 填入对应厂商的 API Token（本地无鉴权的 `Ollama` / `vLLM` 可留空）。
     - 密钥在数据库中以加密密文（`enc:v1:...`）落盘，后续接口查询与审计日志均全程脱敏。
     - *（可选）* 若暂时未拿到密钥，可取消勾选 **「启用模型」** 先保存为草稿（列表显示 `未绑定 Token`），后续再编辑补齐密钥并启用。
   - **模型能力（支持视觉 / Vision）**：
     - 若该模型支持图片理解与视觉文档审查，勾选开启 **Vision** 开关。

4. **测试连接并保存**：
   - 点击表单底部的 **「测试连接」**，实时校验连通性与响应耗时（例如：`连接成功！(128 ms)`）。
   - 确认勾选 **「启用模型」** 后，点击 **「保存」**。

5. **即时热生效（无需重启服务）**：
   - 保存成功后，模型与 Token 会立即热加载进运行时 `TokenPool`。
   - 再次检查 `curl -s http://localhost:8000/api/health`，状态已实时切换为就绪：
     ```json
     {
       "status": "healthy",
       "model_ready": true,
       "active_model_count": 1
     }
     ```

---

## 5. 开始首次对话与权限/策略治理

1. **开启多轮对话**：
   点击左上角 **「← 返回对话」**，即可直接进行多轮上下文问答、上传文档/图片分析，或通过 `/` 斜杠命令调用已授权的企业 Provider 与 Skill。

2. **多 Token 容灾与模型路由策略**：
   - **多模型负载均衡与自动故障转移**：在 `#/models` 中可添加多个启用状态的模型/Token（可配置 **权重 Weight**）。运行时 `DynamicTokenPolicy` 会按会话自动绑定健康 Token，并在上游异常时自动切换至备用健康 Token。
   - **Provider / Skill 专属模型策略（`#/providers`）**：可在「Provider 管理」中通过 `CapabilityModelPolicy` 为特定业务系统或需要视觉能力的 Skill 指定专属模型白名单与默认模型。

3. **用户与角色权限控制（`#/admin/users`）**：
   - **配置管理面（RBAC 受控）**：仅管理员或被授予 `model_configs.*` / `tokens.*` 权限的角色可以查看、新建、测试、修改或删除模型与 Token。
   - **会话使用面**：普通用户无法查看或修改底层 API Key，发起对话时自动按平台策略使用管理员已启用的模型池。

---

## 6. （可选）在 `atlasclaw.json` 中预先配置 LLM

对于 CI/CD 或基础设施即代码（IaC）自动化交付场景，仍可直接在 `atlasclaw.json` 中结合环境变量 `${ENV_VAR}` 预置一个或多个模型：

```json
{
  "model": {
    "primary": "deepseek-main",
    "selection_strategy": "health",
    "tokens": [
      {
        "id": "deepseek-main",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com",
        "api_key": "${DEEPSEEK_API_KEY}",
        "api_type": "openai",
        "priority": 100,
        "weight": 100
      }
    ]
  }
}
```

- 配置文件中的有效模型会在启动时直接进入 `TokenPool`（`model_ready: true`），并在 `#/models` 列表中以 **「配置文件（只读）」** 形式展示，与后续通过 Web UI 添加的 **「数据库」** 模型合并生效。
- 若环境变量尚未注入或仍为 `YOUR_API_KEY_HERE` 等模板占位符，服务启动时会自动打印 Warning 并跳过该条目，不会阻塞进程启动。

---

## 7. 常见问题排查（FAQ）

| 现象 | 原因 | 解决方法 |
|------|------|----------|
| 发起对话返回 `503` 或提示「尚未配置可用大模型」 | 当前没有任何处于「已启用」且已绑定有效 Token 的模型 | 使用管理员登录 $\rightarrow$ 进入 `#/models` $\rightarrow$ 填写 API Key、勾选「启用模型」，点击「测试连接」后保存 |
| 私有化大模型网关报错 `400 Unknown parameter: reasoning_effort` 或 `enable_thinking` | 客户网关禁用了深度思考并开启了严格参数白名单校验 | 在 `#/models` 编辑该模型，将「提供商」改为 **`vLLM`** 或 **`Custom`** 并填写网关 `base_url` |
| 连接自建未开启 SSL 的 MySQL 失败 | `database.mysql.tls` 默认开启 TLS 协商 | 在 `atlasclaw.json` 的 `database.mysql` 下显式设置 `"tls": false` 并重启服务 |
| RHEL / Rocky 9 下 `systemd` 启动报 `status=209/STDOUT` | SELinux 阻止 `systemd` 写入 `/opt/atlasclaw/logs/atlasclaw.log` | 执行 `sudo chmod 755 /opt/atlasclaw /opt/atlasclaw/logs` 与 `sudo chcon -R -t var_log_t /opt/atlasclaw/logs` 后重启服务 |
| 宿主机外浏览器无法打开 `http://<服务器IP>:8000` | 防火墙或安全组未放行 `8000/tcp` | 执行 `sudo firewall-cmd --permanent --add-port=8000/tcp && sudo firewall-cmd --reload` 或放行云主机安全组端口 |

---

## 延伸阅读

- [系统架构说明](ARCHITECTURE.MD)
- [Provider 扩展开发指南](PROVIDER-GUIDE.MD)
- [Skill 技能编写指南](SKILL-GUIDE.MD)
- [企业 IM 渠道接入指南（飞书 / 钉钉 / 企业微信）](CHANNEL-GUIDE.MD)
- [嵌入式页面集成规范](EMBED-INTEGRATION.md)
- [SmartCMP SaaS 集成快速开始](QUICKSTART-SMARTCMP.md)
