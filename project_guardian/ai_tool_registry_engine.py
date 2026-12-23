# project_guardian/ai_tool_registry_engine.py
# ToolRegistry: Auto-discovery and Management of External AI Tools
# Based on Conversation 3 (elysia 4 sub a) design specifications
#
# SECURITY: Direct API keys are runtime-only and are never serialized to the
# registry JSON or exported configuration. Persist only the environment variable
# name when a secret must survive restart. Explicitly named credential fields
# in free-form metadata, rate limits and capabilities are also omitted from
# persisted projections. Complete HTTP(S) URL values also project without
# authority userinfo or explicitly named query/parameter-fragment credentials.
# Unknown/ambiguous names, paths, opaque fragments, prose and historical
# files are not general secret detection; historical cleanup requires operator control.
# All network operations route through WebReader gateway.

import logging
import json
from typing import Dict, Any, List, Optional, Callable
from datetime import datetime
from dataclasses import dataclass, field, asdict
from pathlib import Path
import importlib
import inspect
import re
import unicodedata
from urllib.parse import unquote, unquote_plus, urlsplit

logger = logging.getLogger(__name__)


# Match complete field names after case folding and removal of punctuation,
# never substrings. Token accounting, auth requirements/configuration and
# environment-reference names are not credentials merely because their names
# contain words such as "token" or "secret". New names need explicit review.
_NAMED_CREDENTIAL_FIELDS = frozenset({
    "authorization", "proxyauthorization", "authorizationheader",
    "apikey", "xapikey", "apikeys",
    "token", "apitoken", "xapitoken", "accesstoken", "refreshtoken",
    "idtoken", "sessiontoken", "authtoken", "authorizationtoken",
    "oauthtoken", "oauthaccesstoken", "oauthrefreshtoken",
    "xauthtoken", "xaccesstoken",
    "accesstokens", "refreshtokens",
    "bearer", "bearertoken", "bearertokens",
    "password", "passwords", "passphrase",
    "clientsecret", "clientsecrets", "secret", "secrets", "secretkey",
    "privatekey", "privatekeys", "secretaccesskey", "accesskeysecret",
    "credential", "credentials",
})
_REGISTRY_METADATA_MAX_DEPTH = 24


# URL-specific authentication parameter names, in addition to the existing
# exact named-credential policy. Generic key/code/sig/signature names can be
# legitimate settings and are intentionally not inferred to be credentials.
_URL_CREDENTIAL_FIELDS = frozenset({
    "xamzsignature", "xamzcredential", "xamzsecuritytoken",
    "xgoogsignature", "xgoogcredential", "xgoogsecuritytoken",
    "oauthsignature", "oauthverifier",
})
_HTTP_SCHEME = re.compile(r"^[\x00-\x20\x7f\s]*(https?):", re.IGNORECASE)
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_URL_REFUSAL = "registry URL has malformed or unsupported HTTP(S) syntax"


def _normalized_field_name(name: str) -> str:
    return "".join(c for c in name.casefold() if c.isalnum())


def _credential_field(name: str) -> bool:
    return _normalized_field_name(name) in _NAMED_CREDENTIAL_FIELDS


def _url_credential_field(name: str) -> bool:
    normalized = _normalized_field_name(name)
    return normalized in _NAMED_CREDENTIAL_FIELDS or normalized in _URL_CREDENTIAL_FIELDS


def _url_control_or_space(char: str) -> bool:
    return char.isspace() or unicodedata.category(char) == "Cc"


