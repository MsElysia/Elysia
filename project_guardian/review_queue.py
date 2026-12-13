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
            raise ValueError("Invalid request ID")
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.component, self.action, self.created_at)):
            raise ValueError("Invalid request fields")
        if not isinstance(self.context, dict):
            raise ValueError("Invalid request context")
        if self.status not in ["pending", "approved", "denied"]:
            raise ValueError(f"Invalid status: {self.status}")
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization"""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ReviewRequest':
        """Create from dictionary"""
        if not isinstance(data, dict):
            raise ValueError("Invalid request row")
        fields = {key: value for key, value in data.items()
                  if key not in ("approver", "notes", "updated_at")}
        return cls(**fields)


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
    
    def _latest_requests(self) -> Dict[str, ReviewRequest]:
        """Replay valid rows; fence identifiable malformed histories."""
        latest = {}
        fenced = set()
        try:
            stream = self.queue_file.open('r', encoding='utf-8')
        except FileNotFoundError:
            return latest
        with stream:
            for line in stream:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                request_id = data.get("request_id")
                if not isinstance(request_id, str) or not request_id.strip():
                    continue
                if request_id in fenced:
                    continue
                try:
                    request = ReviewRequest.from_dict(data)
                except (TypeError, ValueError):
                    fenced.add(request_id)
                    latest.pop(request_id, None)
                    continue
                previous = latest.get(request_id)
                if previous is not None:
                    if (previous.component != request.component or previous.action != request.action
                            or previous.context != request.context or previous.created_at != request.created_at
                            or (previous.status != "pending" and request.status != "pending"
                                and previous.status != request.status)):
                        fenced.add(request_id)
                        latest.pop(request_id, None)
                        continue
                    if previous.status != "pending":
                        continue
                latest[request_id] = request
        return latest

    def list_pending(self) -> List[ReviewRequest]:
        """Return only currently pending, unambiguous requests."""
        return [request for request in self._latest_requests().values()
                if request.status == "pending"]

    def get_request(self, request_id: str) -> Optional[ReviewRequest]:
        """Return current monotonic state, or None for unknown/fenced IDs."""
        if not isinstance(request_id, str) or not request_id.strip():
            return None
        return self._latest_requests().get(request_id)

    def update_status(self, request_id: str, status: str, approver: str = "system", notes: str = "") -> bool:
        """
        Update request status (approved/denied).
        
        Only pending requests may transition to approved or denied.
        The read/check/append sequence is not a cross-process transaction.

        Args:
            request_id: Request ID to update
            status: New status ("approved" or "denied")
            approver: Who approved/denied
            notes: Optional notes
            
        Returns:
            True if updated, False if request not found
        """
        if status not in ("approved", "denied"):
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
        with open(self.queue_file, 'a', encoding='utf-8') as f:
            updated_data = request.to_dict()
            updated_data['approver'] = approver
            updated_data['notes'] = notes
            updated_data['updated_at'] = datetime.utcnow().isoformat()
            f.write(json.dumps(updated_data) + '\n')
        
        return True
