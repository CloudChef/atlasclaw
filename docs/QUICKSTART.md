# AtlasClaw Quick Start Guide

**English** | [简体中文](QUICKSTART_CN.md)

This guide walks you through deploying and configuring **AtlasClaw** from scratch — from a fresh machine with **zero pre-configured LLM credentials** to a live multi-turn enterprise AI assistant.

---

## Overview: Zero-to-Conversation Workflow

AtlasClaw supports **tokenless startup**: you do **not** need to bind an LLM API key before starting the service.

```text
1. Start Service (0 LLM Tokens) ──► 2. Sign In to Web UI ──► 3. Add Model & Token + Test Connection ──► 4. Chat Immediately (No Restart)
```

- **Fresh Installations (Recommended)**: Deploy and start AtlasClaw first, sign in as an administrator, configure your model and API token in **Model Management (`#/models`)**, click **Test Connection**, and start chatting immediately without restarting the service.
- **Automated / GitOps Deployments (Optional)**: Pre-configuring models in `atlasclaw.json` or via environment variables continues to work out of the box; file-configured models appear as read-only entries alongside database-managed models.

---

## 1. Prerequisites

| Component | Minimum | Recommended | Notes |
|-----------|---------|-------------|-------|
| **OS** | Linux (RHEL / Rocky 8+, Ubuntu 22.04+, Debian 12+), macOS, Windows | Linux x86_64 / ARM64 LTS | Production recommended on Linux |
| **CPU / RAM** | 2 vCPU / 4 GB RAM | 4+ vCPU / 8+ GB RAM | Higher for heavy document skills |
| **Disk** | 20 GB SSD | 50+ GB SSD | Workspace, attachments, and logs |
| **Runtime** | Docker 24.0+ & Compose v2 **OR** Python 3.11+ | Docker Compose v2 / Python 3.11+ | Choose container or source/systemd mode |
| **Database** | SQLite (built-in) **OR** MySQL 8.0+ | MySQL 8.0+ (`utf8mb4`) for production | Alembic auto-migrates schema on startup |
| **Network** | Inbound TCP `8000` (or reverse-proxy `80/443`) | HTTPS via Nginx / Ingress | Outbound access to your chosen LLM endpoint |

---

## 2. Deploy & Start AtlasClaw (Choose One Path)

Choose **one** of the three deployment paths below. None of them require an LLM API key to start.

### Path A: One-Line Docker Quick Install (SQLite — Fastest)

Run the official installer on a Linux host with Docker and Docker Compose installed:

```bash
curl -fsSL https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/install.sh | sudo bash
```

By default, `install.sh`:
1. Creates `/opt/atlasclaw/{workspace,data,extensions}` and downloads `docker-compose.yml` + official extensions (`atlasclaw-providers`).
2. Generates `/opt/atlasclaw/workspace/atlasclaw.json` with `"tokens": []` (tokenless startup) and local admin authentication (`admin` / `admin` unless overridden).
3. Starts the container and waits for `http://localhost:8000/api/health` to become healthy.

> **Customizing initial admin credentials (recommended)**:
> ```bash
> curl -fsSL https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/install.sh \
>   | sudo ADMIN_USERNAME=admin ADMIN_PASSWORD='ChangeMe_StrongPass1!' JWT_SECRET_KEY="$(openssl rand -hex 32)" bash
> ```

---

### Path B: Docker Compose + MySQL 8.x (Enterprise Production)

1. **Create directories and MySQL password secrets**:

   ```bash
   sudo mkdir -p /opt/atlasclaw/{workspace,data,secrets,extensions/{providers,skills,channels}}
   cd /opt/atlasclaw

   printf '%s' "$(openssl rand -hex 16)" | sudo tee /opt/atlasclaw/secrets/mysql_root_password.txt >/dev/null
   MYSQL_APP_PASS="$(openssl rand -hex 16)"
   printf '%s' "$MYSQL_APP_PASS" | sudo tee /opt/atlasclaw/secrets/mysql_password.txt >/dev/null
   sudo chmod 600 /opt/atlasclaw/secrets/*.txt
   ```