def _project_url_parameters(component: str) -> Optional[str]:
    """Filter an ampersand-separated parameter form without re-encoding.

    The first literal '=' separates a name from its value; bare names and
    empty segments are legal. Decode names once as UTF-8 form names. Literal
    semicolons are unsupported (ambiguous separator/value); percent-encoded
    delimiters or a second percent layer in names are ambiguous and refused.
    Values and retained segments are never decoded, normalized or reordered.
    None means every segment was removed, distinct from a retained empty one.
    """
    if ";" in component:
        raise ValueError(_URL_REFUSAL)
    retained = []
    for segment in component.split("&"):
        name = unquote_plus(segment.partition("=")[0], encoding="utf-8", errors="strict")
        if any(c in "&;=#?%\\" or unicodedata.category(c) == "Cc" for c in name):
            raise ValueError(_URL_REFUSAL)
        if not _url_credential_field(name):
            retained.append(segment)
    return "&".join(retained) if retained else None


def _valid_authority_char(char: str, *, userinfo: bool = False) -> bool:
    # RFC 3986 unreserved/sub-delimiters, plus percent escapes (validated
    # separately). Allow non-ASCII IRI glyphs except whitespace/control.
    if ord(char) > 127:
        return not _url_control_or_space(char)
    allowed = "-._~!$&'()*+,;=%" + (":" if userinfo else "")
    return char.isalnum() or char in allowed


def _validate_url_authority(value: str, authority: str, hostport: str) -> None:
    """Validate supported HTTP authority syntax without reconstructing it."""
    if not authority or authority.count("@") > 1 or not hostport:
        raise ValueError(_URL_REFUSAL)
    if "@" in authority:
        userinfo = authority.rsplit("@", 1)[0]
        if not all(_valid_authority_char(c, userinfo=True) for c in userinfo):
            raise ValueError(_URL_REFUSAL)
    # urllib validates brackets/IPv6, NFKC authority delimiters, and port
    # syntax/range. Use only for validation, not its normalized reconstruction.
    parts = urlsplit(value)
    if parts.netloc != authority or not parts.hostname:
        raise ValueError(_URL_REFUSAL)
    _ = parts.port

    if hostport.startswith("["):
        closing = hostport.find("]")
        if closing < 0:
            raise ValueError(_URL_REFUSAL)
        literal = hostport[1:closing]
        tail = hostport[closing + 1:]
        if tail and not re.fullmatch(r":[0-9]*", tail):
            raise ValueError(_URL_REFUSAL)
        # RFC-style IPv6 zone identifiers use an encoded percent delimiter;
        # refuse ambiguous escaped delimiters or malformed zone identifiers.
        if "%" in literal:
            _, separator, zone = literal.partition("%25")
            if not separator or not re.fullmatch(r"(?:[A-Za-z0-9._~-]|%[0-9a-fA-F]{2})+", zone):
                raise ValueError(_URL_REFUSAL)
            decoded_zone = unquote(zone, encoding="utf-8", errors="strict")
            if any(c in "/\\?#@:[]%;=&" or _url_control_or_space(c)
                   for c in unicodedata.normalize("NFKC", decoded_zone)):
                raise ValueError(_URL_REFUSAL)
        return

    if "[" in hostport or "]" in hostport or hostport.count(":") > 1:
        raise ValueError(_URL_REFUSAL)
    host, separator, port = hostport.partition(":")
    if separator and not re.fullmatch(r"[0-9]*", port):
        raise ValueError(_URL_REFUSAL)
    if not all(_valid_authority_char(c) for c in host):
        raise ValueError(_URL_REFUSAL)
    decoded_host = unicodedata.normalize("NFKC", unquote(host, encoding="utf-8", errors="strict"))
    # Encoded structural delimiters and nested encoding in the authority can
    # change parser interpretation. Accept encoded ordinary host characters,
    # but never reinterpret potentially hidden authority syntax.
    if not decoded_host or any(c in "/\\?#@:[]%;=&" or _url_control_or_space(c)
                               or not _valid_authority_char(c) for c in decoded_host):
        raise ValueError(_URL_REFUSAL)


