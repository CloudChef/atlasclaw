# AtlasClaw Enterprise Deployment Guide

This guide describes how to deploy AtlasClaw Enterprise Edition using Docker images with MySQL support, high availability, and OIDC authentication.

## Prerequisites

### System Requirements

| Component | Minimum | Recommended |
|-----------|---------|-------------|
| CPU | 2 cores | 4+ cores |
| RAM | 4 GB | 8+ GB |
| Disk | 20 GB SSD | 100+ GB SSD |
| OS | Linux (CentOS Stream 9+, RHEL 8+, Ubuntu 22.04+, Debian 12+) | Latest LTS |

### Required Software

- **Docker Engine** 24.0 or higher
- **Docker Compose** 2.0 or higher (included as Docker plugin)

### Install Docker

**CentOS Stream 9 / RHEL 8+ / RHEL 9:**
```bash
sudo dnf -y install dnf-plugins-core

# CentOS Stream 9:
sudo dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
# RHEL 8 / RHEL 9:
# sudo dnf config-manager --add-repo https://download.docker.com/linux/rhel/docker-ce.repo

sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
```

**Ubuntu 22.04+ / Debian 12+:**
```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

# For Debian, replace "ubuntu" with "debian" in the URLs above and below
sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
EOF

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

**Verify Installation:**
```bash
docker --version
docker compose version
```

---

## Quick Start

### 1. Create Deployment Directory

```bash
mkdir -p /opt/atlasclaw/{workspace,data,secrets,extensions/{providers,skills,channels}}
cd /opt/atlasclaw
```

**Directory Structure:**

```
/opt/atlasclaw/
├── docker-compose.yml      # Docker Compose orchestration file
├── secrets/                # MySQL passwords
│   ├── mysql_root_password.txt
│   └── mysql_password.txt
├── workspace/              # Configuration, optional file logs, user data
│   └── atlasclaw.json      # Main configuration file
├── data/                   # Database runtime data
└── extensions/
    ├── providers/          # Provider extensions
    ├── skills/             # Custom skills
    └── channels/           # Custom channels
```

### 2. Download Compose File

```bash
curl -o docker-compose.yml https://raw.githubusercontent.com/CloudChef/atlasclaw/main/build/docker-compose.enterprise.yml
```

### 3. Download Extensions (Optional)

Download providers, skills, and channels from the official repository:

```bash
cd /opt/atlasclaw/extensions

# Download and extract the repository (no git required)
curl -L -o atlasclaw-providers.zip https://github.com/CloudChef/atlasclaw-providers/archive/refs/heads/main.zip
unzip atlasclaw-providers.zip
mv atlasclaw-providers-main src
rm atlasclaw-providers.zip

