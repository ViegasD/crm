# Operational transfer notifications

Gap #12 mobile, `codex/whatsapp-router-easypanel` at `eae5cfe` plus the dirty rollout. The Work hub's `crm2` entry resolves to a different checkout. The verification below uses this worktree and isolated copies of its source.

At verification, the shared worktree contained the router registration and manual-assignment validation. The inbox mount and the existing private transfer WebSocket publisher still needed integration.

## Integration

1. Import `operational_notifications` from `app.api.v1` in `backend/app/main.py` and register `app.include_router(operational_notifications.router, prefix="/api/v1")`.
2. In the shared `update_conversation` subroutine, retain `get_visible_conversation_or_404(..., actor_id, lock=True)`. In the `assignee_id` branch, call `await validate_assignment_recipient(db, workspace_id, body.assignee_id)` before setting `conv.assignee_id`. The existing call to `record_manual_assignment` writes the notification. Keep this call before the conversation flush.
3. In the inbox page, import `OperationalNotifications` from `@/components/inbox/operational-notifications`. Render `<OperationalNotifications workspaceId={currentWorkspace.id} />` once in the inbox toolbar. Keep the toolbar visible in both list and detail views on mobile. An outer `flex h-full min-h-0 flex-col` shell and an inner `min-h-0 flex-1` layout allow the existing inbox to scroll within the remaining height. Keep the existing authorized `conv` query loader, and clear a deep-link query when the operator leaves that conversation so the same alert can reopen it.
4. For private transfers, the existing `_broadcast_update` in `backend/app/api/v1/conversations.py` can reveal the conversation ID and status to the workspace room. Gate private conversations in that publisher before claiming end-to-end private transfer behavior. The new feed uses authenticated polling. The existing `ConnectionManager.send_to` also broadcasts to the room.

## API and storage

- `GET /api/v1/workspaces/{workspace_id}/operational-notifications` accepts `unread_only`, `page` and `page_size`. It returns `items`, `unread_count` and `has_more`. The count includes all currently visible unread items, independent of pagination.
- `PUT /api/v1/workspaces/{workspace_id}/operational-notifications/{id}/read` gives the recipient an idempotent 204. Unknown IDs, another recipient's IDs and revoked private access return 404. Both routes require workspace membership. A private conversation requires current assignment or participation.
- The assignment row supplies the recipient and conversation. A linked `NotificationDelivery` shares its ID, stores the creation and read timestamps, and leaves both legacy routing fields empty. The legacy notification list and mark-all operations only see deliveries with a direct user recipient. New alerts contain a generic event type and a conversation link, with no contact data or transfer note in the delivery.
- The service writes the assignment and receipt together. Manual assignment, explicit user transfer and automatic assignment through SLA routing generate alerts when they assign a recipient. Flow handoff, automatic redistribution and SLA reassignment use the transfer label. Unchanged assignees and queue-only transfers generate no alert. The policy path that inherits an assignee while creating a new protocol remains outside these hooks. Delivery starts with new assignments and transfers after rollout.
- The existing revisions `202605220001` and `202605220004` supply both tables and their indexes. This feature requires no schema migration, backfill, worker or dependency.

## Local verification

With Python 3.12 and the existing backend dependencies available, run from the repo root.

```powershell
$env:PYTHONPATH = 'backend'
$env:RUN_CRM_OPERATIONAL_NOTIFICATIONS_PG = '1'
python -B -m unittest discover -s tests -p 'test_crm_operational_notifications.py' -v
```

All seven cases passed on the shared worktree in 16.967 seconds. The suite starts its own loopback PostgreSQL cluster, upgrades it through `202605220004`, and mounts the real route modules in an in-process FastAPI app. It covers recipient and workspace isolation, revoked private access, participant access, legacy list and read isolation, idempotence, paging, duplicate concurrent transfers, stale ORM state, manual dispatch authorization, and rollback during automatic handoff. Importing `app.main` without starting its lifespan confirmed both routes were registered.

From `frontend`, run `npm run type-check` and `npm exec -- eslint src/components/inbox/operational-notifications.tsx --max-warnings=0`. Both passed. Impeccable reported no mechanical findings. The component reuses the CRM Button, color tokens, Lucide icons and authenticated Axios instance. The native dialog provides focus containment and Escape dismissal. Chromium with a synthetic API fixture passed at 320 × 680 and 1280 × 800 with reduced motion. The checks covered focus entry and return, keyboard interaction, overflow, pagination, marking read, retry and workspace switching. The bell and modal were visually inspected at both widths.

The browser smoke used a temporary Next.js fixture with mocked HTTP responses. Local evidence is in [the Playwright smoke](/C:/Users/fabio/AppData/Local/Temp/crm-op-notifications-ui-5f343809dca74c42a5fc6716b991fba7/notification-smoke.cjs), [320 px capture](/C:/Users/fabio/AppData/Local/Temp/crm-op-notifications-ui-5f343809dca74c42a5fc6716b991fba7/notification-320.png), and [1280 px capture](/C:/Users/fabio/AppData/Local/Temp/crm-op-notifications-ui-5f343809dca74c42a5fc6716b991fba7/notification-1280.png).

Before closing the rollout, run the suite on the merged worktree and smoke the mounted inbox on mobile with two local users. Transfer a private conversation, open it from the recipient's bell, mark it read, reload and verify it remains read. Reassign it and check that the former recipient loses the alert and conversation unless they are a participant. Repeat from another workspace and verify the bell stays reachable in the conversation view. This exercise needs no provider connection.
