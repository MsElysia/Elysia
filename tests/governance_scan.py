"""Read-only, conservative AST inventory for the governance invariant.

No source is imported or executed. Findings are lexical evidence, not a proof
of reachability or authorization. Only exact existing gateway bodies qualify;
review candidates and uncertain operations remain blocking. This is not a
whole-program/data-flow analyzer: arbitrary passed-in clients, runtime aliases,
reflective dispatch, global/nonlocal rebinding and cross-module wrappers may
require separate review. Import inventory is retained separately.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

GATEWAYS = {
    "network": {
        ("project_guardian/external.py", ("class:WebReader", "def:fetch")),
        ("project_guardian/external.py", ("class:WebReader", "def:request_json")),
    },
    "file_write": {
        ("project_guardian/mutation.py", ("class:MutationEngine", "def:apply")),
        ("project_guardian/file_writer.py", ("class:FileWriter", "def:write_file")),
    },
    "subprocess": {
        ("project_guardian/subprocess_runner.py", ("class:SubprocessRunner", "def:run_command")),
        ("project_guardian/subprocess_runner.py", ("class:SubprocessRunner", "def:run_command_background")),
    },
}

# Triage labels only, NOT permissions. Each remains unresolved in the gate.
REVIEW_CANDIDATES = {
    ("file_write", "project_guardian/contained_startup.py", ("def:build_contained_startup_config",)): "disposable-root initialization",
    ("file_write", "project_guardian/approval_store.py", ("class:ApprovalStore", "def:_save_store")): "approval persistence",
    ("file_write", "project_guardian/review_queue.py", ("class:ReviewQueue", "def:_append")): "review persistence",
    ("network", "project_guardian/local_memory_chat.py", ("class:LocalOllama", "def:_request")): "restricted loopback transport",
    ("subprocess", "project_guardian/document_ingestion.py", ("class:DocumentLibrary", "def:_run_extract_worker")): "bounded extraction worker",
}

NETWORK_ROOTS = {"requests", "httpx", "urllib", "aiohttp", "websocket", "websockets", "playwright", "socket", "http", "urllib3"}
PROCESS_CALLS = {"Popen", "run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
OS_PROCESS = {"system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp"}
OS_WRITES = {"remove", "unlink", "rename", "replace", "mkdir", "makedirs", "rmdir", "removedirs", "chmod", "chown", "truncate", "write", "symlink", "link"}
SHUTIL_WRITES = {"move", "copy", "copy2", "copyfile", "copytree", "copymode", "copystat", "rmtree"}
PATH_WRITES = {"write_text", "write_bytes", "unlink", "rename", "replace", "mkdir", "rmdir", "touch", "chmod", "symlink_to", "hardlink_to"}
PATH_TYPES = {"pathlib.Path", "pathlib.PosixPath", "pathlib.WindowsPath"}
PATH_RESULT_METHODS = {
    "absolute", "cwd", "expanduser", "home", "joinpath", "readlink", "relative_to",
    "resolve", "with_name", "with_stem", "with_suffix", "with_segments",
}
CONSTRUCTORS = {
    "requests.Session", "requests.sessions.Session", "httpx.Client", "httpx.AsyncClient",
    "aiohttp.ClientSession", "http.client.HTTPConnection", "http.client.HTTPSConnection",
    "socket.socket", "pathlib.Path", "pathlib.PosixPath", "pathlib.WindowsPath",
}
SETUP = (CONSTRUCTORS - PATH_TYPES) | {
    "urllib.request.Request", "requests.Request", "httpx.Request", "httpx.Timeout",
}
NETWORK_OPERATIONS = {
    "get", "post", "put", "patch", "delete", "head", "options", "request", "urlopen",
    "urlretrieve", "connect", "connect_ex", "create_connection", "send", "sendall",
    "sendto", "recv", "recvfrom", "getresponse", "bind", "listen", "accept",
    "open", "read", "write", "stream", "getaddrinfo", "gethostbyname", "shutdown",
    "run", "close", "launch", "goto", "download", "new_page", "new_context",
}
BUILTINS = {"open", "__import__", "getattr"}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    column: int
    scope: tuple[str, ...]
    category: str
    symbol: str
    kind: str
    classification: str
    reason: str = ""

    @property
    def unresolved(self):
        return self.classification in {"unresolved", "review_candidate", "analysis_error"}

    def describe(self):
        return (f"{self.path}:{self.line}:{self.column} [{'.'.join(self.scope) or '<module>'}] "
                f"{self.symbol} ({self.category}/{self.kind}/{self.classification})"
                + (f" — {self.reason}" if self.reason else ""))


def _category(name):
    if name == "subprocess" or name.startswith("subprocess."):
        return "subprocess"
    if name.split(".")[0] in NETWORK_ROOTS:
        return "network"
    return None


class Bindings(ast.NodeVisitor):
    """Collect names in one lexical body; never leak a child's imports to siblings."""
    def __init__(self):
        self.names = {}
        self.assignments = []

    def bind(self, name, value=None):
        values = self.names.setdefault(name, set())
        if value:
            values.add(value)

    def visit_Import(self, node):
        for alias in node.names:
            self.bind(alias.asname or alias.name.split(".")[0],
                      alias.name if alias.asname else alias.name.split(".")[0])

    def visit_ImportFrom(self, node):
        if not node.level and node.module:
            for alias in node.names:
                if alias.name != "*":
                    self.bind(alias.asname or alias.name, f"{node.module}.{alias.name}")

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bind(node.id)

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, (ast.Name, ast.Attribute)):
                self.assignments.append((target, node.value))
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if node.value is not None and isinstance(node.target, (ast.Name, ast.Attribute)):
            self.assignments.append((node.target, node.value))
        self.generic_visit(node)

    def visit_With(self, node):
        for item in node.items:
            if isinstance(item.optional_vars, (ast.Name, ast.Attribute)):
                self.assignments.append((item.optional_vars, item.context_expr))
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_FunctionDef(self, node):
        self.bind(node.name)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        pass


