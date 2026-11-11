# Scripts Usage

This folder contains helper scripts for ClickUp import, status checking, and task updates.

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