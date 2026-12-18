# ReviewQueue Module Specification

## Overview

ReviewQueue is a file-backed, append-only JSONL queue for storing review requests from TrustMatrix "review" decisions. It provides durability across restarts and supports status updates via append-only semantics.

## Design Principles

1. **Append-only**: Never modify existing lines in JSONL file
2. **Latest-state semantics**: read complete records and fold valid, identity-bound status transitions
3. **Corruption tolerance**: Invalid standalone lines are skipped; identifiable invalid events quarantine the request, and an incomplete final line fences the queue
4. **Restart-safe**: Re-instantiation preserves all state

## Data Structure

### ReviewRequest Schema

```python
@dataclass
class ReviewRequest:
    request_id: str        # UUID string
    component: str         # Component name (e.g., "WebReader")
    action: str           # Action type (e.g., NETWORK_ACCESS constant)
    context: Dict[str, Any]  # Context dict (target, method, caller, task_id, etc.)
    created_at: str        # ISO timestamp
    status: str           # "pending" | "approved" | "denied"
    approver: Optional[str] = None
    notes: Optional[str] = None
    updated_at: Optional[str] = None
```

## File Format

**JSONL (JSON Lines)**: One JSON object per line, newline-delimited.

Example:
```jsonl
{"request_id": "abc-123", "component": "WebReader", "action": "network_access", "context": {"target": "example.com"}, "created_at": "2024-01-01T00:00:00", "status": "pending"}
{"request_id": "abc-123", "component": "WebReader", "action": "network_access", "context": {"target": "example.com"}, "created_at": "2024-01-01T00:00:00", "status": "approved", "approver": "human", "notes": "Approved", "updated_at": "2024-01-01T00:01:00"}
```

## Status Transition Policy

Pending requests use the original six-field format. A finalized record must carry
the existing approver, notes, and updated-at fields. The only valid transition is
pending → approved or denied with immutable request identity and context.
Finalized requests cannot be reversed; create a new request for reconsideration.
Queue status alone does not grant authority; the gateway still checks ApprovalStore.

## Methods

### `enqueue(component, action, context) -> request_id`

Appends a new review request to JSONL file.

- **Durability**: Append, flush, and fsync one newline-delimited event; no cross-file atomicity or multi-writer guarantee
- **Returns**: UUID string (request_id)
- **Side effect**: Creates file if it doesn't exist

### `list_requests() -> List[ReviewRequest]`

Read-only complete latest-state projection using the same validated fold.
Missing/empty queues return an empty list. Invalid records (including duplicate
events, identity drift and torn tails) or I/O failures raise rather than
presenting an incomplete list as complete. The local-only review list uses one
snapshot for rows and counters and returns HTTP 503 when unavailable.
Queue decision provenance is shown; queue status does not confer authority.
Existing point-read quarantine and append fences remain unchanged.

### `list_pending() -> List[ReviewRequest]`

Returns all requests with `status="pending"`.

- **Behavior**: Folds valid events and filters the latest status
- **Corruption handling**: Skips unidentifiable invalid lines, quarantines identifiable invalid events, and fences incomplete tails
- **Performance**: O(n) where n = number of lines (acceptable for small queues)

### `get_request(request_id) -> Optional[ReviewRequest]`

Returns the **latest** matching request (last occurrence in JSONL).

- **Semantics**: Latest valid monotonic event for the unchanged request identity; quarantined or missing IDs return None
- **Corruption handling**: Same shared read rules as list_pending
- **Performance**: O(n) scan (acceptable for small queues)

### `update_status(request_id, status, approver, notes) -> bool`

Appends a new line with updated status (append-only design).

- **Durability**: Append, flush, and fsync one newline-delimited event; no cross-file atomicity or multi-writer guarantee
- **Status transitions**: Pending → approved or denied only
- **Returns**: True if updated, False if absent, quarantined, already finalized, or invalid decision

## Corruption Handling

**Policy:** Ignore unidentifiable standalone invalid lines; do not revive pending requests after a recognizable invalid event.

- Invalid JSON: Skipped silently (logged to stderr if logging enabled)
- Empty lines: Skipped
- Missing/invalid fields on a recognizable request: quarantine the ID; neither reads nor updates can grant a decision.
- Unterminated final line: return no requests and refuse further appends until explicit reconciliation. Existing history is never truncated or rewritten.
- Persistence errors propagate; an I/O failure after writing a complete record may have an uncertain outcome. Re-read before retrying.

**Gap:** No explicit warning/logging for corruption. Consider adding logging in production.

## Restart Tolerance

**Guarantee:** Re-instantiation preserves all state.

- File is append-only, so all history is preserved
- `get_request()` folds complete, valid events and returns the latest state or fails closed
- `list_pending()` filters latest status, not historical pending lines

**Test:** Instantiate → enqueue → re-instantiate → verify state preserved.

## Integration with Gateways

**Who enqueues:** Gateways (WebReader, FileWriter, SubprocessRunner), not TrustMatrix.

**Flow:**
1. Gateway calls `TrustMatrix.validate_trust_for_action()`
2. If `decision == "review"`, gateway calls `review_queue.enqueue()`
3. Gateway raises `TrustReviewRequiredError` with request_id
4. Human approves/denies via UI → validate provenance and pending status (omitted approver uses the existing "human" default; explicitly blank or repeated approver fields are rejected before any write), then persist the queue decision before writing the authority record. A rejected queue update creates no authority; success requires both writes.
5. Gateway replays with `request_id` → checks `approval_store.is_approved()`

The two files are not a transaction. If the authority write fails after a queue
append, the endpoint reports failure and does not retry or infer approval from
the terminal queue row. This state requires explicit reconciliation.

## Performance Characteristics

- **Enqueue**: O(1) append (fast)
- **list_pending**: O(n) scan (acceptable for < 1000 requests)
- **get_request**: O(n) scan (acceptable for < 1000 requests)
- **update_status**: O(1) append + O(n) get_request (acceptable for small queues)

**Scaling:** For > 1000 requests, consider:
- Index file (request_id → line number)
- Database backend
- Periodic compaction (remove old finalized requests)

## File Location

**Default:** `REPORTS/review_queue.jsonl`

**Custom:** Pass `queue_file` parameter to `ReviewQueue()` constructor.

## Thread Safety

**Current:** Not thread-safe (single-writer assumption).

**For multi-writer:** Add file locking (fcntl on Unix, msvcrt on Windows) or use database.