class Scope:
    def __init__(self, nodes, parent=None, args=None, receivers=None):
        self.parent = parent
        self.bindings = Bindings()
        if args:
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg:
                    self.bindings.bind(arg.arg)
        for node in nodes:
            self.bindings.visit(node)
        # Simple local aliases/constructor receivers. Branch/order ambiguity is
        # conservative (union), not a control-flow or interprocedural analysis.
        for _ in range(len(self.bindings.assignments) + 1):
            changed = False
            for target, value in self.bindings.assignments:
                if not isinstance(target, ast.Name):
                    continue
                resolved = self.resolve(value, receivers)
                before = len(self.bindings.names[target.id])
                self.bindings.names[target.id].update(resolved)
                changed |= len(self.bindings.names[target.id]) != before
            if not changed:
                break

    def names(self, name):
        if name in self.bindings.names:
            return self.bindings.names[name]
        if self.parent:
            return self.parent.names(name)
        if name in BUILTINS:
            return {"builtins." + name}
        return set()

    @staticmethod
    def _attribute(bases, attr):
        # These are documented Path-valued properties, rather than a new
        # arbitrary receiver inference. Keep callable members qualified.
        return {base if base in PATH_TYPES and attr == "parent" else f"{base}.{attr}"
                for base in bases}

    def resolve(self, node, receivers=None):
        if isinstance(node, ast.Name):
            return self.names(node.id)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "self" and receivers:
                if node.attr in receivers:
                    return receivers[node.attr]
            return self._attribute(self.resolve(node.value, receivers), node.attr)
        if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
            return {name.rsplit(".", 1)[0] for name in self.resolve(node.value, receivers)
                    if name.endswith(".parents") and name.rsplit(".", 1)[0] in PATH_TYPES}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.resolve(node.left, receivers) & PATH_TYPES
        if isinstance(node, ast.Call):
            names = self.resolve(node.func, receivers)
            if names & {"builtins.__import__", "importlib.import_module"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    # __import__('a.b') returns a unless fromlist is provided.
                    value = arg.value
                    if "builtins.__import__" in names and len(node.args) < 4 and not any(k.arg == "fromlist" for k in node.keywords):
                        value = value.split(".")[0]
                    return {value}
            if "builtins.getattr" in names and len(node.args) >= 2:
                attr = node.args[1]
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                    return self._attribute(self.resolve(node.args[0], receivers), attr.value)
            derived_paths = {name.rsplit(".", 1)[0] for name in names
                             if name.rsplit(".", 1)[0] in PATH_TYPES
                             and name.rsplit(".", 1)[-1] in PATH_RESULT_METHODS}
            return (names & CONSTRUCTORS) | derived_paths
        return set()


class Scanner(ast.NodeVisitor):
    def __init__(self, path, tree):
        self.path = path
        self.context = ()
        self.scope = Scope(tree.body)
        self.receivers = {}
        self.findings = []

    def record(self, node, category, symbol, kind="operation"):
        if kind == "import":
            classification, reason = "inventory", "import is not execution"
        elif kind == "setup":
            classification, reason = "inventory", "setup; later operations assessed separately"
        elif kind == "operation" and (self.path, self.context) in GATEWAYS.get(category, set()):
            classification, reason = "gateway", "existing exact gateway body"
        elif (category, self.path, self.context) in REVIEW_CANDIDATES:
            classification, reason = "review_candidate", REVIEW_CANDIDATES[category, self.path, self.context]
        else:
            classification, reason = "unresolved", "not an approved gateway operation"
        finding = Finding(self.path, node.lineno, node.col_offset + 1, self.context, category, symbol, kind, classification, reason)
        if finding not in self.findings:
            self.findings.append(finding)

    def visit_Import(self, node):
        for alias in node.names:
            category = _category(alias.name)
            if category:
                self.record(node, category, alias.name, "import")

    def visit_ImportFrom(self, node):
        if node.module and not node.level:
            for alias in node.names:
                name = f"{node.module}.{alias.name}"
                category = _category(name)
                if category:
                    self.record(node, category, name, "import")
                    if alias.name == "*":
                        self.record(node, category, name, "uncertain")

    def _body(self, node, kind, args=None, parent=None):
        old_context, old_scope, old_receivers = self.context, self.scope, self.receivers
        self.context += (f"{kind}:{getattr(node, 'name', '<lambda>')}",)
        # The instance receiver map is already known when visiting a method.
        # Pass it to local alias resolution as well as to individual calls.
        # A new class or a nested callable rebinding self must not borrow it.
        if kind == "class":
            self.receivers = {}
        elif args is not None and not (old_context and old_context[-1].startswith("class:")):
            parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            if any(arg is not None and arg.arg == "self" for arg in parameters):
                self.receivers = {}
        self.scope = Scope(node.body if isinstance(node.body, list) else [node.body],
                           parent if parent is not None else old_scope, args, self.receivers)
        if kind == "class":
            # Instance receivers written in direct methods only. Module names
            # resolve in the method's own scope; no file-wide receiver aliases.
            for method in node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    local = Scope(method.body, old_scope, method.args)
                    for target, value in local.bindings.assignments:
                        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                            self.receivers.setdefault(target.attr, set()).update(local.resolve(value))
        for child in node.body if isinstance(node.body, list) else [node.body]:
            self.visit(child)
        self.context, self.scope, self.receivers = old_context, old_scope, old_receivers

    def visit_FunctionDef(self, node):
        for item in [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
            self.visit(item)
        annotations = [arg.annotation for arg in (
            *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
            node.args.vararg, node.args.kwarg
        ) if arg is not None and arg.annotation is not None]
        if node.returns is not None:
            annotations.append(node.returns)
        for annotation in annotations:
            self.visit(annotation)
        parent = self.scope.parent if self.context and self.context[-1].startswith("class:") else self.scope
        self._body(node, "def", node.args, parent)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        for item in [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]:
            self.visit(item)
        self._body(node, "class")

    def visit_Lambda(self, node):
        for item in [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
            self.visit(item)
        self._body(node, "lambda", node.args)

    @staticmethod
    def _mode(node, index):
        for kw in node.keywords:
            if kw.arg == "mode":
                return kw.value
        return node.args[index] if len(node.args) > index else None

    def _open(self, node, symbol, index):
        mode = self._mode(node, index)
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            if any(c in mode.value for c in "wax+"):
                self.record(node, "file_write", symbol)
        elif mode is not None or any(kw.arg is None for kw in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
            self.record(node, "file_write", symbol, "uncertain")

    def _unknown_open(self, node, symbol):
        """Retain obvious write modes even when an open receiver is not typed."""
        explicit = next((kw.value for kw in node.keywords if kw.arg == "mode"), None)
        if explicit is not None:
            if not isinstance(explicit, ast.Constant) or not isinstance(explicit.value, str):
                self.record(node, "file_write", symbol, "uncertain")
            elif any(c in explicit.value for c in "wax+"):
                self.record(node, "file_write", symbol, "uncertain")
            return
        # Unknown open API may take a mode at position 0 (bound Path) or 1
        # (file-like factory). Only a plausible literal mode is evidence here.
        for arg in node.args[:2]:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                mode = arg.value
                if (set(mode) <= set("rwaxbt+") and
                    sum(mode.count(c) for c in "rwax") == 1 and
                    mode.count("+") <= 1 and sum(mode.count(c) for c in "bt") <= 1 and
                    any(c in mode for c in "wax+")):
                    self.record(node, "file_write", symbol, "uncertain")
                    return
        if any(kw.arg is None for kw in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
            self.record(node, "file_write", symbol, "uncertain")

    def visit_Call(self, node):
        names = self.scope.resolve(node.func, self.receivers)
        for name in sorted(names):
            base, _, attr = name.rpartition(".")
            if name in {"builtins.__import__", "importlib.import_module"}:
                modules = self.scope.resolve(node, self.receivers)
                for module in modules:
                    category = _category(module)
                    if category:
                        self.record(node, category, module, "import")
                if not modules:
                    self.record(node, "analysis", name, "uncertain")
            elif name == "builtins.getattr" and not self.scope.resolve(node, self.receivers):
                if node.args and any(
                    _category(n) or n.split(".")[0] in {"os", "shutil", "pathlib", "io", "builtins"}
                    for n in self.scope.resolve(node.args[0], self.receivers)
                ):
                    self.record(node, "analysis", name, "uncertain")
            elif name in SETUP:
                self.record(node, "network", name, "setup")
            elif _category(name) == "network":
                # Parsing URLs/setting client metadata is not network I/O.
                if name == "urllib.parse" or name.startswith("urllib.parse."):
                    continue
                if name.endswith(".headers.update") or attr == "settimeout":
                    self.record(node, "network", name, "setup")
                else:
                    self.record(node, "network", name,
                                "operation" if attr in NETWORK_OPERATIONS else "uncertain")
            elif (base == "subprocess" and attr in PROCESS_CALLS) or (base == "os" and (attr in OS_PROCESS or attr.startswith(("spawn", "exec")))):
                self.record(node, "subprocess", name)
            elif (base == "os" and attr in OS_WRITES) or (base == "shutil" and attr in SHUTIL_WRITES):
                self.record(node, "file_write", name)
            elif name == "os.open":
                # Explicit read-only flag is non-writing; unknown flags require review.
                flags = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "flags"), None)
                if flags is None or self.scope.resolve(flags, self.receivers) != {"os.O_RDONLY"}:
                    self.record(node, "file_write", name, "uncertain")
            elif name in {"builtins.open", "io.open"}:
                self._open(node, name, 1)
            elif base in PATH_TYPES and attr == "open":
                self._open(node, name, 0)
            elif attr == "open":
                self._unknown_open(node, name)
        if isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in PATH_WRITES and not any(n.rsplit(".", 1)[0] in {"os", "shutil"} for n in names):
                # Generic receiver conservatively flagged, without asserting its type.
                self.record(node, "file_write", "." + attr)
            elif attr == "open" and not names:
                self._open(node, ".open", 0)
        # Never stop at a call: arguments, nested calls and receiver expressions count.
        self.generic_visit(node)


def scan_source(source, path):
    try:
        tree = ast.parse(source, filename=path)
        scanner = Scanner(path, tree)
        scanner.visit(tree)
        return sorted(scanner.findings, key=lambda f: (f.line, f.column, f.category, f.symbol))
    except (SyntaxError, UnicodeError) as exc:
        return [Finding(path, getattr(exc, "lineno", 1) or 1, getattr(exc, "offset", 1) or 1,
                        (), "analysis", type(exc).__name__, "parse_error", "analysis_error")]


def scan_repository(root: Path):
    findings = []
    files = []
    for path in sorted((root / "project_guardian").rglob("*.py")):
        rel = path.relative_to(root)
        if "test" in path.name.lower() or "tests" in rel.parts or "scripts" in rel.parts:
            continue
        files.append(rel.as_posix())
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            findings.append(Finding(rel.as_posix(), 1, 1, (), "analysis", type(exc).__name__, "read_error", "analysis_error"))
            continue
        findings.extend(scan_source(source, rel.as_posix()))
    return files, findings