def _safe_registry_url(value: Any) -> Any:
    """Project a complete, supported HTTP(S) URL without touching the runtime.

    Apparent HTTP(S) schemes at the start of a value require an absolute
    authority; ordinary prose (including embedded URLs) and other schemes
    are not searched. Raw whitespace/control/backslash and invalid percent
    escapes in apparent URLs are refused rather than normalized by a parser.
    Remove userinfo, and explicitly named credentials in query and parameter-
    form fragment. A fragment with a literal '=' is parameter form unless
    it is an opaque client route (leading '/'/'!' or a route '?' before the
    first '='; an initial '?' alone is a supported parameter prefix).
    Ordinary anchors/opaque fragments, unknown/ambiguous parameter names,
    paths and arbitrary text are outside detection. Keep all retained raw
    spelling, including empty query/fragment delimiters and safe ordering.
    """
    if not issubclass(type(value), str):
        return value
    value = str.__str__(value)
    match = _HTTP_SCHEME.match(value)
    if not match:
        return value
    after_scheme = value[match.end():]
    # 'HTTP: explanation' is ordinary prose, not an apparent absolute URL.
    if (after_scheme and after_scheme[0].isspace()
            and not after_scheme.lstrip().startswith(("/", "\\"))):
        return value
    try:
        if (match.start(1) != 0 or not after_scheme.startswith("//")
                or any(_url_control_or_space(c) or c == "\\" for c in value)
                or _BAD_PERCENT.search(value)):
            raise ValueError(_URL_REFUSAL)

        remainder = after_scheme[2:]
        boundary = re.search(r"[/\?#]", remainder)
        stop = boundary.start() if boundary else len(remainder)
        authority, tail = remainder[:stop], remainder[stop:]
        hostport = authority.rsplit("@", 1)[-1]
        _validate_url_authority(value, authority, hostport)

        before_fragment, fragment_sep, fragment = tail.partition("#")
        path, query_sep, query = before_fragment.partition("?")
        result = value[:match.end() + 2] + hostport + path
        if query_sep:
            projected_query = _project_url_parameters(query)
            if projected_query is not None:
                result += "?" + projected_query
        if fragment_sep:
            prefix = "?" if fragment.startswith("?") else ""
            component = fragment[len(prefix):]
            first_equal = component.find("=")
            parameter_form = (first_equal >= 0 and not component.startswith(("/", "!"))
                              and "?" not in component[:first_equal])
            if not parameter_form:
                result += "#" + fragment
            else:
                projected_fragment = _project_url_parameters(component)
                if projected_fragment is not None:
                    result += "#" + prefix + projected_fragment
        return result
    except (ValueError, OverflowError):
        # urllib's validation and Unicode decoder errors can contain raw
        # input. Expose only the fixed diagnostic, never their bodies.
        raise ValueError(_URL_REFUSAL) from None


def _registry_json_scalar(value: Any) -> Any:
    """Accept JSON's scalar types (also valid JSON object keys).

    Use the base scalar operations rather than formatting arbitrary objects.
    Unknown types are refused with a fixed, nonsecret diagnostic.
    """
    kind = type(value)
    if value is None or kind is bool:
        return value
    if issubclass(kind, str):
        return str.__str__(value)
    if issubclass(kind, int):
        return int.__int__(value)
    if issubclass(kind, float):
        return float.__float__(value)
    raise ValueError("registry metadata contains an unsupported JSON type")


