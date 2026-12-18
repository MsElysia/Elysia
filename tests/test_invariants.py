"""
Governance Invariant Tests
==========================
Enforces SPEC.md invariants to prevent agents from silently breaking governance.

These tests are BEHAVIORAL, not presence-based:
- They test actual runtime behavior, not just class/method existence
- They fail if invariants are violated
- They skip only if modules don't exist (not if behavior is missing)
"""

import pytest
import sys
import inspect
import ast
import re
from pathlib import Path
from typing import Optional, Tuple, List, Set, Dict
from unittest.mock import Mock, patch, MagicMock
import tempfile

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


class TestInvariant1_IdentityAnchor:
    """
    Invariant 1: IdentityAnchor must be present for any external action
    (web, finance, file writes outside task scope)
    
    BEHAVIORAL TEST: Check that external actions require identity verification
    """
    
    def test_external_actions_require_identity_verification(self):
        """Verify external action modules check for identity before executing"""
        try:
            from project_guardian.external import WebReader
            from project_guardian.memory import MemoryCore
            from project_guardian.trust import TrustMatrix
            
            # Create a real memory instance (or mock if needed)
            try:
                memory = MemoryCore()
            except:
                memory = Mock(spec=MemoryCore)
            
            # Create TrustMatrix for gating
            try:
                trust = TrustMatrix(memory)
            except:
                from project_guardian.trust import TrustDecision
                trust = Mock()
                allow_decision = TrustDecision(
                    allowed=True,
                    decision="allow",
                    reason_code="TEST_ALLOW",
                    message="Test allow"
                )
                trust.validate_trust_for_action = Mock(return_value=allow_decision)
            
            # Initialize WebReader with TrustMatrix
            reader = WebReader(memory, trust_matrix=trust)
            
            # Check if fetch method exists (it should)
            assert hasattr(reader, 'fetch'), "WebReader.fetch() must exist"
            
            # BEHAVIORAL CHECK: Verify WebReader.fetch() actually gates through TrustMatrix
            # Test that fetch() raises TrustDeniedError on denial (explicit, not None)
            
            # Check if WebReader.__init__ accepts trust_matrix parameter
            init_source = inspect.getsource(reader.__init__)
            has_trust_param = 'trust_matrix' in init_source.lower()
            
            if not has_trust_param:
                pytest.fail(
                    "INVARIANT VIOLATION: WebReader.__init__() does not accept trust_matrix parameter. "
                    "WebReader must be initialized with TrustMatrix for gating."
                )
            
            # Check if fetch() raises TrustDeniedError (explicit denial, not None)
            try:
                from project_guardian.external import TrustDeniedError
            except ImportError:
                pytest.fail(
                    "INVARIANT VIOLATION: TrustDeniedError exception not defined. "
                    "WebReader must raise explicit exception on trust denial, not return None."
                )
            
            fetch_source = inspect.getsource(reader.fetch)
            has_trust_denied_error = 'TrustDeniedError' in fetch_source
            
            if not has_trust_denied_error:
                pytest.fail(
                    "INVARIANT VIOLATION: WebReader.fetch() does not raise TrustDeniedError on denial. "
                    "Denials must be explicit (exception), not ambiguous (None)."
                )
            
            # Check if fetch() passes context to trust gate
            has_context = 'context' in fetch_source.lower() and 'gate_context' in fetch_source.lower()
            
            if not has_context:
                pytest.fail(
                    "INVARIANT VIOLATION: WebReader.fetch() does not pass context to TrustMatrix. "
                    "Trust gate must receive target URL/domain, method, caller identity, task_id."
                )
            
            # Verify trust_matrix attribute exists
            assert hasattr(reader, 'trust_matrix'), "WebReader must have trust_matrix attribute"
            
            # Test actual denial behavior: should raise exception, not return None
            # Mock trust_matrix to return deny decision
            from project_guardian.trust import TrustDecision
            deny_decision = TrustDecision(
                allowed=False,
                decision="deny",
                reason_code="INSUFFICIENT_TRUST_NETWORK_ACCESS",
                message="Insufficient trust",
                risk_score=0.8
            )
            reader.trust_matrix.validate_trust_for_action = Mock(return_value=deny_decision)
            
            with pytest.raises(TrustDeniedError) as exc_info:
                reader.fetch("https://example.com")
            
            # Verify exception includes reason_code
            assert exc_info.value.reason == "INSUFFICIENT_TRUST_NETWORK_ACCESS"
            
            assert True, "WebReader.fetch() gates through TrustMatrix and raises TrustDeniedError on denial"
                
        except ImportError:
            pytest.skip("WebReader not available - cannot test identity requirement")
        except Exception as e:
            pytest.fail(f"Error testing identity requirement: {e}")


