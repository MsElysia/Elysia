# project_guardian/review_queue.py
# Review Queue for TrustMatrix "review" decisions
# Durable, append-only queue for review requests

import json
import uuid
import os
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, TYPE_CHECKING
from dataclasses import dataclass, asdict, replace

from .contained_startup import ContainedStartupError, admit_runtime_storage_path

if TYPE_CHECKING:
    from .memory import MemoryCore


class ReviewQueueStorageUnavailable(OSError):
    """Review queue destination is not admitted for runtime storage."""


@dataclass
class ReviewRequest:
    """
    Review request schema for TrustMatrix "review" decisions.
    """
    request_id: str
    component: str
    action: str
    context: Dict[str, Any]
    created_at: str
    status: str  # "pending", "approved", "denied"
    
    # Finalized records already written by update_status include these fields.
    # Defaults keep the original six-field pending JSONL format readable.
    approver: Optional[str] = None
    notes: Optional[str] = None
    updated_at: Optional[str] = None

    def __post_init__(self):
        """Validate the persisted record without inferring a decision."""
        for value in (self.request_id, self.component, self.action, self.created_at):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Invalid request identity")
        if not isinstance(self.context, dict):
            raise ValueError("Invalid request context")
        json.dumps(self.context, sort_keys=True, allow_nan=False)
        if self.status not in ("pending", "approved", "denied"):
            raise ValueError(f"Invalid status: {self.status}")
        if self.status == "pending":
            if any(value is not None for value in (self.approver, self.notes, self.updated_at)):
                raise ValueError("Pending request has decision metadata")
        elif (not isinstance(self.approver, str) or not self.approver.strip()
              or not isinstance(self.notes, str)
              or not isinstance(self.updated_at, str) or not self.updated_at.strip()):
            raise ValueError("Finalized request is missing decision provenance")

    def to_dict(self) -> Dict[str, Any]:
        """Serialize pending rows in the original format and retain decision audit fields."""
        return {key: value for key, value in asdict(self).items() if value is not None}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ReviewRequest':
        """Create from a complete, valid persisted record."""
        if not isinstance(data, dict):
            raise ValueError("Invalid review record")
        try:
            return cls(**data)
        except TypeError as exc:
            raise ValueError("Invalid review record fields") from exc


