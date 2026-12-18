# Insta Manager — Production VPS Deployment Runbook (GCP Always Free `e2-micro`)

Target: dedicated **Google Cloud Always Free `e2-micro`** instance (physically isolated from the Oracle BoteX VPS so night-time BoteX loops and Insta Manager never share CPU/RAM or per-IP LLM/BGG rate limits).

---

## 1. GCP Instance & Firewall Checklist

1. **Billing Alert**: Set a `$5/month` GCP Billing Alert before creating resources.
2. **Compute Engine VM**:
   - Region: **`us-east1`** (South Carolina — Always Free eligible; also `us-west1` or `us-central1`).
   - Machine type: **`e2-micro`** (2 vCPU shared, 1 GB RAM).
   - Boot disk: **Debian 12 (Bookworm) minimal**, explicitly switch disk type from *Balanced* to **`30 GB Standard persistent disk`** (Always Free limit).
3. **Firewall Rules (VPC)**:
   - Allow `TCP 80` and `TCP 443` from `0.0.0.0/0` (Caddy automatic Let's Encrypt TLS).
   - Restrict `TCP 22` (SSH) to your IP or use GCP IAP (`gcloud compute ssh --tunnel-through-iap`).
   - **NEVER expose port `8010`** — Uvicorn binds strictly to `127.0.0.1:8010`.
4. **DNS**:
   - Create a DNS `A` record (e.g. `insta.example.com`) pointing to the VM's external IP.

---

## 2. Base OS Setup & 2 GB Swapfile

SSH into the VM as a sudo user:

```bash
# 2 GB swapfile (essential on 1 GB RAM e2-micro for OpenCV/Pillow peaks)
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# System packages (Python 3.12+, Caddy v2, age, sqlite3, fail2ban)
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip sqlite3 age rclone fail2ban debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt-get update && sudo apt-get install -y caddy
```

---

## 3. Application User, Directories & Python Env

```bash
sudo useradd --system --home-dir /opt/insta-manager --shell /usr/sbin/nologin insta
sudo mkdir -p /opt/insta-manager /var/lib/insta-manager /var/backups/insta-manager /etc/insta-manager
sudo chown -R insta:insta /opt/insta-manager /var/lib/insta-manager /var/backups/insta-manager

# Copy application code into /opt/insta-manager (e.g. via rsync/scp)
# Install production-only dependencies (NO Playwright / 450 MB Chromium)
sudo -u insta python3 -m venv /opt/insta-manager/.venv
sudo -u insta /opt/insta-manager/.venv/bin/pip install --upgrade pip
sudo -u insta /opt/insta-manager/.venv/bin/pip install -r /opt/insta-manager/requirements-prod.txt
```

---

## 4. Secrets & Key Generation

Generate high-entropy secrets locally or on the VPS and store a copy in your password manager:

```bash
# Operator token (>=32 chars)
python3 -c "import secrets; print('OPERATOR_API_TOKEN=' + secrets.token_urlsafe(36))"

# Agent token (>=32 chars, distinct from operator)
python3 -c "import secrets; print('AGENT_API_TOKEN=' + secrets.token_urlsafe(36))"

# Social credential vault master key (Fernet)
/opt/insta-manager/.venv/bin/python -c "from cryptography.fernet import Fernet; print('SOCIAL_VAULT_KEY=' + Fernet.generate_key().decode())"

# Backup encryption keypair (age)
age-keygen -o ~/insta-backup-private.key
# Copy the `age1...` public key into BACKUP_AGE_RECIPIENT; move private key offline to password manager!
```

Create `/etc/insta-manager/insta.env` from `deploy/.env.deploy.example`:

```bash
sudo cp /opt/insta-manager/deploy/.env.deploy.example /etc/insta-manager/insta.env
sudo chown insta:insta /etc/insta-manager/insta.env
sudo chmod 0600 /etc/insta-manager/insta.env
sudo nano /etc/insta-manager/insta.env
```

---

## 5. Migrate Existing Data from Windows Desktop

Copy local state (never copy `.env` directly; use `/etc/insta-manager/insta.env`):

```bash
# From Windows (PowerShell/OpenSSH):
scp publisher.db user@<vps>:/tmp/publisher.db
scp -r assets/uploads exports data/persona.json data/bgg_collection.csv user@<vps>:/tmp/insta_migrate/

# On VPS:
sudo mv /tmp/publisher.db /var/lib/insta-manager/publisher.db
sudo cp -r /tmp/insta_migrate/uploads/* /opt/insta-manager/assets/uploads/
sudo cp -r /tmp/insta_migrate/exports/* /opt/insta-manager/exports/
sudo cp /tmp/insta_migrate/persona.json /tmp/insta_migrate/bgg_collection.csv /opt/insta-manager/data/
sudo chown -R insta:insta /var/lib/insta-manager /opt/insta-manager/assets /opt/insta-manager/exports /opt/insta-manager/data
rm -rf /tmp/insta_migrate
```

---

## 6. Enable Systemd Service, Caddy & Encrypted Backups

```bash
# App service
sudo cp /opt/insta-manager/deploy/insta-manager.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now insta-manager.service
sudo systemctl status insta-manager.service

# Caddy TLS reverse proxy (edit domain name first!)
sudo cp /opt/insta-manager/deploy/Caddyfile.example /etc/caddy/Caddyfile
sudo nano /etc/caddy/Caddyfile
sudo systemctl reload caddy

# Daily encrypted backup timer
sudo chmod +x /opt/insta-manager/deploy/backup_encrypted.sh
sudo cp /opt/insta-manager/deploy/insta-backup.service /opt/insta-manager/deploy/insta-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now insta-backup.timer
```

### 6.1 systemd drop-in overrides (`vps-overrides.conf`)

The live VPS keeps deployment-specific values in a drop-in so the tracked
unit file stays generic:

```ini
# /etc/systemd/system/insta-manager.service.d/vps-overrides.conf
[Service]
EnvironmentFile=
Environment=DEPLOYMENT_MODE=public
Environment=PUBLIC_APP_ORIGIN=https://<your-domain>
Environment=MEDIA_PUBLIC_BASE_URL=https://<your-domain>
Environment=PUBLISHER_DB=/var/lib/insta-manager/publisher.db
Environment=PUBLISHER_EXPORT_DIR=/opt/insta-manager/exports
Environment=DEVIN_LOCAL_ENABLED=0
Environment=AGY_ENABLED=0
Environment=CUSTOM_MCP_ENABLED=0
Environment=LLM_PROVIDER_CHAIN=botex_cloud,openrouter,openai,anthropic,ollama
```

Apply with `sudo systemctl edit insta-manager` (creates
`override.conf`) or by writing the file above directly, then
`sudo systemctl daemon-reload && sudo systemctl restart insta-manager`.

**Warnings:**

- `Environment=` lines here **override** values from
  `/etc/insta-manager/insta.env` for the same variable — the drop-in wins.
  `LLM_PROVIDER_CHAIN` in particular must stay in sync with the provider
  set compiled into `services/llm_copywriter_impl.py`; a stale list that
  omits `botex_cloud` silently disables the provider even though
  `BOTEX_CLOUD_*` env vars are set (the health probe still reports it
  green — it probes every provider regardless of chain order).
- The local-agent disables (`DEVIN_LOCAL_ENABLED=0` etc.) are leftovers
  from before plan 034 removed those providers; they are harmless no-ops
  now and can be deleted.
- Verify effective config any time with `sudo systemctl cat insta-manager`
  — it prints the main unit plus every drop-in in merge order.

---

## 7. Encrypted Restore & Rollback Runbook

```bash
# Decrypt archive using your offline age private key
age -d -i ~/insta-backup-private.key /var/backups/insta-manager/insta-manager-<STAMP>.tar.gz.age \
  | tar -xz -C /tmp/restore

# Stop service, restore DB & media, restart
sudo systemctl stop insta-manager.service
sudo cp /tmp/restore/publisher.db.bak /var/lib/insta-manager/publisher.db
sudo cp -r /tmp/restore/assets/uploads/* /opt/insta-manager/assets/uploads/
sudo cp -r /tmp/restore/exports/* /opt/insta-manager/exports/
sudo cp -r /tmp/restore/data/* /opt/insta-manager/data/
sudo chown -R insta:insta /var/lib/insta-manager /opt/insta-manager/assets /opt/insta-manager/exports /opt/insta-manager/data
sudo systemctl start insta-manager.service
rm -rf /tmp/restore
```

---

## 8. Phase D — Deploy Rehearsal Checklist

- [ ] Fresh Linux VM/container/WSL installed strictly following Sections 2–6.
- [ ] Unauthenticated `GET /api/kanban`, `/assets/...`, `/exports/...`, `/api/health/services` return `401`; `/docs` and `/openapi.json` return `404`.
- [ ] Standard HTML login form unlocks UI with `HttpOnly; Secure; SameSite=Lax` cookie; wrong password shows inline error and 6th attempt returns `429`.
- [ ] `AGENT_API_TOKEN` logs in as `TRYB ASYSTENTA`, receives `403` on approve/publish/schedule/meta/health, and is revoked immediately via `Dostęp Asystenta: Wstrzymany`.
- [ ] `deploy/backup_encrypted.sh` produces `.age` archive excluding `vault.key` and restores cleanly per Section 7.
- [ ] Rehearsal date: _pending operator Linux/VPS rehearsal_.

### 8.1 Security headers

The application sets defense-in-depth headers itself so they survive proxy/tunnel changes: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Permissions-Policy: geolocation=(), microphone=(), camera=()`. In `DEPLOYMENT_MODE=public` it also sets `Strict-Transport-Security: max-age=15552000`; local loopback development intentionally omits HSTS.

Cloudflare Response Header Transform Rules may set the same values; same-value duplicates are harmless, although edge rules can be left as the outer enforcement layer. One-shot media responses keep their stricter sandbox `Content-Security-Policy`, which the app never overwrites.

CSP for the application shell remains edge-owned while it is validated: run Cloudflare `Content-Security-Policy-Report-Only`, browse every view while logged in, review browser-console CSP reports, then enforce by renaming the header to `Content-Security-Policy` in the edge rule.

---

## 9. Continuous Deployment (GitHub Actions → VPS, batched 2×/day)

Model: merges accumulate on `main`; a scheduled workflow (`.github/workflows/deploy.yml`, cron `05:23`/`17:23` UTC + manual `workflow_dispatch`) SSHes into the VM and runs `deploy/deploy.sh`. The script is idempotent (no-op when already current), fast-forward-only, gates on the latest green `ci.yml` run on `main`, snapshots the DB before every deploy, and auto-rolls back to the previous commit if the post-restart health check fails. Secrets stay in `/etc/insta-manager/insta.env` and are never touched.

### 9.1 One-time server preparation

```bash
# a) git must exist on the VM
sudo apt-get install -y git

# b) Convert /opt/insta-manager into a git working copy.
#    Runtime state survives because data/, exports/, assets/uploads/,
#    assets/covers/ and *.db are gitignored — only tracked files are synced.
cd /opt/insta-manager
sudo git init --object-format=sha256 .
sudo git remote add origin git@github.com:kubainter/insta-manager.git
sudo -u <deployuser> git fetch origin main
sudo -u <deployuser> git checkout -f main   # overwrites tracked files with origin/main, keeps ignored runtime state

# c) Ownership model: the SSH deploy user owns the code tree (incl. .venv) so
#    `git pull`/`pip install` work without root; the insta service user keeps
#    ownership of ONLY the writable runtime dirs. The service reads code
#    world-readable (default umask) — this also means insta cannot modify its
#    own code, which is a hardening bonus.
sudo chown -R <deployuser>:<deployuser> /opt/insta-manager
sudo chown -R insta:insta /opt/insta-manager/assets/uploads /opt/insta-manager/assets/covers \
  /opt/insta-manager/exports /opt/insta-manager/data

# d) Deploy user needs write access to the backup dir for pre-deploy snapshots
sudo chgrp <deployuser> /var/backups/insta-manager
sudo chmod g+w /var/backups/insta-manager

# e) Scoped passwordless sudo — exactly two commands.
#    Verify paths first: `which systemctl sqlite3` (Debian 12: /usr/bin/...).
#    The sqlite3-as-insta rule exists because publisher.db is a WAL database:
#    even reading it requires write access to the -wal/-shm sidecars, which
#    only the insta user has. This does not widen the effective blast radius —
#    anyone who can edit the application code already controls what insta runs.
sudo tee /etc/sudoers.d/insta-deploy <<'EOF'
<deployuser> ALL=(root) NOPASSWD: /usr/bin/systemctl restart insta-manager
<deployuser> ALL=(insta) NOPASSWD: /usr/bin/sqlite3
EOF
sudo chmod 0440 /etc/sudoers.d/insta-deploy
sudo visudo -c -f /etc/sudoers.d/insta-deploy
```

### 9.2 Two separate keypairs — do not confuse them

1. **Server → GitHub (repo read)**: the repo is private, so the VM needs read access. Generate a key on the VM as the deploy user (`ssh-keygen -t ed25519 -f ~/.ssh/insta_repo_key -N ''`), add the **public** key in GitHub → repo *Settings → Deploy keys* (read-only), and point the repo remote at it:
   ```bash
   printf 'Host github.com-insta\n  HostName github.com\n  IdentityFile ~/.ssh/insta_repo_key\n  IdentitiesOnly yes\n' >> ~/.ssh/config
   cd /opt/insta-manager && git remote set-url origin git@github.com-insta:kubainter/insta-manager.git
   ```
2. **GitHub Actions → server (SSH deploy auth)**: generate a fresh keypair **locally** (`ssh-keygen -t ed25519 -f insta_deploy_gh -N ''`), append the **public** key to `/home/<deployuser>/.ssh/authorized_keys` on the VM, and store the **private** key in the `DEPLOY_SSH_KEY` GitHub secret. Never reuse your personal SSH key.

### 9.3 GitHub repository secrets (Settings → Secrets and variables → Actions)

| Secret | Value |
|---|---|
| `DEPLOY_HOST` | VM external IP or DNS name |
| `DEPLOY_USER` | SSH deploy user on the VM |
| `DEPLOY_SSH_KEY` | private key from keypair (2) above |
| `DEPLOY_KNOWN_HOSTS` | output of `ssh-keyscan -p 22 <host>` (pinned host keys — no TOFU) |
| `DEPLOY_PORT` | optional, defaults to `22` |

### 9.4 Firewall / SSH exposure decision

The VPC rule from Section 1 restricts TCP 22 to your IP — GitHub-hosted runners use broad, rotating IP ranges, so pick one:

- **Pragmatic (recommended here)**: allow TCP 22 from `0.0.0.0/0`, enforce key-only auth (`PasswordAuthentication no`, `PermitRootLogin no` in `/etc/ssh/sshd_config`), keep fail2ban enabled. This is the standard exposure for small VPSes.
- **Stricter**: GCP IAP TCP forwarding — runners can't use it without a GCP service account and extra wiring; only worth it if the threat model changes.

### 9.5 First activation & testing

```bash
# On the VM — dry test of the script itself (should print "already up to date" or deploy):
bash /opt/insta-manager/deploy/deploy.sh

# Then in GitHub: Actions → Deploy → Run workflow (workflow_dispatch).
# Watch the job log; it prints OLD -> NEW SHAs and the health gate result.
```

### 9.6 Operational notes

- **Windows are batched on purpose**: several merges ship in one deploy. Use *Run workflow* manually when you don't want to wait for the next window.
- **CI gate**: if the latest `ci.yml` run on `main` is still in progress, the window skips quietly (next window picks it up); if it failed, the deploy refuses loudly.
- **Rollback semantics**: rollback is code-only (`git reset --hard` to the pre-deploy SHA + restart). Schema migrations are additive-only, so old code keeps working against the newer DB. Never drop/retype columns without a dedicated migration plan — that rule is what keeps rollback safe. The `predeploy-*.db` snapshot is the manual escape hatch.
- **Failure notifications**: GitHub emails the workflow actor on failed scheduled runs. For push-style alerts, wire a failure step into `ALERT_WEBHOOK_URL` later.
- **GitHub cron caveats**: scheduled runs can start minutes late under load, and GitHub auto-disables schedules in repos with 60 days of inactivity (irrelevant while the repo is active).
- **Changing cadence**: edit the single `cron:` line in `.github/workflows/deploy.yml`.