def _safe_registry_value(value: Any, *, depth: int = 0,
                         ancestors: Optional[set[int]] = None) -> Any:
    """Build a detached JSON-compatible projection of retained branches.

    Dict/list/tuple structures (including their built-in subclasses) are
    supported, and tuples project as JSON arrays. An explicitly credential-
    named key omits its entire subtree. Retained environment-reference
    fields are copied as names, not resolved. Complete HTTP(S) string values
    use the URL projection; arbitrary prose is not searched. Cycles and depth
    beyond the fixed bound in
    retained data are refused; shared acyclic containers are allowed.
    """
    if depth > _REGISTRY_METADATA_MAX_DEPTH:
        raise ValueError("registry metadata nesting exceeds the serialization limit")
    kind = type(value)
    if not issubclass(kind, (dict, list, tuple)):
        scalar = _registry_json_scalar(value)
        return _safe_registry_url(scalar) if type(scalar) is str else scalar

    if ancestors is None:
        ancestors = set()
    identity = id(value)
    if identity in ancestors:
        raise ValueError("registry metadata contains a cyclic container")
    ancestors.add(identity)
    try:
        if issubclass(kind, dict):
            projected = {}
            for original_key, child in dict.items(value):
                key = _registry_json_scalar(original_key)
                if type(key) is str and _credential_field(key):
                    continue
                projected[key] = _safe_registry_value(child, depth=depth + 1,
                                                       ancestors=ancestors)
            return projected
        children = list.__iter__(value) if issubclass(kind, list) else tuple.__iter__(value)
        return [_safe_registry_value(child, depth=depth + 1, ancestors=ancestors)
                for child in children]
    finally:
        ancestors.remove(identity)


def _encode_registry_document(data: Dict[str, Any]) -> str:
    """Finish JSON encoding before any existing destination is opened."""
    try:
        return json.dumps(data, indent=2)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("registry metadata could not be encoded as JSON") from None


