# M2 Decisions: Leader Panel API, Migration `0002`, and Conflict Concurrency • 22 December 2026

Accepted for the engine-only M2 implementation on branch `grp-ai-engine`. Milestone acceptance remains with the owner. Extends [Founding decisions](foundation.md) and freezes the M2 endpoints in [Engine API contract](../contracts/engine-api.md).

**1. Append-only migration `0002_leader_panel` for manual knowledge and auditability.** M1 assumed every `knowledge_items` row originated from a chat message (`source_message_id NOT NULL`, `source_seq NOT NULL`). Manual Leader Panel entries and manual edits have no originating chat message. Migration `0002_leader_panel` leaves `0001_initial` untouched and adds:
- `knowledge_items.source_kind` (`'chat' | 'manual'`, `server_default='chat'` so existing rows backfill seamlessly) and `knowledge_items.removed_by` (nullable audit actor).
- Nullable `source_message_id` and `source_seq` guarded by `ck_knowledge_items_source_pair` (`chat` requires both non-null; `manual` requires both null).
- `escalations.closed_by` and `escalations.resolution` (`JSONB`) plus `'item_removed'` and `'retracted'` in `ck_escalations_closed_reason`.
- `build_message_metadata()` omits `messageId` for local manual items (`source_message_id is None`) so chat citations never emit broken jump links.

**Rollback, backup, and data-loss handling:** `0002_leader_panel.downgrade()` is intentionally non-destructive — altering `source_message_id`/`source_seq` back to `NOT NULL` and restoring the narrower `ck_escalations_closed_reason` check constraint fail safely if manual items or `item_removed`/`retracted` escalations exist rather than deleting rows. On any non-disposable database, take a `pg_dump` backup before upgrading and treat schema changes as forward-only (apply a corrective forward migration rather than running `downgrade` in place).

**2. Automatic org-wide conflict reconciliation on Undo and redaction.** Soft-removing a knowledge item via inline Undo / Leader Panel `DELETE` (`item_removed`) or retracting a chat message via `message.redacted.v1` (`retracted`) reconciles open conflicts across `org_id` inside the same transaction:
- Leader-vs-leader conflicts close once fewer than 2 referenced items remain active (preserving 3-way conflicts while 2+ active items still disagree).
- Leader-vs-Core conflicts close if all referenced items become inactive or if the conflict's originating `message_id` itself is recalled (handling Core conflicts that stored zero `knowledge_items`).
- Open question escalations whose originating `message_id` is recalled also close as `retracted`.

**3. Canonical PostgreSQL lock ordering prevents deadlocks.** Every mutating transaction across `PATCH/DELETE /knowledge`, `POST /conflicts/resolve`, `POST /escalations/dismiss`, redaction retraction, and `leader_run` acquires locks in strict global order:
1. `groups` (`FOR KEY SHARE` on child mutations; `FOR UPDATE` on settings/delete — serializes cleanly against concurrent `DELETE /v1/groups/{id}` without blocking sibling Leader Panel calls or causing FK `IntegrityError` 500s).
2. `knowledge_items` ordered by `id ASC` (`FOR UPDATE`).
3. `escalations` ordered by `id ASC` (`FOR UPDATE OF escalations`).

**4. Local-only cross-group conflict resolution without resurrection hazards.** Sibling groups in the same org share read-only activity knowledge, but group A must never mutate group B's `knowledge_items`. On `POST /v1/groups/{group_id}/conflicts/{id}/resolve`:
- Picking a **local** item over a sibling item leaves the sibling item untouched (`unchanged_foreign_item_ids`) and closes **only the local conflict** (leaving any conflict opened in the sibling group intact).
- Picking a **sibling** item over a local item **soft-removes** the local loser (`removed_at`/`removed_by`, leaving `superseded_by = NULL`) instead of pointing `superseded_by` at a foreign group's row, preventing `ON DELETE SET NULL` from resurrecting the losing item if the sibling group is later deleted.
- Picking `confirm_core` validates the conflict is a Core conflict, soft-removes any local referenced items without touching foreign items, and blocks `choose_item` on Core conflicts so Core-owned facts remain authoritative.

**5. DB-only 1-tap resolution with editable template clarification.** `POST /v1/groups/{group_id}/conflicts/{id}/resolve` never calls Messaging, Core, or an LLM. It completes in one short PostgreSQL transaction and returns a deterministic, plain-English `clarification_suggestion` string so H5 can render an optional editable send card when the Assistant tab is wired in M3 — keeping the "no closed-loop bot replies" rule intact.