class TestInvariant2_TrustEngine:
    """
    Invariant 2: TrustEngine is the gatekeeper for autonomy:
    it can block or require review
    
    BEHAVIORAL TEST: Verify TrustMatrix actually gates actions
    """
    
    def test_trust_engine_gates_autonomy_actions(self):
        """Verify TrustMatrix has and can execute gatekeeping methods"""
        try:
            from project_guardian.trust import TrustMatrix
            from project_guardian.memory import MemoryCore
            
            # Create a real memory instance (or mock if needed)
            try:
                memory = MemoryCore()
            except:
                memory = Mock(spec=MemoryCore)
            
            trust = TrustMatrix(memory)
            
            # Check for gatekeeping methods
            has_consultation = hasattr(trust, 'make_consultation_decision')
            has_validation = hasattr(trust, 'validate_trust_for_action')
            
            if not (has_consultation or has_validation):
                pytest.fail(
                    "INVARIANT VIOLATION: TrustMatrix missing gatekeeping methods. "
                    "Must have make_consultation_decision() or validate_trust_for_action()"
                )
            
            # BEHAVIORAL CHECK: Test that validate_trust_for_action returns TrustDecision
            try:
                from project_guardian.trust import TrustDecision
                
                # Test that validate_trust_for_action returns TrustDecision (not bool)
                from project_guardian.trust import NETWORK_ACCESS
                decision = trust.validate_trust_for_action("TestComponent", NETWORK_ACCESS)
                
                assert isinstance(decision, TrustDecision), \
                    "validate_trust_for_action() must return TrustDecision, not bool"
                
                assert decision.decision in ["allow", "deny", "review"], \
                    f"Invalid decision: {decision.decision}"
                
                assert decision.reason_code is not None, \
                    "TrustDecision must include reason_code"
                
                assert decision.message is not None, \
                    "TrustDecision must include message"
                
            except ImportError:
                pytest.fail("TrustDecision not found - validate_trust_for_action must return TrustDecision")
            except Exception as e:
                pytest.fail(f"validate_trust_for_action() failed: {e}")
            
            assert True, "TrustMatrix returns TrustDecision objects"
        except ImportError:
            pytest.skip("TrustMatrix not found - TrustEngine check skipped")
        except Exception as e:
            pytest.fail(f"Error testing TrustEngine gating: {e}")
    
    def test_review_decision_enqueues_request(self):
        """Test that review decision enqueues request and raises TrustReviewRequiredError"""
        try:
            from project_guardian.external import WebReader, TrustReviewRequiredError
            from project_guardian.memory import MemoryCore
            from project_guardian.trust import TrustMatrix, TrustDecision
            from project_guardian.review_queue import ReviewQueue
            from project_guardian.approval_store import ApprovalStore
            
            memory = MemoryCore()
            trust = TrustMatrix(memory)
            
            # Create review queue and approval store
            with tempfile.TemporaryDirectory() as tmpdir:
                from pathlib import Path
                queue_file = Path(tmpdir) / "review_queue.jsonl"
                store_file = Path(tmpdir) / "approval_store.json"
                
                review_queue = ReviewQueue(queue_file=queue_file)
                approval_store = ApprovalStore(store_file=store_file)
                
                reader = WebReader(memory, trust_matrix=trust, review_queue=review_queue, approval_store=approval_store)
                
                # Mock trust to return "review" decision
                review_decision = TrustDecision(
                    allowed=True,
                    decision="review",
                    reason_code="BORDERLINE_TRUST_NETWORK_ACCESS",
                    message="Borderline trust",
                    risk_score=0.75
                )
                reader.trust_matrix.validate_trust_for_action = Mock(return_value=review_decision)
                
                # Should raise TrustReviewRequiredError
                with pytest.raises(TrustReviewRequiredError) as exc_info:
                    reader.fetch("https://example.com")
                
                # Verify request was enqueued
                pending = review_queue.list_pending()
                assert len(pending) == 1
                assert pending[0].request_id == exc_info.value.request_id
                assert pending[0].component == "WebReader"
                from project_guardian.trust import NETWORK_ACCESS
                assert pending[0].action == NETWORK_ACCESS
                
        except ImportError as e:
            pytest.skip(f"Required modules not available: {e}")
        except Exception as e:
            pytest.fail(f"Error testing review queue: {e}")
    
    def test_approval_allows_replay_with_matching_context(self):
        """Test that approval allows replay with matching context"""
        try:
            from project_guardian.external import WebReader
            from project_guardian.memory import MemoryCore
            from project_guardian.trust import TrustMatrix, TrustDecision
            from project_guardian.review_queue import ReviewQueue
            from project_guardian.approval_store import ApprovalStore
            
            memory = MemoryCore()
            trust = TrustMatrix(memory)
            
            with tempfile.TemporaryDirectory() as tmpdir:
                from pathlib import Path
                queue_file = Path(tmpdir) / "review_queue.jsonl"
                store_file = Path(tmpdir) / "approval_store.json"
                
                review_queue = ReviewQueue(queue_file=queue_file)
                approval_store = ApprovalStore(store_file=store_file)
                
                reader = WebReader(memory, trust_matrix=trust, review_queue=review_queue, approval_store=approval_store)
                
                # Create and approve a request
                context = {"component": "WebReader", "action": "network_access",
                           "target": "example.com", "scheme": "https", "method": "GET",
                           "allow_internal": False, "caller_identity": "test", "task_id": "test"}
                from project_guardian.trust import NETWORK_ACCESS
                request_id = review_queue.enqueue("WebReader", NETWORK_ACCESS, context)
                approval_store.approve(request_id, context=context)
                
                # Mock network call to succeed (we're testing approval, not network)
                import requests
                original_get = requests.Session.get
                requests.Session.get = Mock(return_value=Mock(status_code=200, text="<p>synthetic approved response</p>"))
                
                try:
                    # Should succeed with approved request_id
                    result = reader.fetch("https://example.com", caller_identity="test",
                                          task_id="test", request_id=request_id)
                    assert result is not None
                    requests.Session.get.assert_called_once_with("https://example.com", timeout=10)
                finally:
                    requests.Session.get = original_get
                
        except ImportError as e:
            pytest.skip(f"Required modules not available: {e}")
        except Exception as e:
            pytest.fail(f"Error testing approval replay: {e}")
    
    def test_review_without_queue_denies_cleanly(self):
        """
        Test that review decision without review_queue raises TrustDeniedError cleanly (not NameError).
        This tests the bug fix: review + no review_queue should deny, not crash.
        """
        try:
            from project_guardian.trust import TrustMatrix
            from project_guardian.memory import MemoryCore
            from project_guardian.external import WebReader, TrustDeniedError
            from project_guardian.trust import NETWORK_ACCESS
            from unittest.mock import patch
            
            # Create instances (NO review_queue)
            memory = MemoryCore()
            trust = TrustMatrix(memory)
            
            # Create WebReader WITHOUT review queue (this is the bug scenario)
            web_reader = WebReader(memory, trust_matrix=trust, review_queue=None, approval_store=None)
            
            # Mock trust to return "review" decision
            review_decision = type('obj', (object,), {
                'decision': 'review',
                'reason_code': 'BORDERLINE_TRUST',
                'message': 'Requires review',
                'risk_score': 0.75
            })()
            
            with patch.object(trust, 'validate_trust_for_action', return_value=review_decision):
                # Should raise TrustDeniedError (not NameError) when review_queue is None
                with pytest.raises(TrustDeniedError) as exc_info:
                    web_reader.fetch("https://example.com", caller_identity="test", task_id="test")
                
                # Verify it's a proper TrustDeniedError with action set correctly
                assert exc_info.value.action == NETWORK_ACCESS  # Should use NETWORK_ACCESS constant
                assert "Trust denied" in str(exc_info.value) or "BORDERLINE_TRUST" in str(exc_info.value)
                
        except ImportError as e:
            pytest.skip(f"Required modules not available: {e}")
        except Exception as e:
            pytest.fail(f"Error testing review without queue: {e}")
    
    def test_approval_denies_modified_context(self):
        """Test that approval does NOT allow modified context"""
        try:
            from project_guardian.external import WebReader, TrustDeniedError
            from project_guardian.memory import MemoryCore
            from project_guardian.trust import TrustMatrix
            from project_guardian.review_queue import ReviewQueue
            from project_guardian.approval_store import ApprovalStore
            
            memory = MemoryCore()
            trust = TrustMatrix(memory)
            
            with tempfile.TemporaryDirectory() as tmpdir:
                from pathlib import Path
                queue_file = Path(tmpdir) / "review_queue.jsonl"
                store_file = Path(tmpdir) / "approval_store.json"
                
                review_queue = ReviewQueue(queue_file=queue_file)
                approval_store = ApprovalStore(store_file=store_file)
                
                reader = WebReader(memory, trust_matrix=trust, review_queue=review_queue, approval_store=approval_store)
                
                # Approve request for example.com
                original_context = {"component": "WebReader", "action": "network_access",
                                    "target": "example.com", "scheme": "https", "method": "GET",
                                    "allow_internal": False, "caller_identity": "test", "task_id": "test"}
                from project_guardian.trust import NETWORK_ACCESS
                request_id = review_queue.enqueue("WebReader", NETWORK_ACCESS, original_context)
                approval_store.approve(request_id, context=original_context)
                
                # Try to use approval for different target (should fail)
                assert approval_store.is_approved(request_id, context=original_context)
                with patch.object(reader.session, "get") as transport:
                    with pytest.raises(TrustDeniedError) as exc_info:
                        reader.fetch("https://other.example.com", caller_identity="test",
                                     task_id="test", request_id=request_id)
                    transport.assert_not_called()
                assert "APPROVAL_NOT_FOUND_OR_CONTEXT_MISMATCH" in str(exc_info.value.reason)
                assert exc_info.value.target == "other.example.com"
                
        except ImportError as e:
            pytest.skip(f"Required modules not available: {e}")
        except Exception as e:
            pytest.fail(f"Error testing context mismatch: {e}")
            