2. **Download the Enterprise Compose file**:

   ```bash
   sudo curl -fsSL -o /opt/atlasclaw/docker-compose.yml \
     https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/docker-compose.enterprise.yml
   ```

3. **Create `/opt/atlasclaw/atlasclaw.env` and `/opt/atlasclaw/workspace/atlasclaw.json` (no LLM required at startup)**:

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

4. **Start MySQL and AtlasClaw**:

   ```bash
   cd /opt/atlasclaw
   sudo docker compose up -d
   ```

   On startup, AtlasClaw automatically runs `alembic upgrade head` to initialize all MySQL tables, creates the initial `admin` user, and boots in unconfigured model mode.

---

### Path C: Source / Linux `systemd` Deployment (SQLite or Host MySQL 8.0+)

1. **Clone repositories and create a Python 3.11+ virtual environment**:

   ```bash
   sudo mkdir -p /opt/atlasclaw/{workspace,data,logs,extensions}
   git clone https://github.com/CloudChef/atlasclaw.git /tmp/atlasclaw-src
   sudo cp -r /tmp/atlasclaw-src/{app,migrations,alembic.ini,requirements.txt} /opt/atlasclaw/

   # Optional: install official Providers, Skills, and Channels
   git clone https://github.com/CloudChef/atlasclaw-providers.git /tmp/atlasclaw-providers
   sudo mkdir -p /opt/atlasclaw/extensions/{providers,skills,channels}
   sudo cp -r /tmp/atlasclaw-providers/providers/* /opt/atlasclaw/extensions/providers/ 2>/dev/null || true
   sudo cp -r /tmp/atlasclaw-providers/skills/* /opt/atlasclaw/extensions/skills/ 2>/dev/null || true
   sudo cp -r /tmp/atlasclaw-providers/channels/* /opt/atlasclaw/extensions/channels/ 2>/dev/null || true

   python3.11 -m venv /opt/atlasclaw/env
   /opt/atlasclaw/env/bin/pip install --upgrade pip
   /opt/atlasclaw/env/bin/pip install -r /opt/atlasclaw/requirements.txt
   ```

2. **(If using MySQL 8.0+) Create the `atlasclaw` database**:

   ```sql
   CREATE DATABASE IF NOT EXISTS atlasclaw
     CHARACTER SET utf8mb4
     COLLATE utf8mb4_unicode_ci;

   CREATE USER IF NOT EXISTS 'atlasclaw'@'127.0.0.1' IDENTIFIED BY 'YourStrongMysqlPassword!';
   GRANT ALL PRIVILEGES ON atlasclaw.* TO 'atlasclaw'@'127.0.0.1';
   FLUSH PRIVILEGES;
   ```

3. **Create `/opt/atlasclaw/.env` and `/opt/atlasclaw/atlasclaw.json`**:

   `/opt/atlasclaw/.env` (`chmod 600`, generate secrets with `openssl rand -hex 32` and `openssl rand -base64 32`):
   ```ini
   ATLASCLAW_MYSQL_PASSWORD=YourStrongMysqlPassword!
   ATLASCLAW_ADMIN_PASSWORD=ChangeMe_StrongPass1!
   ATLASCLAW_JWT_SECRET=
   ATLASCLAW_ENCRYPTION_KEY=
   ```

   `/opt/atlasclaw/atlasclaw.json` (`chmod 600`) — **MySQL example** (for SQLite, replace `"database"` with `{"type": "sqlite", "sqlite": {"path": "/opt/atlasclaw/data/atlasclaw.db"}}`):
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