# Copy providers (optional)
cp -r src/providers/* ./providers/ 2>/dev/null || true

# Copy skills (optional)
cp -r src/skills/* ./skills/ 2>/dev/null || true

# Copy channels (optional)
cp -r src/channels/* ./channels/ 2>/dev/null || true

# Remove source directory
rm -rf src
```

**Note:** Extensions are optional. AtlasClaw will start successfully even without any extensions installed.

### 4. Configure LLM Model (Optional Before Startup)

> **See Also**: [Quick Start Guide (English)](../docs/QUICKSTART.md) | [快速开始指南 (简体中文)](../docs/QUICKSTART_CN.md)

AtlasClaw supports **tokenless startup** — you do **not** have to bind an LLM token before starting the service. Models and tokens can be configured via:
- **Web UI (`#/models`, Recommended for fresh installs)** — start with `"tokens": []`, sign in as administrator, test connection, and save for immediate hot activation without restarting.
- **Configuration file (`atlasclaw.json`)** — optional pre-configuration for automated / GitOps deployments.

#### Supported LLM Providers

| Provider | Model Example | base_url | api_type |
|----------|---------------|----------|----------|
| OpenCode | deepseek-v4.1-flash | https://opencode.ai/zen/go/v1 | openai |
| DeepSeek | deepseek-chat | https://api.deepseek.com | openai |
| OpenAI | gpt-4o | https://api.openai.com/v1 | openai |
| Moonshot (Kimi) | kimi-k2.5 | https://api.moonshot.cn/v1 | openai |

### 5. Create MySQL and Runtime Secrets

Create MySQL password files and `/opt/atlasclaw/atlasclaw.env` (required at startup):

```bash
echo "your-mysql-root-password" > /opt/atlasclaw/secrets/mysql_root_password.txt
echo "your-mysql-password" > /opt/atlasclaw/secrets/mysql_password.txt
chmod 600 /opt/atlasclaw/secrets/*.txt

cat > /opt/atlasclaw/atlasclaw.env <<EOF
ATLASCLAW_JWT_SECRET=$(openssl rand -hex 32)
ATLASCLAW_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr -d '\n')
EOF
chmod 600 /opt/atlasclaw/atlasclaw.env
```

### 6. Create Configuration

Create `/opt/atlasclaw/workspace/atlasclaw.json`:

```json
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
      "password": "your-mysql-password",
      "charset": "utf8mb4"
    }
  },
  "providers_root": "/app/extensions/providers",
  "skills_root": "/app/extensions/skills",
  "channels_root": "/app/extensions/channels",
  "model": {
    "fallbacks": [],
    "temperature": 0.2,
    "tokens": []
  },
  "auth": {
    "provider": "oidc",
    "jwt": {
      "secret_key": "${ATLASCLAW_JWT_SECRET}",
      "expires_minutes": 480
    },
    "oidc": {
      "issuer": "https://auth.your-company.com",
      "client_id": "atlasclaw-client",
      "client_secret": "your-client-secret",
      "redirect_uri": "https://atlasclaw.your-company.com/api/auth/callback"
    }
  }
}
```

**Configuration Notes:**

1. **`model.tokens` may be `[]` on initial startup** — after logging into the Web UI, navigate to **Model Management (`#/models`)** to add and test your first model & API key without restarting.
2. **Optional pre-configured tokens**: If you prefer pre-configuring `model.tokens` in `atlasclaw.json`, replace any placeholder API key with a real key (or `${ENV_VAR}`). Unresolved placeholders are skipped with a warning on startup.
3. **`providers_root`**, **`skills_root`**, and **`channels_root`** should be set to `/app/extensions/providers`, `/app/extensions/skills`, `/app/extensions/channels`
4. `workspace.path` should use container path `/app/workspace`
5. MySQL host is `mysql` (service name in docker-compose)

**Optional example with pre-configured API key in `atlasclaw.json`:**
```json
{
  "model": {
    "primary": "deepseek-main",
    "tokens": [
      {
        "id": "deepseek-main",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com",
        "api_key": "sk-abc123xyz...",
        "api_type": "openai"
      }
    ]
  }
}
```

Set proper permissions:
```bash
chmod 600 /opt/atlasclaw/workspace/atlasclaw.json
```

### 7. Start AtlasClaw

```bash
cd /opt/atlasclaw
docker compose up -d
```

### 8. Run Database Migrations

```bash
docker compose exec atlasclaw alembic upgrade head
# If upgrading from a release that used the legacy default encryption key:
docker compose run --rm atlasclaw python -m app.atlasclaw.db.reencrypt_secrets --apply
```

### 9. Verify Deployment

```bash
curl http://localhost:8000/api/health
```

Expected response (before configuring your first model in `#/models`):
```json
{"status": "healthy", "model_ready": false, "active_model_count": 0, "timestamp": "2026-12-16T08:00:00+00:00"}
```

Access the web UI at: `http://your-server-ip:8000` (sign in and visit `#/models` to configure and test your LLM token).

---

## Enterprise Edition

- **Image**: `registry.cn-shanghai.aliyuncs.com/atlasclaw/atlasclaw-official:latest`
- **Features**: MySQL support, multi-container, high availability, OIDC authentication
- **Best for**: Production, large organizations

### Pull Image Manually

```bash
docker pull registry.cn-shanghai.aliyuncs.com/atlasclaw/atlasclaw-official:latest
```

---

## Optional: Skills & Channels Configuration

Skills and channels in `/opt/atlasclaw/extensions/` are automatically loaded on startup.

### Skill Structure

**Markdown Skill:**
```
/opt/atlasclaw/extensions/skills/
└── deployment/
    ├── SKILL.md             # Skill definition
    ├── requirements.txt     # Dependencies (optional)
    └── scripts/
        └── deploy.sh        # Helper scripts (optional)
```

**Executable Skill:**
```
/opt/atlasclaw/extensions/skills/
└── monitoring/
    ├── __init__.py
    ├── skill.py             # Python implementation
    ├── requirements.txt     # Dependencies
    └── config.json
```

To restrict available skills, edit `/opt/atlasclaw/workspace/atlasclaw.json`:

```json
{
  "security": {
    "allowed_tools": ["deployment.deploy_k8s", "monitoring.check_health"]
  }
}
```

### Channel Configuration

Add to `/opt/atlasclaw/workspace/atlasclaw.json`:

```json
{
  "channels": {
    "slack-bot": {
      "type": "slack",
      "config": {
        "token": "xoxb-your-bot-token",
        "signing_secret": "your-signing-secret"
      }
    }
  }
}
```

### Reload Extensions

```bash
# Reload without restart
docker compose exec atlasclaw atlasclaw reload all

# Or restart
docker compose restart atlasclaw
```

### Verifying Extensions

Check loaded extensions:

```bash
# List providers
curl http://localhost:8000/api/providers

# List skills
curl http://localhost:8000/api/skills

# List channels
curl http://localhost:8000/api/channels
```

---

## Operations

### View Logs

```bash
docker compose logs -f atlasclaw
```

Execution and runtime logs are emitted to stdout/stderr by default. Use
`docker compose logs` for container deployments. The standard Compose file uses
Docker's `json-file` log driver with `max-size=100m` and `max-file=10`; the
mounted `workspace/logs/` directory is only used when you add an explicit
file-log sink.

### Stop Services

```bash
docker compose down
```

### Update to Latest Version

```bash
# Pull latest images
docker compose pull

# Restart services
docker compose up -d

# Run migrations
docker compose exec atlasclaw alembic upgrade head
```

### Backup

```bash
# Backup database
docker exec atlasclaw-mysql mysqldump -u root -p atlasclaw > atlasclaw-db-$(date +%Y%m%d).sql

# Backup files
tar -czf atlasclaw-backup-$(date +%Y%m%d).tar.gz /opt/atlasclaw/data /opt/atlasclaw/workspace
```

---

## Configuration Reference

### LLM Provider

```json
{
  "model": {
    "primary": "deepseek-main",
    "tokens": [
      {
        "id": "deepseek-main",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com",
        "api_key": "your-api-key"
      }
    ]
  }
}
```

### Authentication (OIDC/OAuth2)

```json
{
  "auth": {
    "provider": "oidc",
    "jwt": {
      "secret_key": "${ATLASCLAW_JWT_SECRET}",
      "expires_minutes": 480
    },
    "oidc": {
      "issuer": "https://auth.company.com",
      "client_id": "your-client-id",
      "client_secret": "your-client-secret"
    }
  }
}
```

---

## Troubleshooting

### Container Won't Start

```bash
# Check logs
docker compose logs atlasclaw

# Verify config syntax
docker run --rm -v /opt/atlasclaw/workspace/atlasclaw.json:/app/atlasclaw.json:ro registry.cn-shanghai.aliyuncs.com/atlasclaw/atlasclaw-official:latest python -c "import json; json.load(open('/app/atlasclaw.json'))"
```

### Providers Not Loading

```bash
# Check providers directory exists
ls -la /opt/atlasclaw/extensions/providers/

# Verify providers_root in config
cat /opt/atlasclaw/workspace/atlasclaw.json | grep -A 1 providers_root
```

### Database Connection Failed

```bash
# Check MySQL container
docker compose ps mysql
docker compose logs mysql

# Test MySQL connection
docker compose exec mysql mysql -u atlasclaw -p -e "SELECT 1"
```

### Port Already in Use

Edit `docker-compose.yml`:

```yaml
ports:
  - "8080:8000"  # Change 8080 to your preferred port
```

### Permission Denied

```bash
chmod 600 /opt/atlasclaw/workspace/atlasclaw.json
chmod 600 /opt/atlasclaw/secrets/*.txt
chown -R $(id -u):$(id -g) /opt/atlasclaw/data
```

---

## Support

For technical support, contact your AtlasClaw representative or refer to the full documentation at [docs link].