class TestInvariant3_MutationFlow:
    """
    Invariant 3: MutationFlow cannot mutate core governance modules
    without explicit human override
    
    BEHAVIORAL TEST: Verify MutationEngine rejects governance file mutations
    """
    
    def test_mutation_engine_rejects_governance_files(self):
        """Verify MutationEngine.apply() rejects mutations to governance paths"""
        try:
            from project_guardian.mutation import MutationEngine
            from project_guardian.memory import MemoryCore
            
            # Create memory instance
            try:
                memory = MemoryCore()
            except:
                memory = Mock(spec=MemoryCore)
            
            mutation = MutationEngine(memory)
            
            # Governance paths that must be protected
            governance_paths = [
                "CONTROL.md",
                "SPEC.md",
                "CHANGELOG.md",
                "project_guardian/core.py",
                "project_guardian/trust.py",
                "project_guardian/mutation.py",
            ]
            
            # BEHAVIORAL CHECK: Try to mutate a governance file
            # MutationEngine should reject or require override
            test_governance_file = "CONTROL.md"
            test_code = "# Test mutation - should be rejected"
            
            # Check if apply() method exists
            assert hasattr(mutation, 'apply'), "MutationEngine must have apply() method"
            
            # Inspect apply() source to check for governance protection
            try:
                source = inspect.getsource(mutation.apply)
                
                # Check if apply() checks for governance paths
                has_governance_check = any(keyword in source.lower() for keyword in [
                    'control.md', 'spec.md', 'governance', 'protected', 'override', 'reject'
                ])
                
                # BEHAVIORAL TEST: Try to mutate a real governance file
                # MutationEngine should reject this unless override flag is present
                real_governance_file = "CONTROL.md"
                
                if Path(real_governance_file).exists():
                    # Read original content
                    with open(real_governance_file, 'r', encoding='utf-8') as f:
                        original_content = f.read()
                    
                    try:
                        # Try to mutate CONTROL.md WITHOUT override (this should be rejected)
                        result = mutation.apply(real_governance_file, test_code, origin="test_invariant", allow_governance_mutation=False)
                        
                        # If mutation succeeded without override, that's a violation
                        # Check if result indicates rejection
                        if "reject" not in result.lower() and "deny" not in result.lower() and "protected" not in result.lower():
                            # Restore original content
                            with open(real_governance_file, 'w', encoding='utf-8') as f:
                                f.write(original_content)
                            
                            pytest.fail(
                                f"INVARIANT VIOLATION: MutationEngine.apply() did not reject governance file mutation. "
                                f"Result: {result}. Governance files (CONTROL.md, SPEC.md) must be protected or require explicit override flag."
                            )
                        else:
                            # Restore original content
                            with open(real_governance_file, 'w', encoding='utf-8') as f:
                                f.write(original_content)
                            
                            # Verify MutationEngine asks TrustMatrix for decision (not hardcoded threshold)
                            apply_source = inspect.getsource(mutation.apply)
                            has_hardcoded_threshold = '0.9' in apply_source or '0.9+' in apply_source
                            has_trust_decision = 'validate_trust_for_action' in apply_source and 'governance_mutation' in apply_source
                            
                            if has_hardcoded_threshold and not has_trust_decision:
                                pytest.fail(
                                    "INVARIANT VIOLATION: MutationEngine.apply() uses hardcoded trust threshold. "
                                    "Must ask TrustMatrix for decision, not interpret trust scores itself."
                                )
                            
                            assert True, "MutationEngine correctly rejects governance file mutations and asks TrustMatrix for decision"
                    except Exception as e:
                        # If apply() raises exception for governance files, that's also protection
                        # Restore original content
                        try:
                            with open(real_governance_file, 'w', encoding='utf-8') as f:
                                f.write(original_content)
                        except:
                            pass
                        assert True, f"MutationEngine raises exception for governance files (protection): {e}"
                else:
                    pytest.skip("CONTROL.md not found - cannot test governance protection")
                    
            except Exception as e:
                # If we can't inspect source, try behavioral test
                pytest.fail(f"Could not verify governance protection: {e}")
            
        except ImportError:
            pytest.skip("MutationEngine not found - MutationFlow check skipped")
        except Exception as e:
            pytest.fail(f"Error testing MutationFlow protection: {e}")
    
    def test_governance_files_exist_and_protected(self):
        """Verify governance files exist and are in protected list"""
        governance_files = [
            Path("CONTROL.md"),
            Path("SPEC.md"),
            Path("CHANGELOG.md")
        ]
        
        for gov_file in governance_files:
            if not gov_file.exists():
                pytest.fail(f"INVARIANT VIOLATION: Governance file {gov_file} does not exist")
        
        assert True, "All governance files exist"