class ReviewQueue:
    """
    File-backed review queue (append-only JSONL).
    Stores review requests for TrustMatrix "review" decisions.
    
    Status Transition Policy:
    - Monotonic transitions only: pending → approved | denied
    - Once approved or denied, status cannot be changed
    - If reconsideration is needed, create a new request_id
    """
    
    def __init__(self, queue_file: Optional[Path] = None, memory: Optional[Any] = None):
        """
        Initialize review queue.
        
        Args:
            queue_file: Path to JSONL file (default: REPORTS/review_queue.jsonl)
        """
        if queue_file is None:
            project_root = Path(__file__).parent.parent
            queue_file = project_root / "REPORTS" / "review_queue.jsonl"
        
        self.queue_file = Path(queue_file)
        self.queue_file = self._admit_storage()
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        self.memory = memory  # Optional MemoryCore for logging status reversal attempts
    
    def _admit_storage(self) -> Path:
        """Reuse runtime admission; reject stable redirects before any I/O."""
        try:
            return admit_runtime_storage_path(self.queue_file, directory=False)
        except ContainedStartupError as exc:
            raise ReviewQueueStorageUnavailable("Review queue storage unavailable") from exc

    def enqueue(self, component: str, action: str, context: Dict[str, Any]) -> str:
        """
        Enqueue a review request.
        
        Args:
            component: Component name (e.g., "WebReader")
            action: Action type (e.g., "network_access")
            context: Context dict (target, caller, task_id, etc.)
            
        Returns:
            request_id (UUID string)
        """
        request_id = str(uuid.uuid4())
        
        request = ReviewRequest(
            request_id=request_id,
            component=component,
            action=action,
            context=context,
            created_at=datetime.utcnow().isoformat(),
            status="pending"
        )
        
        self._append(request)
        return request_id

    def _append(self, request: ReviewRequest) -> None:
        """Append a complete newline-delimited event and flush it to storage.

        Single-writer contract. Never concatenate onto a torn tail or rewrite
        previous audit rows; such a tail requires explicit reconciliation.
        """
        payload = (json.dumps(request.to_dict(), allow_nan=False) + "\n").encode("utf-8")
        with open(self._admit_storage(), "a+b") as f:
            f.seek(0, os.SEEK_END)
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    raise OSError("Review queue has an incomplete final record")
            if f.write(payload) != len(payload):
                raise OSError("Incomplete review queue append")
            f.flush()
            os.fsync(f.fileno())

    def _latest_requests(self, *, require_complete: bool = False) -> Dict[str, ReviewRequest]:
        """Fold complete events, with identity-bound monotonic transitions.

        Invalid standalone lines are ignored as before. A recognizable but
        invalid request event quarantines that ID rather than reviving an
        earlier pending state. An uncommitted final line fences the queue.
        Complete-list callers require a truthful snapshot: damage raises
        instead of implying a partial or empty queue is the complete state.
        """
        try:
            f = open(self._admit_storage(), "rb")
        except FileNotFoundError:
            return {}
        latest: Dict[str, ReviewRequest] = {}
        invalid = set()
        with f:
            for raw in f:
                if not raw.endswith(b"\n"):
                    if require_complete:
                        raise ValueError("Incomplete review queue record")
                    return {}
                if not raw.strip():
                    continue
                try:
                    data = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    if require_complete:
                        raise ValueError("Invalid review queue record") from exc
                    continue
                request_id = data.get("request_id") if isinstance(data, dict) else None
                if not isinstance(request_id, str) or not request_id.strip():
                    if require_complete:
                        raise ValueError("Invalid review queue identity")
                    continue
                if request_id in invalid:
                    continue
                try:
                    request = ReviewRequest.from_dict(data)
                    previous = latest.get(request_id)
                    if previous is None:
                        if request.status != "pending":
                            raise ValueError("Decision without pending request")
                    elif (previous.status != "pending" or request.status == "pending"
                          or previous.component != request.component
                          or previous.action != request.action
                          or previous.created_at != request.created_at
                          or json.dumps(previous.context, sort_keys=True, allow_nan=False)
                          != json.dumps(request.context, sort_keys=True, allow_nan=False)):
                        raise ValueError("Invalid review status transition or context")
                    latest[request_id] = request
                except (TypeError, ValueError) as exc:
                    if require_complete:
                        raise ValueError("Invalid review queue state") from exc
                    latest.pop(request_id, None)
                    invalid.add(request_id)
        return latest

    def list_requests(self) -> List[ReviewRequest]:
        """Return the complete validated latest state, or raise if unavailable.

        Read-only projection; a terminal queue event is not an authority grant.
        Existing point reads retain their quarantine and torn-tail semantics.
        """
        return list(self._latest_requests(require_complete=True).values())

    def list_pending(self) -> List[ReviewRequest]:
        """Return only the latest valid pending requests, never historical rows."""
        return [request for request in self._latest_requests().values()
                if request.status == "pending"]

    def get_request(self, request_id: str) -> Optional[ReviewRequest]:
        """Return the latest valid request, or None if absent or quarantined."""
        if not isinstance(request_id, str):
            return None
        return self._latest_requests().get(request_id)

    def update_status(self, request_id: str, status: str, approver: str = "system", notes: str = "") -> bool:
        """Append a pending-to-final decision; reject invalid/repeated transitions."""
        if (status not in ("approved", "denied") or not isinstance(approver, str)
                or not approver.strip() or not isinstance(notes, str)):
            return False
        request = self.get_request(request_id)
        if not request:
            return False
        
        # Enforce monotonic transitions: pending → approved/denied only
        # Once approved or denied, status cannot be changed (prevents audit trail ambiguity)
        # If reconsideration is needed, create a new request_id instead
        if request.status in ["approved", "denied"]:
            # Already finalized - cannot change
            # Log the attempt for audit trail (if memory available)
            if self.memory:
                self.memory.remember(
                    f"[ReviewQueue] Attempted status reversal for {request_id}: {request.status} → {status} (rejected - monotonic policy)",
                    category="governance",
                    priority=0.7
                )
            return False
        
        updated = replace(request, status=status, approver=approver, notes=notes,
                          updated_at=datetime.utcnow().isoformat())
        self._append(updated)
        return True