4. **Start directly (development) or register as a `systemd` service (production)**:

   **Development / foreground**:
   ```bash
   cd /opt/atlasclaw
   set -a && source /opt/atlasclaw/.env && set +a
   ATLASCLAW_CONFIG=/opt/atlasclaw/atlasclaw.json \
     /opt/atlasclaw/env/bin/uvicorn app.atlasclaw.main:app --host 0.0.0.0 --port 8000
   ```

   **Production `systemd` service** (`/etc/systemd/system/atlasclaw.service`):
   ```bash
   sudo useradd -r -m -d /opt/atlasclaw -s /sbin/nologin atlasclaw 2>/dev/null || true
   sudo chmod 755 /opt/atlasclaw /opt/atlasclaw/logs
   sudo chmod 600 /opt/atlasclaw/.env /opt/atlasclaw/atlasclaw.json
   sudo chown -R atlasclaw:atlasclaw /opt/atlasclaw
   # On RHEL / Rocky Linux with SELinux Enforcing, allow systemd to append to /opt/atlasclaw/logs:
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

   # Open port 8000 if firewalld is active
   sudo firewall-cmd --permanent --add-port=8000/tcp 2>/dev/null && sudo firewall-cmd --reload || true
   ```

---

## 3. Verify Service Health

Run a health check once the service starts:

```bash
curl -s http://localhost:8000/api/health
```

Expected response right after a fresh tokenless install:

```json
{
  "status": "healthy",
  "model_ready": false,
  "active_model_count": 0,
  "timestamp": "2026-12-16T08:00:00.000000+00:00"
}
```

- `"status": "healthy"` confirms the API server, workspace, authentication, and database migrations are up.
- `"model_ready": false` indicates no active LLM token is bound yet — ready for Web UI setup.

---

## 4. Configure Your First Model & API Token in the Web UI

1. **Sign In**:
   Open `http://<your-server-ip>:8000` in your browser and sign in with your initial administrator account (e.g., `admin`).

2. **Open Model Management**:
   - On the Chat welcome screen, you will see the **"No Active Model Configured"** guidance card. Click **"Configure Model & Token"** to jump straight to the creation form (`/models?setup=first`), **or**
   - Click **Model Management (`#/models`)** in the left sidebar and click **`+ Deploy New Model`**.

3. **Fill Out Core Model Parameters**:
   - **Provider**: Select a built-in provider preset (`OpenCode`, `OpenRouter`, `DeepSeek`, `OpenAI`, `Anthropic`, `Google Gemini`, `Qwen`, `ZhipuAI`, `Ollama`, `vLLM`) or `Custom`:
     - Built-in providers auto-fill the standard **Base URL** and **API Type**.
     - **Private / Non-Thinking LLM Deployments**: If you connect to a self-hosted OpenAI-compatible gateway or private model with deep thinking / reasoning disabled, select **`vLLM`**, **`Ollama`**, or **`Custom`** and enter your endpoint URL — AtlasClaw will connect cleanly without injecting reasoning-specific request fields.
   - **Model ID**:
     - Select from the pre-populated model dropdown (for `OpenCode` and `OpenRouter`, AtlasClaw also fetches the latest live catalog automatically), or choose **`Custom...`** to type any model identifier.
   - **API Key**:
     - Paste your provider API token (omitted only for keyless local `Ollama` / `vLLM` endpoints).
     - API keys are encrypted at rest (`enc:v1:...`) in the database and masked in all subsequent API responses and audit logs.
     - *(Optional)* If you uncheck **Active**, you can save an unbound model draft (`Token unbound`) first and bind the API token later.
   - **Capabilities (`Supports Vision`)**:
     - Enable **Vision** if this model supports image input and visual document inspection.

4. **Test Connection & Save**:
   - Click **`Test Connection`** at the bottom of the form to verify live connectivity and latency (e.g., `Connection successful! (128 ms)`).
   - Click **`Save`** (keeping **Active** checked).

5. **Immediate Activation (Zero Restart)**:
   - Your model is hot-loaded into AtlasClaw's runtime `TokenPool` immediately upon saving.
   - Re-checking `curl -s http://localhost:8000/api/health` will now return:
     ```json
     {
       "status": "healthy",
       "model_ready": true,
       "active_model_count": 1
     }
     ```