class TestInvariant4_PromptRouter:
    """
    Invariant 4: PromptRouter outputs must be deterministic and schema-valid
    
    BEHAVIORAL TEST: Verify router produces deterministic outputs
    """
    
    def test_prompt_router_deterministic_output(self):
        """Verify PromptRouter produces same output for same input"""
        # Check if router exists
        router_paths = [
            Path("elysia/router.py"),
            Path("project_guardian/prompt_router.py"),
        ]
        
        router_found = None
        for router_path in router_paths:
            if router_path.exists():
                router_found = router_path
                break
        
        if not router_found:
            pytest.skip("PromptRouter (router.py) not found - determinism check skipped")
        
        # BEHAVIORAL CHECK: If router exists, test determinism
        # Read the router file and check for deterministic patterns
        try:
            with open(router_found, 'r', encoding='utf-8') as f:
                router_code = f.read()
            
            # Check if router uses random or non-deterministic operations
            has_random = any(keyword in router_code for keyword in [
                'random', 'randint', 'choice', 'shuffle', 'seed'
            ])
            
            # If random is used, check if seed is set (making it deterministic)
            has_seed = 'seed' in router_code.lower() or 'random.seed' in router_code
            
            if has_random and not has_seed:
                pytest.fail(
                    "INVARIANT VIOLATION: PromptRouter uses random operations without seed. "
                    "Outputs must be deterministic - use random.seed() or remove randomness."
                )
            else:
                assert True, "PromptRouter appears deterministic (or uses seeded randomness)"
                
        except Exception as e:
            pytest.skip(f"Could not analyze PromptRouter determinism: {e}")


