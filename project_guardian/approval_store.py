# project_guardian/approval_store.py
# Approval Store for review request approvals
# File-backed JSON map: request_id -> approval record

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional, TYPE_CHECKING
from dataclasses import dataclass, asdict

from .contained_startup import ContainedStartupError, admit_runtime_storage_path

if TYPE_CHECKING:
    from .review_queue import ReviewQueue


class ApprovalHistoryUnavailable(RuntimeError):
    """The authoritative approval history cannot be safely read or extended."""


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate approval history field")
        result[key] = value
    return result


@dataclass
class ApprovalRecord:
    """
    Approval record for a review request.
    """
    request_id: str
    approved: bool
    timestamp: str
    approver: str
    notes: str
    context_hash: str  # Hash of context to prevent reuse
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization"""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ApprovalRecord':
        """Create from dictionary"""
        return cls(**data)


class ApprovalStore:
    """
    File-backed approval store.
    Maps request_id to approval records.
    """
    
    def __init__(self, store_file: Optional[Path] = None):
        """
        Initialize approval store.
        
        Args:
            store_file: Path to JSON file (default: REPORTS/approval_store.json)
        """
        if store_file is None:
            project_root = Path(__file__).parent.parent
            store_file = project_root / "REPORTS" / "approval_store.json"
        
        self.store_file = Path(store_file)
        self.store_file = self._admit_storage(write=True)
        self.store_file.parent.mkdir(parents=True, exist_ok=True)
    
    def _admit_storage(self, *, write: bool = False) -> Path:
        """Admit history and its existing atomic-write sidecar before mutation."""
        try:
            primary = admit_runtime_storage_path(self.store_file, directory=False)
            if write:
                admit_runtime_storage_path(primary.with_suffix(".tmp"), directory=False)
            return primary
        except ContainedStartupError as exc:
            raise ApprovalHistoryUnavailable("Approval storage unavailable") from exc

    @staticmethod
    def _validate_store(store: Any) -> None:
        """Validate the entire authoritative map, not just the requested ID."""
        if not isinstance(store, dict):
            raise ValueError("Invalid approval history map")
        for request_id, data in store.items():
            if not isinstance(request_id, str) or not request_id.strip() or not isinstance(data, dict):
                raise ValueError("Invalid approval history identity")
            record = ApprovalRecord.from_dict(data)
            if (record.request_id != request_id or type(record.approved) is not bool
                    or not isinstance(record.timestamp, str) or not record.timestamp.strip()
                    or not isinstance(record.approver, str) or not record.approver.strip()
                    or not isinstance(record.notes, str)
                    or not isinstance(record.context_hash, str)):
                raise ValueError("Invalid approval history record")
            datetime.fromisoformat(record.timestamp)
            if record.approved:
                if not re.fullmatch(r"[0-9a-f]{16}", record.context_hash):
                    raise ValueError("Invalid approval context binding")
            elif record.context_hash != "":
                raise ValueError("Invalid denial context binding")

    def _load_store(self) -> Dict[str, Dict[str, Any]]:
        """Read complete history; only an actually absent file is empty."""
        try:
            with open(self._admit_storage(), 'r', encoding='utf-8') as f:
                store = json.load(f, object_pairs_hook=_unique_json_object)
            self._validate_store(store)
            return store
        except FileNotFoundError as exc:
            # A dangling file entry is not a new empty store. Do not rely on
            # exists(), which may also mask an inaccessible destination.
            try:
                self.store_file.lstat()
            except FileNotFoundError:
                return {}
            except OSError as inspection_error:
                raise ApprovalHistoryUnavailable("Approval history unavailable") from inspection_error
            raise ApprovalHistoryUnavailable("Approval history unavailable") from exc
        except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
            raise ApprovalHistoryUnavailable("Approval history unavailable") from exc
    
    def _save_store(self, store: Dict[str, Dict[str, Any]]) -> None:
        """
        Save approval store to file using atomic write.
        
        Atomic write pattern: write to .tmp file, then os.replace() to target.
        This ensures no partial files on crash.
        
        Note: Single-writer assumption - no file locking implemented.
        For multi-writer scenarios, add file locking (e.g., fcntl on Unix, msvcrt on Windows).
        """
        self._validate_store(store)
        primary = self._admit_storage(write=True)
        tmp_file = primary.with_suffix('.tmp')
        
        # Write to temporary file
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(store, f, indent=2)
        
        # Atomic replace: tmp -> target (POSIX-compliant, works on Windows too)
        os.replace(tmp_file, primary)
    
    def _hash_context(self, context: Dict[str, Any]) -> str:
        """Create a hash of context for matching"""
        import hashlib
        # Sort keys for consistent hashing
        context_str = json.dumps(context, sort_keys=True)
        return hashlib.sha256(context_str.encode('utf-8')).hexdigest()[:16]
    
    def approve(
        self,
        request_id: str,
        approver: str = "human",
        notes: str = "",
        context: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Approve a review request.
        
        Args:
            request_id: Request ID to approve
            approver: Who approved (default: "human")
            notes: Optional notes
            context: Context from the request (for hash matching)
            
        Returns:
            True if approved, False if already exists
        """
        store = self._load_store()
        
        if request_id in store:
            # Already exists
            return False
        
        context_hash = self._hash_context(context or {})
        
        record = ApprovalRecord(
            request_id=request_id,
            approved=True,
            timestamp=datetime.utcnow().isoformat(),
            approver=approver,
            notes=notes,
            context_hash=context_hash
        )
        
        store[request_id] = record.to_dict()
        self._save_store(store)
        
        return True
    
    def deny(
        self,
        request_id: str,
        approver: str = "human",
        notes: str = ""
    ) -> bool:
        """
        Deny a review request.
        
        Args:
            request_id: Request ID to deny
            approver: Who denied (default: "human")
            notes: Optional notes
            
        Returns:
            True if denied, False if already exists
        """
        store = self._load_store()
        
        if request_id in store:
            return False
        
        record = ApprovalRecord(
            request_id=request_id,
            approved=False,
            timestamp=datetime.utcnow().isoformat(),
            approver=approver,
            notes=notes,
            context_hash=""  # No context hash for denials
        )
        
        store[request_id] = record.to_dict()
        self._save_store(store)
        
        return True
    
    def is_approved(self, request_id: str, context: Optional[Dict[str, Any]] = None) -> bool:
        """
        Check if a request is approved and context matches.
        
        Args:
            request_id: Request ID to check
            context: Context to verify matches approved context
            
        Returns:
            True if approved and context matches, False otherwise
        """
        try:
            store = self._load_store()
        except ApprovalHistoryUnavailable:
            return False
        if not isinstance(request_id, str) or not request_id.strip() or not isinstance(store, dict):
            return False
        record_data = store.get(request_id)
        if not isinstance(record_data, dict):
            return False
        try:
            record = ApprovalRecord.from_dict(record_data)
        except (TypeError, ValueError):
            return False

        # Only a real boolean approval for this exact record ID is authority.
        if record.approved is not True or record.request_id != request_id:
            return False

        # Verify context matches (prevent token reuse)
        if context is not None:
            context_hash = self._hash_context(context)
            if context_hash != record.context_hash:
                # Context mismatch - approval doesn't apply
                return False
        
        return True
    
    def get_approval(self, request_id: str, *, review_queue: Optional["ReviewQueue"] = None) -> Optional[ApprovalRecord]:
        """
        Get approval record for a request.
        
        Args:
            request_id: Request ID to look up
            review_queue: Optional durable review evidence at the decision boundary.
                Require complete history for existing terminal reviews.
            
        Returns:
            ApprovalRecord or None if not found; raises ApprovalHistoryUnavailable
            if authoritative history cannot be read
        """
        store = self._load_store()

        if review_queue is not None:
            # The decision handler writes the queue first. Check the authority
            # destination AND its sidecar before that irreversible append.
            self._admit_storage(write=True)
            # A missing file or valid but incomplete map cannot be treated as
            # a fresh store when the durable queue records earlier decisions.
            # The strict fold also prevents damaged queue data from falsely
            # proving first use. Never synthesize records from the queue.
            try:
                reviews = review_queue.list_requests()
            except (OSError, ValueError, RecursionError) as exc:
                raise ApprovalHistoryUnavailable("Review history unavailable") from exc
            for review in reviews:
                if review.status == "pending":
                    continue
                record = store.get(review.request_id)
                if record is None or record["approved"] is not (review.status == "approved"):
                    raise ApprovalHistoryUnavailable("Approval history requires reconciliation")

        if request_id not in store:
            return None
        
        return ApprovalRecord.from_dict(store[request_id])