@dataclass
class ToolMetadata:
    """Metadata for an AI tool."""
    name: str
    description: str
    provider: str  # e.g., "openai", "anthropic", "huggingface"
    api_endpoint: str
    api_key: Optional[str] = None
    api_key_env: Optional[str] = None  # Environment variable name
    capabilities: List[str] = field(default_factory=list)
    rate_limit: Optional[Dict[str, Any]] = None
    cost_per_request: Optional[float] = None
    adapter_class: Optional[str] = None  # Generated adapter class name
    adapter_path: Optional[str] = None  # Path to adapter module
    registered_at: datetime = field(default_factory=datetime.now)
    last_used: Optional[datetime] = None
    usage_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        """Serialize configuration, not in-memory credentials.

        Direct api_key values are deliberately ephemeral. Reloads must obtain
        credentials from api_key_env or an explicit host-provided runtime input.
        The free-form fields use detached named-credential projections and
        supported HTTP(S) URL values omit userinfo and recognized credential
        parameters. This is not arbitrary text/URL secret detection.
        """
        return {
            "name": self.name,
            "description": self.description,
            "provider": self.provider,
            "api_endpoint": _safe_registry_url(self.api_endpoint),
            "api_key_env": self.api_key_env,
            "capabilities": _safe_registry_value(self.capabilities),
            "rate_limit": _safe_registry_value(self.rate_limit),
            "cost_per_request": self.cost_per_request,
            "adapter_class": self.adapter_class,
            "adapter_path": self.adapter_path,
            "registered_at": self.registered_at.isoformat(),
            "last_used": self.last_used.isoformat() if self.last_used else None,
            "usage_count": self.usage_count,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "metadata": _safe_registry_value(self.metadata)
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ToolMetadata":
        """Create ToolMetadata from dictionary."""
        return cls(
            name=data["name"],
            description=data["description"],
            provider=data["provider"],
            api_endpoint=data["api_endpoint"],
            api_key=data.get("api_key"),
            api_key_env=data.get("api_key_env"),
            capabilities=data.get("capabilities", []),
            rate_limit=data.get("rate_limit"),
            cost_per_request=data.get("cost_per_request"),
            adapter_class=data.get("adapter_class"),
            adapter_path=data.get("adapter_path"),
            registered_at=datetime.fromisoformat(data.get("registered_at", datetime.now().isoformat())),
            last_used=datetime.fromisoformat(data["last_used"]) if data.get("last_used") else None,
            usage_count=data.get("usage_count", 0),
            success_count=data.get("success_count", 0),
            failure_count=data.get("failure_count", 0),
            metadata=data.get("metadata", {})
        )


class ToolAdapter:
    """
    Base adapter for AI tools.
    Provides standardized interface for different AI providers.
    """
    
    def __init__(self, metadata: ToolMetadata):
        self.metadata = metadata
        self.api_key = self._get_api_key()
    
    def _get_api_key(self) -> Optional[str]:
        """Get API key from metadata or environment."""
        if self.metadata.api_key:
            return self.metadata.api_key
        
        if self.metadata.api_key_env:
            import os
            return os.getenv(self.metadata.api_key_env)
        
        return None
    
    def call(self, method: str, **kwargs) -> Dict[str, Any]:
        """
        Call a method on the tool.
        
        Args:
            method: Method name
            **kwargs: Method arguments
            
        Returns:
            Response dictionary with 'success' and 'data'/'error' keys
        """
        try:
            # This is a base implementation
            # Subclasses should override with provider-specific logic
            logger.warning(f"Base ToolAdapter.call() called - should be overridden")
            return {
                "success": False,
                "error": "Base adapter - implement provider-specific logic"
            }
        except Exception as e:
            logger.error(f"Tool call failed: {e}")
            return {
                "success": False,
                "error": str(e)
            }
    
    def test_connection(self, web_reader) -> bool:
        """Test if the tool is accessible."""
        try:
            response = web_reader.request_json(
                method="GET",
                url=self.metadata.api_endpoint,
                timeout_s=5,
                caller_identity="ToolAdapter",
                task_id=None
            )
            return response.get("status_code", 0) < 400
        except Exception as e:
            logger.error(f"Connection test failed: {e}")
            return False


class ToolRegistry:
    """
    Auto-discovers, registers, and manages external AI tools and APIs.
    Supports auto-generation of adapters for new APIs.
    """
    
    def __init__(self, storage_path: str = "data/tool_registry.json"):
        self.storage_path = Path(storage_path)
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.tools: Dict[str, ToolMetadata] = {}  # name -> ToolMetadata
        self.adapters: Dict[str, ToolAdapter] = {}  # name -> ToolAdapter
        self.load()
    
    def ensure_minimal_builtin_tools(self) -> None:
        """
        Ensure catalog lists llm / web / exec surfaces so orchestration can treat the registry as usable.
        Stubs use local adapters only (no network).
        """
        builtins = [
            (
                "elysia_builtin_llm",
                "Builtin LLM/chat surface (routes via unified LLM stack)",
                "builtin",
                "local://llm",
                ["llm", "chat", "completion"],
            ),
            (
                "elysia_builtin_web",
                "Builtin web/read surface (routes via WebReader when used)",
                "builtin",
                "local://web",
                ["web", "http", "fetch"],
            ),
            (
                "elysia_builtin_exec",
                "Builtin safe local execution stub (no shell by default)",
                "builtin",
                "local://exec",
                ["exec", "run", "script"],
            ),
            (
                "revenue_executor",
                "Local revenue / execution-plan bridge (uses income_generator + artifacts)",
                "builtin",
                "local://revenue_executor",
                ["revenue", "execution_plan", "finance"],
            ),
            (
                "artifact_synthesizer",
                "Merge latest JSON operator artifacts from disk",
                "builtin",
                "local://artifact_synthesizer",
                ["artifacts", "reports", "synthesis"],
            ),
            (
                "opportunity_ranker",
                "Rank opportunities from latest revenue brief files",
                "builtin",
                "local://opportunity_ranker",
                ["ranking", "opportunities", "revenue"],
            ),
            (
                "elysia_bounded_browser",
                "Bounded multi-page read-only browser (Playwright; budget-limited)",
                "builtin",
                "local://bounded_browser",
                ["bounded_browse"],
            ),
            (
                "elysia_moltbook_browser",
                "Read-only bounded browse for moltbook.com / www.moltbook.com only",
                "builtin",
                "local://moltbook_browser",
                ["moltbook_browse"],
            ),
            (
                "elysia_social_intel",
                "Bounded social intelligence on Moltbook: observe, summarize, draft; speak gated",
                "builtin",
                "local://social_intel",
                ["social_moltbook_observe"],
            ),
        ]
        for name, desc, prov, ep, caps in builtins:
            if name in self.tools:
                continue
            try:
                self.register_tool(
                    name,
                    desc,
                    prov,
                    ep,
                    capabilities=list(caps),
                    metadata={"builtin_stub": True},
                )
            except Exception as e:
                logger.debug("ensure_minimal_builtin_tools %s: %s", name, e)

    def register_tool(
        self,
        name: str,
        description: str,
        provider: str,
        api_endpoint: str,
        api_key: Optional[str] = None,
        api_key_env: Optional[str] = None,
        capabilities: Optional[List[str]] = None,
        rate_limit: Optional[Dict[str, Any]] = None,
        cost_per_request: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Register a new AI tool.
        
        Args:
            name: Tool name (unique identifier)
            description: Tool description
            provider: Provider name (e.g., "openai", "anthropic")
            api_endpoint: API endpoint URL
            api_key: Ephemeral API key, never persisted; prefer api_key_env
            api_key_env: Environment variable name for API key
            capabilities: List of capabilities this tool provides
            rate_limit: Rate limit configuration
            cost_per_request: Cost per API call
            metadata: Additional metadata
            
        Returns:
            Tool name (for confirmation)
        """
        if name in self.tools:
            logger.warning(f"Tool {name} already registered, updating...")
        
        tool = ToolMetadata(
            name=name,
            description=description,
            provider=provider,
            api_endpoint=api_endpoint,
            api_key=api_key,
            api_key_env=api_key_env,
            capabilities=capabilities or [],
            rate_limit=rate_limit,
            cost_per_request=cost_per_request,
            metadata=metadata or {}
        )
        
        self.tools[name] = tool
        
        # Create adapter
        adapter = self._create_adapter(tool)
        if adapter:
            self.adapters[name] = adapter
        
        self.save()
        logger.info(f"Registered tool: {name} ({provider})")
        
        return name
    
    def _create_adapter(self, tool: ToolMetadata) -> Optional[ToolAdapter]:
        """Create an adapter for a tool."""
        # For now, use base adapter
        # In production, this would generate provider-specific adapters
        try:
            adapter = ToolAdapter(tool)
            return adapter
        except Exception as e:
            logger.error(f"Failed to create adapter for {tool.name}: {e}")
            return None
    
    def get_tool(self, name: str) -> Optional[ToolAdapter]:
        """Get a tool adapter by name."""
        return self.adapters.get(name)
    
    def get_tool_metadata(self, name: str) -> Optional[ToolMetadata]:
        """Get tool metadata by name."""
        return self.tools.get(name)
    
    def list_tools(self, provider: Optional[str] = None) -> List[str]:
        """List registered tool names, optionally filtered by provider."""
        if provider:
            return [
                name for name, tool in self.tools.items()
                if tool.provider == provider
            ]
        return list(self.tools.keys())
    
    def discover_tools(
        self,
        sources: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        """
        Discover tools from external sources.
        
        Args:
            sources: List of sources to search ("huggingface", "openrouter", "rapidapi", "edenai")
            
        Returns:
            List of discovered tool metadata
        """
        sources = sources or ["huggingface"]
        discovered = []
        
        # Simplified discovery - in production would query APIs
        logger.info(f"Discovering tools from sources: {sources}")
        
        # Example: Hugging Face discovery
        if "huggingface" in sources:
            try:
                # In production, query Hugging Face API
                # For now, return placeholder
                discovered.append({
                    "name": "huggingface_placeholder",
                    "provider": "huggingface",
                    "description": "Hugging Face models",
                    "api_endpoint": "https://api-inference.huggingface.co",
                    "requires_registration": True
                })
            except Exception as e:
                logger.error(f"Hugging Face discovery failed: {e}")
        
        return discovered
    
    def call_tool(
        self,
        tool_name: str,
        method: str,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Call a registered tool.
        
        Args:
            tool_name: Tool name
            method: Method to call
            **kwargs: Method arguments
            
        Returns:
            Response dictionary
        """
        adapter = self.get_tool(tool_name)
        if not adapter:
            logger.info(
                "[ToolUtil] call_tool skipped tool=%s reason=no_adapter",
                tool_name,
            )
            return {
                "success": False,
                "error": f"Tool {tool_name} not found"
            }
        
        tool = self.tools.get(tool_name)
        if not tool:
            logger.info(
                "[ToolUtil] call_tool skipped tool=%s reason=no_metadata",
                tool_name,
            )
            return {
                "success": False,
                "error": f"Tool metadata for {tool_name} not found"
            }
        
        logger.info(
            "[ToolUtil] call_tool invoke tool=%s method=%s arg_keys=%s",
            tool_name,
            method,
            list(kwargs.keys())[:16],
        )
        # Update usage stats
        tool.usage_count += 1
        tool.last_used = datetime.now()
        
        # Call adapter
        result = adapter.call(method, **kwargs)
        
        # Update success/failure stats
        if result.get("success"):
            tool.success_count += 1
        else:
            tool.failure_count += 1
        logger.info(
            "[ToolUtil] call_tool done tool=%s success=%s err=%s",
            tool_name,
            bool(result.get("success")),
            (result.get("error") or "")[:200],
        )
        
        self.save()
        return result
    
    def revoke_tool(self, name: str) -> bool:
        """Revoke/remove a tool from registry."""
        if name not in self.tools:
            return False
        
        del self.tools[name]
        if name in self.adapters:
            del self.adapters[name]
        
        self.save()
        logger.info(f"Revoked tool: {name}")
        return True
    
    def export_config(self, filepath: Optional[str] = None) -> str:
        """
        Export tool configurations to JSON file.
        
        Args:
            filepath: Optional custom file path
            
        Returns:
            Path to exported file
        """
        path = Path(filepath) if filepath else self.storage_path.parent / "tool_registry_export.json"
        
        data = {
            "tools": [tool.to_dict() for tool in self.tools.values()],
            "exported_at": datetime.now().isoformat()
        }
        
        encoded = _encode_registry_document(data)
        with open(path, 'w') as f:
            f.write(encoded)
        
        logger.info(f"Exported {len(self.tools)} tools to {path}")
        return str(path)
    
    def save(self):
        """Save tool registry to disk."""
        data = {
            "tools": [tool.to_dict() for tool in self.tools.values()],
            "updated_at": datetime.now().isoformat()
        }
        
        encoded = _encode_registry_document(data)
        with open(self.storage_path, 'w') as f:
            f.write(encoded)
    
    def load(self):
        """Load tool registry from disk."""
        if not self.storage_path.exists():
            return
        
        try:
            with open(self.storage_path, 'r') as f:
                data = json.load(f)
            
            for tool_data in data.get("tools", []):
                tool = ToolMetadata.from_dict(tool_data)
                self.tools[tool.name] = tool
                
                # Recreate adapter
                adapter = self._create_adapter(tool)
                if adapter:
                    self.adapters[tool.name] = adapter
            
            logger.info(f"Loaded {len(self.tools)} tools from registry")
        except Exception as e:
            logger.error(f"Error loading tool registry: {e}")


# Example usage
if __name__ == "__main__":
    registry = ToolRegistry()
    
    # Register a tool
    registry.register_tool(
        name="openai_gpt4",
        description="OpenAI GPT-4 API",
        provider="openai",
        api_endpoint="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        capabilities=["text_generation", "chat", "embeddings"],
        rate_limit={"max_requests": 100, "window_seconds": 60},
        cost_per_request=0.03
    )
    
    # List tools
    tools = registry.list_tools()
    print(f"Registered tools: {tools}")
    
    # Export config
    export_path = registry.export_config()
    print(f"Exported to: {export_path}")

