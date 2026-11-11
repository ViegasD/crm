# Scripts Usage

This folder contains helper scripts for ClickUp import, status checking, and task updates.

## Delivery-first roadmap (November 2026)

The active roadmap is `MVP 00` through `MVP 06`. Legacy CRM tasks were first
preserved, then the user requested their deletion with an external backup.
The legacy importer and close-done helper describe the previous roadmap; do not
use them to recreate deleted legacy work without a new explicit request.

Preview the delivery backlog plan:

```powershell
backend/.venv/Scripts/python.exe scripts/clickup_rework_delivery.py
```

Apply the plan (renames legacy lists and creates missing lists/tasks; never closes tasks):

```powershell
backend/.venv/Scripts/python.exe scripts/clickup_rework_delivery.py --apply
```

The script uses the CRM2 folder `901318283724` explicitly and credentials from
`scripts/.env`. Plans and results are under `docs/CLICKUP_*2026-11-11.json`.
Task dependencies are documented by stable codes in descriptions; native
ClickUp dependency links are not created. Re-running preserves existing tasks
matched by code and does not overwrite their subsequent progress.

The one-time deletion record is `docs/CLICKUP_LEGACY_DELETION_2026-11-11.json`.
The applied date plan is `docs/CLICKUP_SCHEDULE_2026-11-11.json`; its script
`clickup_schedule_delivery.py` updates dates immediately when executed, so review
its fixed start date/ranges before using it again.

## Setup

Create a local env file from `scripts/.env.example`:

```dotenv
CLICKUP_API_TOKEN=pk_xxx
CLICKUP_FOLDER_ID=901318283724
```

Save it as `scripts/.env`.

`scripts/.env` is ignored by git and should be used for local secrets only.

## Available Scripts

### `clickup_import.ps1`

Creates the CRM2 ClickUp lists and tasks inside a target folder.

Usage:

```powershell
.\scripts\clickup_import.ps1
```

Or explicitly:

```powershell
.\scripts\clickup_import.ps1 -ApiToken "pk_xxx" -FolderId "901318283724"
```

### `clickup_check.ps1`

Reads the ClickUp folder lists and prints task status for each list.

Usage:

```powershell
.\scripts\clickup_check.ps1
```

Include closed tasks:

```powershell
.\scripts\clickup_check.ps1 -IncludeClosed
```

Write a JSON report:

```powershell
.\scripts\clickup_check.ps1 -IncludeClosed -OutputJsonPath .\scripts\clickup_report.json
```

### `clickup_update.ps1`

Applies task updates from `scripts/clickup_update_plan.json`.

Usage:

```powershell
.\scripts\clickup_update.ps1
```

Use a custom plan file:

```powershell
.\scripts\clickup_update.ps1 -PlanPath .\scripts\my_clickup_updates.json
```

Plan file format:

```json
{
  "updates": [
    {
      "listId": "901327298400",
      "taskName": "Tabela webhook_events — ingestão durável",
      "status": "Closed",
      "comment": "Implemented and validated locally."
    }
  ]
}
```

Each item must include:

- `listId`
- `taskId` or `taskName`

Optional fields:

- `status`
- `comment`

### `clickup_close_done.ps1`

Legacy helper that closes a predefined subset of tasks for specific lists.

Usage:

```powershell
.\scripts\clickup_close_done.ps1
```

### `clickup_common.ps1`

Shared helper functions used by the other ClickUp scripts.

This file is not intended to be run directly.

## Notes

- If ClickUp returns `OAUTH_025`, the API token is invalid.
- Prefer `scripts/.env` or explicit parameters over hardcoding tokens in scripts.
- `clickup_update.ps1` is safer than editing task statuses manually inside scripts because the update intent lives in a separate JSON file.
