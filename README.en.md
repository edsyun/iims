# IIMS — Intelligent Inspection Management System

[![CI](https://github.com/edsyun/iims/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/edsyun/iims/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![Release](https://img.shields.io/github/v/release/edsyun/iims)](https://github.com/edsyun/iims/releases)
[![Docker](https://img.shields.io/badge/docker-amd64%20%7C%20arm64-2496ED.svg)](Dockerfile)

[简体中文](README.md) | English

IIMS is a self-hosted inspection and monitoring system for IT infrastructure. With one click it
checks HTTPS services, MySQL / Redis / Doris databases, Linux hosts and middleware (Flink CDC,
RocketMQ, Kubernetes), generates self-contained HTML daily and Excel weekly reports, and can share
them to Feishu or WeCom groups. It also provides metric time series, proactive alerting, email
notifications and optional LLM-powered report interpretation.

> **Since v2.0.0 there is a single form factor: the server.** The desktop GUI and standalone CLI
> were removed. The only entry point is `iims-server`. Users of 1.x should stay on 1.1.x.

> Most in-depth documentation is currently in Chinese. See [Documentation](#documentation) below
> for the main entry points; contributions translating docs are welcome.

---

## Features

- **One-click inspection**: HTTP + database + host + middleware in a single run, with live progress
  and historical runs filterable by day.
- **Read-only dashboards**: live metrics, slow SQL, logs, entry points, API statistics and ranking
  tables — no real database connection required for the first screen.
- **Reports & sharing**: self-contained HTML daily reports, Excel weekly reports, Feishu / WeCom /
  email delivery, and report structure comparison.
- **Multi-project & RBAC**: project-level isolation, 3 project roles plus 3 global duties, CSRF
  protection, TOTP-based MFA, and read-only API / agent tokens.
- **Metrics & alerting**: time-series metrics, threshold-based proactive alerts, SMTP email and
  WeCom webhook notifications.
- **Optional AI interpretation**: disabled by default; the LLM layer only interprets results and
  never participates in inspection verdicts. Data is redacted before leaving the host.
- **Safe by design**: never modifies databases or hosts — all remediation advice is written into
  report text for a human to execute.

---

## Installation

Requires **Python 3.11+**.

```bash
python3.11 -m venv .venv311
.venv311/bin/pip install -e '.[server]'

# For development (includes test & lint dependencies)
.venv311/bin/pip install -e '.[server,test]'

# Reproducible dependency versions (used by CI; generated with uv pip compile)
.venv311/bin/pip install -r requirements.lock && .venv311/bin/pip install --no-deps -e .
```

### Quick start (5 minutes)

```bash
export IIMS_DATA_DIR="$HOME/.iims-dev/data"
export IIMS_SECRET_KEY_PATH="$HOME/.iims-dev/secret.key"
.venv311/bin/iims-server init
.venv311/bin/iims-server doctor
IIMS_COOKIE_SECURE=0 .venv311/bin/iims-server serve
```

Open <http://127.0.0.1:8642>, log in, create a project, add an HTTP check target
(`https://example.com` works — no VPN or real database needed), click **一键巡检** (Run inspection),
and view the report.

Common environment variables: `IIMS_DATA_DIR` (default `/var/lib/iims`),
`IIMS_LISTEN_HOST` / `IIMS_LISTEN_PORT` (default `127.0.0.1` / `8642`),
`IIMS_CONTEXT_PATH`, `IIMS_BASE_URL`, `IIMS_SECRET_KEY_PATH`.

### Docker Compose

```bash
docker compose up -d --build
docker compose ps
```

Use [`.env.example`](.env.example) to configure writable bind mounts for container UID and GID `10001:10001`. For production, keep Secure cookies enabled, terminate HTTPS at nginx, and set `IIMS_TRUSTED_PROXY_IPS` to the proxy peer address seen by the application. The container builds verify Python runtime dependency hashes.

---

## Development

```bash
.venv311/bin/python -m pytest -q       # offline test suite (no real DB / no external network)
ruff check .                            # lint
mypy                                    # type check (core package, progressive rollout)
python3 scripts/check_version_consistency.py
python3 scripts/check_doc_links.py
python3 scripts/check_public_placeholders.py
bash scripts/check_opensource_gate.sh
```

All of the above run automatically in GitHub Actions on pushes and pull requests to `develop` and
`master` when code or configuration changes. Documentation-only changes skip CI — please run
`check_doc_links.py` locally before submitting them.

---

## Documentation

| Content | Location |
| --- | --- |
| User manual (Chinese) | [`docs/user-guide/`](docs/user-guide/) |
| Architecture & developer docs (Chinese) | [`docs/dev/`](docs/dev/) |
| Design decisions (Chinese) | [`docs/designs/`](docs/designs/) |
| Changelog | [`CHANGELOG.md`](CHANGELOG.md) |
| Roadmap | [`ROADMAP.md`](ROADMAP.md) |
| Wiki | <https://github.com/edsyun/iims/wiki> |

---

## Known limitations

- Server-only since 2.0.0 (desktop GUI and standalone CLI removed).
- Databases: MySQL / Redis / Doris. Host collection: Linux only.
- AI interpretation is disabled by default and never drives inspection verdicts.
- No automatic database or host mutations — remediation is advisory only.

---

## License & community

Licensed under [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE) for copyright and third-party
obligations).

- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- Security policy (please do not open public issues for vulnerabilities): [SECURITY.md](SECURITY.md)
- Issue / PR templates: [`.github/`](.github/)