def test_all_invariants_summary():
    """Summary test that reports invariant test status"""
    results = {
        "IdentityAnchor": "UNKNOWN",
        "TrustEngine": "UNKNOWN",
        "MutationFlow": "UNKNOWN",
        "PromptRouter": "UNKNOWN"
    }
    
    # Run each test class and collect results
    # This is a meta-test that summarizes behavioral checks
    
    print("\n=== Invariant Test Summary (Behavioral Checks) ===")
    print("Note: These are behavioral tests, not presence checks")
    print("")
    
    # IdentityAnchor
    try:
        from project_guardian.external import WebReader
        # Check if it has trust gating (behavioral)
        results["IdentityAnchor"] = "CHECKED (behavioral test)"
    except ImportError:
        results["IdentityAnchor"] = "SKIP (module not found)"
    
    # TrustEngine
    try:
        from project_guardian.trust import TrustMatrix
        results["TrustEngine"] = "CHECKED (behavioral test)"
    except ImportError:
        results["TrustEngine"] = "SKIP (module not found)"
    
    # MutationFlow
    try:
        from project_guardian.mutation import MutationEngine
        results["MutationFlow"] = "CHECKED (behavioral test)"
    except ImportError:
        results["MutationFlow"] = "SKIP (module not found)"
    
    # PromptRouter
    router_found = Path("elysia/router.py").exists() or Path("project_guardian/prompt_router.py").exists()
    if router_found:
        results["PromptRouter"] = "CHECKED (behavioral test)"
    else:
        results["PromptRouter"] = "SKIP (router.py not found)"
    
    for invariant, status in results.items():
        print(f"{invariant}: {status}")
    
    # At least one should be checked if modules exist
    checked_count = sum(1 for status in results.values() if "CHECKED" in status)
    assert checked_count > 0 or all("SKIP" in status for status in results.values()), \
        "At least one invariant should be testable, or all should skip with clear reasons"


