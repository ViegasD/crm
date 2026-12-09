# CRM project instructions

Follow the [Work instructions](C:/Users/fabio/Work/AGENTS.md) and use the [workspace hub](C:/Users/fabio/Work/config/workspace.py) with project ID `crm2` on this workstation.

This repository is `ViegasD/crm`. The backend uses FastAPI, SQLAlchemy and PostgreSQL. The frontend uses Next.js. Follow [the CRM stage workflow](MODO_DE_TRABALHO_CRM2.md) for feature delivery.

Keep conversations, media and credentials scoped to the workspace and channel. Exercise provider integrations with synthetic fixtures by default. Run the router tests from the repo root with `python -B -m unittest discover -s tests -v` in an environment with the router requirements. The CRM integration tests also require backend dependencies, `backend` on the Python import path and `RUN_CRM_ROUTER_PG=1`. They start disposable local PostgreSQL using the installed binaries.
