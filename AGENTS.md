# CRM project instructions

Follow the [Work instructions](C:/Users/fabio/Work/AGENTS.md) and use the [workspace hub](C:/Users/fabio/Work/config/workspace.py) with project ID `crm2` on this workstation.

This repository is `ViegasD/crm`. The backend uses FastAPI, SQLAlchemy and PostgreSQL. The frontend uses Next.js. Follow [the CRM stage workflow](MODO_DE_TRABALHO_CRM2.md) for feature delivery.

Keep conversations, media and credentials scoped to the workspace and channel. Exercise provider integrations with synthetic fixtures by default. Running the local routing contract requires Python 3.12 and no services or credentials. From the repo root, run `py -B -m unittest discover -s tests -v`.