---

## 5. Start Conversations & Manage Governance

1. **Start Chatting**:
   Click **`← Back to Chat`** (or navigate to `/`). You can immediately run multi-turn conversations, upload documents/images, and invoke authorized Skills and Tools.

2. **Multi-Token Failover & Model Routing**:
   - **Multiple Models / Tokens**: Add multiple active models in `#/models` (with custom **Weight**). AtlasClaw's `DynamicTokenPolicy` automatically pins healthy tokens per session and fails over if an upstream token becomes unhealthy.
   - **Provider & Skill Model Policies (`#/providers`)**: Optionally bind specific enterprise Providers or Skills (such as vision-heavy audit workflows) to dedicated models via `CapabilityModelPolicy`.

3. **Users, Roles & Permissions (`#/admin/users`)**:
   - **Configuration Plane (RBAC Protected)**: Only administrators or roles explicitly granted `model_configs.*` / `tokens.*` permissions can view, create, test, edit, or delete model and token configurations.
   - **Conversation Plane**: Standard workspace users cannot view or modify API tokens, and automatically use the active models configured by administrators according to platform routing policies.

---

## 6. (Optional) Pre-Configuring Models in `atlasclaw.json`

For automated CI/CD or Infrastructure-as-Code setups, you can pre-configure one or more models directly in `atlasclaw.json` using `${ENV_VAR}` references:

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

- File-configured tokens load automatically on startup (`model_ready: true`) and appear in `#/models` as **Read only (`Configuration file`)** entries alongside any models added later through the Web UI (`Database`).
- If an environment variable placeholder (such as `${DEEPSEEK_API_KEY}`) is unset or left as `YOUR_API_KEY_HERE`, AtlasClaw logs a startup warning, skips that entry cleanly without crashing, and boots in unconfigured mode if no other active models exist.

---

## 7. Troubleshooting

| Symptom | Cause | Resolution |
|---------|-------|------------|
| Chat returns `503` / **"No Active Model Configured"** | No active model with a valid API key is enabled yet | Sign in as admin $\rightarrow$ go to `#/models` $\rightarrow$ bind an API key, check **Active**, click **Test Connection**, and **Save** |
| Private LLM gateway returns `400 Unknown parameter: reasoning_effort` or `enable_thinking` | Upstream gateway disables deep thinking and strictly rejects extra fields | Edit the model in `#/models` and set **Provider** to **`vLLM`** or **`Custom`** with your gateway's `base_url` |
| MySQL connection error on self-hosted MySQL without SSL | `database.mysql.tls` defaults to `true` | Set `"tls": false` under `database.mysql` in `atlasclaw.json` and restart AtlasClaw |
| `systemd` exits with `status=209/STDOUT` on RHEL / Rocky 9 | SELinux blocks `systemd` from opening `/opt/atlasclaw/logs/atlasclaw.log` | Run `sudo chmod 755 /opt/atlasclaw /opt/atlasclaw/logs` and `sudo chcon -R -t var_log_t /opt/atlasclaw/logs`, then `sudo systemctl restart atlasclaw` |
| Browser cannot reach `http://<server-ip>:8000` | Host firewall blocks TCP `8000` | Run `sudo firewall-cmd --permanent --add-port=8000/tcp && sudo firewall-cmd --reload` (or open security group port `8000`) |

---

## Further Reading

- [System Architecture](ARCHITECTURE.MD)
- [Provider Integration Guide](PROVIDER-GUIDE.MD)
- [Skill Authoring Guide](SKILL-GUIDE.MD)
- [IM Channel Integration Guide](CHANNEL-GUIDE.MD)
- [Embedded UI Integration](EMBED-INTEGRATION.md)
- [SmartCMP SaaS Integration Quick Start](QUICKSTART-SMARTCMP.md)
