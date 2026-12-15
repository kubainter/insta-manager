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