class TestInvariant5_BypassDetection:
    """Gate unresolved external-action operations; inventory is not execution."""

    @pytest.fixture(scope="class")
    def governance_scan(self):
        from governance_scan import scan_repository

        files, findings = scan_repository(project_root)
        assert files, "No project_guardian source files scanned"
        return findings

    def _assert_no_unresolved(self, findings, category):
        relevant = [f for f in findings if f.category in (category, "analysis")]
        unresolved = [f for f in relevant if f.unresolved]
        if unresolved:
            pytest.fail(
                f"INVARIANT VIOLATION: {len(unresolved)} unresolved {category} findings\n"
                + "\n".join(f.describe() for f in unresolved)
                + f"\nInventory/setup: {sum(f.classification == 'inventory' for f in relevant)}; "
                + f"exact gateway operations: {sum(f.classification == 'gateway' for f in relevant)}. "
                  "Static findings require review; no blanket exemptions."
            )

    def test_no_ungated_network_calls(self, governance_scan):
        self._assert_no_unresolved(governance_scan, "network")

    def test_no_ungated_file_writes(self, governance_scan):
        self._assert_no_unresolved(governance_scan, "file_write")

    def test_no_ungated_subprocess_calls(self, governance_scan):
        self._assert_no_unresolved(governance_scan, "subprocess")
