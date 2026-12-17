# project_guardian/review_queue.py
# Review Queue for TrustMatrix "review" decisions
# Durable, append-only queue for review requests

import json
import uuid
import os
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, TYPE_CHECKING
from dataclasses import dataclass, asdict

if TYPE_CHECKING:
    from .memory import MemoryCore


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
    
    def __post_init__(self):
        """Validate request"""
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        if not isinstance(self.component, str):
            raise ValueError("component must be a string")
        if not isinstance(self.action, str):
            raise ValueError("action must be a string")
        if not isinstance(self.context, dict):
            raise ValueError("context must be a dictionary")
        if not isinstance(self.created_at, str):
            raise ValueError("created_at must be a string")
        if self.status not in ["pending", "approved", "denied"]:
            raise ValueError(f"Invalid status: {self.status}")
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization"""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ReviewRequest':
        """Create from dictionary"""
        if not isinstance(data, dict):
            raise ValueError("review request row must be an object")

        fields = (
            "request_id",
            "component",
            "action",
            "context",
            "created_at",
            "status",
        )
        try:
            values = {field: data[field] for field in fields}
        except KeyError as exc:
            raise ValueError(f"Missing review request field: {exc.args[0]}") from exc
        return cls(**values)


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
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        self.memory = memory  # Optional MemoryCore for logging status reversal attempts
    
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
        
        # Append to JSONL file (append-only)
        with open(self.queue_file, 'a', encoding='utf-8') as f:
            f.write(json.dumps(request.to_dict()) + '\n')
        
        return request_id

    def _load_latest_requests(self) -> Dict[str, ReviewRequest]:
        """Reconstruct safe latest state without modifying the append-only file."""
        latest: Dict[str, ReviewRequest] = {}
        ambiguous_ids = set()

        if not self.queue_file.exists():
            return latest

        with open(self.queue_file, 'r', encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue

                data = None
                try:
                    data = json.loads(line)
                    request = ReviewRequest.from_dict(data)
                except (json.JSONDecodeError, TypeError, ValueError):
                    request_id = data.get("request_id") if isinstance(data, dict) else None
                    if isinstance(request_id, str) and request_id.strip():
                        current = latest.get(request_id)
                        if current is None or current.status == "pending":
                            # Ambiguity before a final decision is sticky. A
                            # later well-formed row cannot make the request
                            # actionable again without a new request ID.
                            ambiguous_ids.add(request_id)
                            latest.pop(request_id, None)
                    continue

                if request.request_id in ambiguous_ids:
                    continue

                current = latest.get(request.request_id)
                if current is None:
                    if request.status != "pending":
                        # A final row without its original pending identity is
                        # not a trustworthy decision.
                        ambiguous_ids.add(request.request_id)
                        continue
                    latest[request.request_id] = request
                    continue

                if current.status in ["approved", "denied"]:
                    # The first final decision is authoritative. Later rows
                    # cannot reverse it, even if they are otherwise well typed.
                    continue

                same_identity = (
                    request.component == current.component
                    and request.action == current.action
                    and request.context == current.context
                    and request.created_at == current.created_at
                )
                if not same_identity:
                    ambiguous_ids.add(request.request_id)
                    latest.pop(request.request_id, None)
                    continue

                if request.status in ["approved", "denied"]:
                    latest[request.request_id] = request
                # An exact duplicate pending row is idempotent; retain the
                # original identity record rather than replacing it.

        return latest
    
    def list_pending(self) -> List[ReviewRequest]:
        """
        List all pending review requests.
        
        Returns:
            List of ReviewRequest objects with status="pending"
        """
        return [
            request
            for request in self._load_latest_requests().values()
            if request.status == "pending"
        ]
    
    def get_request(self, request_id: str) -> Optional[ReviewRequest]:
        """
        Get a specific review request by ID.
        
        Replays the append-only history and returns the safe current state.
        Ambiguous identities and orphan final rows are not actionable.
        
        Args:
            request_id: Request ID to look up
            
        Returns:
            ReviewRequest or None if not found
        """
        if not isinstance(request_id, str) or not request_id.strip():
            return None
        return self._load_latest_requests().get(request_id)
    
    def update_status(self, request_id: str, status: str, approver: str = "system", notes: str = "") -> bool:
        """
        Update request status (approved/denied).
        
        **Status Transition Policy:**
        - Only a valid pending request may become approved or denied
        - Final decisions cannot be reversed or replaced
        - Ambiguous or malformed histories are rejected without appending

        The read/check/append sequence is not a cross-process transaction.
        
        Args:
            request_id: Request ID to update
            status: New status ("approved" or "denied")
            approver: Who approved/denied
            notes: Optional notes
            
        Returns:
            True if updated, False if request not found
        """
        if status not in ["approved", "denied"]:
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
        
        # Update status (only if currently pending)
        request.status = status
        
        # Append updated request (append-only design)
        # get_request() returns latest occurrence, so this works correctly
        # Note: JSONL append is atomic at OS level (single write operation)
        with open(self.queue_file, 'a', encoding='utf-8') as f:
            updated_data = request.to_dict()
            updated_data['approver'] = approver
            updated_data['notes'] = notes
            updated_data['updated_at'] = datetime.utcnow().isoformat()
            f.write(json.dumps(updated_data) + '\n')
        
        return True
