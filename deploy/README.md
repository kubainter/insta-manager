# Production Deployment

This repository is public. Operator-specific infrastructure, credentials, hostnames, schedules, firewall rules, and recovery procedures are intentionally maintained outside the public tree.

Public-safe expectations:
- Linux server with Python 3.12, a reverse proxy terminating TLS, and a process supervisor such as systemd.
- Production dependencies installed from the locked production requirements.
- Application secrets loaded from an untracked environment file; never commit `.env`.
- CI must be green before deployment; deployment should be idempotent and reversible.
- Operator runbooks, host details, and recovery steps live in the maintainer's private documentation, not in this repository.