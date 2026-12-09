#!/usr/bin/env python3
"""Perseus Vault Memory Provider — THIN installer (greenfield).

Copies the modular plugin/ tree (real files, no embedded strings) into
$HERMES_HOME/plugins/perseus-vault/, wires the native config surfaces and
reports — but never mutates — the built-in memory state.

Greenfield layout (this file's directory):
    plugin/               modular provider source (source of truth)
    install-perseus-vault.py   this thin installer

What it does:
  1. Runs the G1-G5 host-contract gates (fail-closed, before any write).
  2. Copies plugin/*.{py,yaml,md} + config_schema.py + README.md.
  3. `hermes plugins enable perseus-vault`.
  4. Writes the bearer token to $HERMES_HOME/.env (native secret store,
     additive; an existing token line is left as-is).
  5. Writes non-secret url/workspace_hash to the core-managed panel
     config $HERMES_HOME/perseus-vault/config.json (STORAGE_FLAT_JSON;
     atomic, mode 600, unknown keys preserved).
  6. `hermes config set memory.provider perseus-vault` + status verify.
  7. READ-ONLY report of memory.memory_enabled / memory.user_profile_enabled
     with a warning when built-in memory is ON alongside the vault
     (hybrid mode). NEVER mutates config.yaml.

Flags:
  --migrate   copy NON-SECRET values (url, workspace_hash) from the legacy
              $HERMES_HOME/perseus-vault.json sidecar into the panel config
              (existing panel keys win; the token stays in .env; the legacy
              file is left untouched for manual deletion after verification).

Zero-backup policy: no .bak files are created (rollback lives in git).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional


class Colors:
    RED = "\033[0;31m"
    GREEN = "\033[0;32m"
    YELLOW = "\033[1;33m"
    BLUE = "\033[0;34m"
    NC = "\033[0m"


def log_info(msg: str) -> None:
    print(f"{Colors.BLUE}[INFO]{Colors.NC} {msg}")


def log_ok(msg: str) -> None:
    print(f"{Colors.GREEN}[OK]{Colors.NC}  {msg}")


def log_warn(msg: str) -> None:
    print(f"{Colors.YELLOW}[WARN]{Colors.NC} {msg}")


def log_error(msg: str) -> None:
    print(f"{Colors.RED}[ERROR]{Colors.NC} {msg}")


def run_cmd(cmd: list, capture: bool = True) -> subprocess.CompletedProcess:
    """Run command and return result."""
    return subprocess.run(cmd, capture_output=capture, text=True)


def check_hermes() -> Optional[str]:
    """Check if Hermes is installed and return version."""
    if not shutil.which("hermes"):
        return None
    result = run_cmd(["hermes", "--version"])
    return result.stdout.strip().split("\n")[0] if result.stdout else "unknown"


def prompt_with_default(prompt: str, default: str) -> str:
    """Prompt user with default value. Falls back to default in non-interactive mode."""
    if not sys.stdin.isatty():
        return default
    if default:
        response = input(f"{prompt} [{default}]: ").strip()
        return response if response else default
    while True:
        response = input(f"{prompt}: ").strip()
        if response:
            return response
        print("  This field is required.")


def prompt_required(prompt: str) -> str:
    """Prompt until non-empty (interactive only)."""
    while True:
        response = input(f"{prompt}: ").strip()
        if response:
            return response
        print("  This field is required.")


def get_hermes_home() -> Path:
    """Get Hermes home directory."""
    return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
# ===========================================================================
# Version support declaration (greenfield line 0.5.x). These constants are a
# contract with users: changing any value requires re-reviewing the documented
# contracts in integrations/hermes/README.md against the host's exact code.
# The 0.5.x line targets Hermes v0.23.1+ with a hard pre-write gate (G1-G5).
# ===========================================================================

PLUGIN_VERSION = "0.5.0"             # must match plugin/plugin.yaml
SUPPORTED_HERMES_MIN = "0.20.0"      # documented floor inherited from the 0.3.x line
# Highest Hermes version verified for this line. 0.23.4 verified 2026-12-05
VERIFIED_HERMES_CEILING = "0.23.4"

# Modular plugin source (real files; the installer only copies them).
PLUGIN_SOURCE_DIR = Path(__file__).resolve().parent / "plugin"
PLUGIN_FILES = (
    "__init__.py", "plugin.yaml", "config_schema.py", "provider.py",
    "mcp_client.py", "recall.py", "checkpoints.py", "distill.py",
    "config.py", "cli.py", "README.md",
)


def plugin_yaml_version() -> str:
    """Version declared by plugin/plugin.yaml (consistency check)."""
    try:
        for line in (PLUGIN_SOURCE_DIR / "plugin.yaml").read_text().splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


# ===========================================================================
# D1 host-contract gate — fail-closed, runs BEFORE any prompt or write
# ===========================================================================

# Hermes host versions this line is verified against (G1 below admits exactly
# these; G2/G3 re-validate the live contracts against the installed host).
GATE_REQUIRED_VERSIONS = ("0.23.1", "0.23.4")


class HostContractError(RuntimeError):
    """The installed Hermes does not satisfy the integration contract."""


def _gate_proves_key_passed(fn_node, cls_node, ast_mod, key: str) -> bool:
    """Bounded RECOGNIZER of the Hermes 0.23.1 initialization shape.
    Every property maps to an observed fact of the installed host;
    anything else fails closed. Not a general analyzer - no alias
    analysis, no flow inference.

    1. Exactly one membership guard 'if key not in kwargs:' as a
       TOP-LEVEL statement; body = inert imports plus exactly one
       store kwargs[key]; no else. The guard precedes every use of
       kwargs and precedes the helper call (statement order).
    2. STRICT OCCURRENCE ALLOW-LIST for the name kwargs: it may
       appear ONLY in (a) the guard membership test, (b) Subscript
       reads (Load), (c) the receiver of '.get', (d) the '**kwargs'
       of the single recognized initialize() call. Any other
       occurrence - store, rebinding, deletion, alias creation
       (cfg = kwargs), argument to any other call, setdefault or
       any other attribute call - is rejected. Additionally, no
       Subscript store into kwargs other than the guard's own.
    3. Exactly one self._each_provider(...) call, located directly
       in the top-level statement flow of initialize_all - never
       inside nested defs/lambdas or compound statements. It
       carries exactly one positional lambda, at the helper's
       callback-parameter position.
    4. The BODY of the lambda IS exactly one initialize() call
       (direct position; no nested lambda/IfExp/comprehension),
       received by the lambda's own first parameter, unpacking
       **kwargs; no initialize() exists anywhere else in the
       function.
    5. MemoryManager contains EXACTLY ONE definition of
       _each_provider (an async or duplicated definition fails
       closed), matching the installed synchronous shape: a
       top-level for-loop in the helper body whose DIRECT flow
       (statement level, descending only through try/finally, the
       observed wrapper) calls call(<loop variable>) directly. A
       call under an if/match/inner loop is not evidence. The
       callback parameter is never stored or rebound. The scan
       stops at return/raise/break/continue and at ANY write to
       the loop variable — including inside a try, which
       invalidates the containing sequence. The IfExp iterator is
       accepted only in the complete installed form AND only if
       its parameter has no write before the loop.
    """
    pk = fn_node.args.kwarg.arg if fn_node.args.kwarg else None
    if not pk:
        return False

    def sub_store(node, name):
        return (isinstance(node, ast_mod.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast_mod.Subscript)
                and isinstance(node.targets[0].value, ast_mod.Name)
                and node.targets[0].value.id == name
                and isinstance(node.targets[0].slice, ast_mod.Constant)
                and node.targets[0].slice.value == key)

    def guard_test(t):
        return (isinstance(t, ast_mod.Compare) and len(t.ops) == 1
                and isinstance(t.ops[0], ast_mod.NotIn)
                and isinstance(t.left, ast_mod.Constant)
                and t.left.value == key
                and isinstance(t.comparators[0], ast_mod.Name)
                and t.comparators[0].id == pk)

    # 1. unique top-level guard, inert imports + one store, no else
    guards = [s for s in fn_node.body
              if isinstance(s, ast_mod.If) and guard_test(s.test)]
    if len(guards) != 1:
        return False
    g = guards[0]
    stores = [s for s in g.body if sub_store(s, pk)]
    inert = [s for s in g.body
             if isinstance(s, (ast_mod.Import, ast_mod.ImportFrom))]
    if g.orelse or len(stores) != 1 or len(g.body) != len(inert) + 1:
        return False
    g_store = stores[0]
    guard_idx = fn_node.body.index(g)

    # review 8: unconditional terminators (return/raise) at THIS level
    # make everything after them unreachable. The guard and the helper
    # call must both precede any of them.
    term_idx = None
    for i, stmt in enumerate(fn_node.body):
        if isinstance(stmt, (ast_mod.Return, ast_mod.Raise)):
            term_idx = i
            break
    if term_idx is not None and term_idx < guard_idx:
        return False

    # 1b. no use of kwargs before the guard (key not yet guaranteed)
    for stmt in fn_node.body[:guard_idx]:
        for n in ast_mod.walk(stmt):
            if isinstance(n, ast_mod.Name) and n.id == pk:
                return False

# (review 6) the former 'compound' tuple is gone: helper-call
    # detection no longer walks statement sub-trees at all.

    # 3. helper call only from top-level statement flow (never
    #    inside compound statements or nested scopes), ordered
    #    after the guard.
    helper_attr = "_each_provider"
    # review 6: the Call must BE the expression executed by the
    # statement (the installed shape: a bare self._each_provider(...)
    # expression statement). Not merely present in the statement's
    # sub-tree: a lambda/IfExp/comprehension containing it never
    # guarantees execution.
    hcs = []
    for i, stmt in enumerate(fn_node.body):
        if (isinstance(stmt, ast_mod.Expr)
                and isinstance(stmt.value, ast_mod.Call)
                and isinstance(stmt.value.func, ast_mod.Attribute)
                and stmt.value.func.attr == helper_attr
                and isinstance(stmt.value.func.value, ast_mod.Name)
                and stmt.value.func.value.id == "self"):
            hcs.append((i, stmt.value))
    if len(hcs) != 1:
        return False
    helper_idx, hc = hcs[0]
    if guard_idx >= helper_idx:
        return False
    if term_idx is not None and term_idx < helper_idx:
        # return/raise between guard and call: the call is unreachable
        return False
    lambdas = [a for a in hc.args if isinstance(a, ast_mod.Lambda)]
    if len(lambdas) != 1:
        return False
    cb = lambdas[0]
    # review 13: the installed call passes exactly (label, callback)
    # as positionals. Extra positionals could occupy parameters that
    # select the iterable; nothing here justifies them.
    if len(hc.args) != 2 or hc.args.index(cb) != 1:
        return False
    if any(a.arg == pk for a in cb.args.args):
        return False
    if not cb.args.args:
        return False
    lp = cb.args.args[0].arg

    # 4. exactly one initialize(), and it must BE the body of the
    #    callback lambda (review 7): the installed Hermes 0.23.1 form
    #    is lambda p: p.initialize(...). A call nested under another
    #    lambda, an IfExp or a comprehension is not executed by the
    #    callback and is not accepted. The receiver must be the lambda
    #    parameter, and no other initialize() may exist anywhere.
    m0 = cb.body
    if not (isinstance(m0, ast_mod.Call)
            and isinstance(m0.func, ast_mod.Attribute)
            and m0.func.attr == "initialize"):
        return False
    total_inits = [n for n in ast_mod.walk(fn_node)
                   if isinstance(n, ast_mod.Call)
                   and isinstance(n.func, ast_mod.Attribute)
                   and n.func.attr == "initialize"]
    if len(total_inits) != 1 or total_inits[0] is not m0:
        return False
    if not (isinstance(m0.func.value, ast_mod.Name)
            and m0.func.value.id == lp):
        return False
    kw_unpack = [kw for kw in m0.keywords
                 if kw.arg is None and isinstance(kw.value, ast_mod.Name)
                 and kw.value.id == pk]
    if len(kw_unpack) != 1:
        return False

    # 2. strict occurrence allow-list for the name kwargs.
    allowed_ids = set()
    for n in ast_mod.walk(g.test):
        if isinstance(n, ast_mod.Name) and n.id == pk:
            allowed_ids.add(id(n))
    for kw in kw_unpack:
        allowed_ids.add(id(kw.value))
    # review 10 (G4-B4): ONLY the store's target base is allowed;
    # the RHS must not reference kwargs at all. kwargs.clear() /
    # kwargs.pop(...) as a VALUE mutate the dict before
    # initialization, and the observed host RHS
    # (str(get_hermes_home())) never touches kwargs.
    allowed_ids.add(id(g_store.targets[0].value))
    for n in ast_mod.walk(g_store.value):
        if isinstance(n, ast_mod.Name) and n.id == pk:
            return False
    for n in ast_mod.walk(fn_node):
        if (isinstance(n, ast_mod.Subscript)
                and isinstance(n.value, ast_mod.Name)
                and n.value.id == pk
                and isinstance(n.ctx, ast_mod.Load)
                and isinstance(n.value.ctx, ast_mod.Load)):
            # reads only: `del kwargs[k]` IS a Subscript with ctx=Del
            # and its base Name is ctx=Load, so the Subscript's own
            # context must be checked as well.
            allowed_ids.add(id(n.value))
        elif (isinstance(n, ast_mod.Call)
                and isinstance(n.func, ast_mod.Attribute)
                and n.func.attr == "get"
                and isinstance(n.func.value, ast_mod.Name)
                and n.func.value.id == pk):
            allowed_ids.add(id(n.func.value))
    for n in ast_mod.walk(fn_node):
        if isinstance(n, ast_mod.Name) and n.id == pk:
            if id(n) not in allowed_ids:
                return False
    for n in ast_mod.walk(fn_node):
        if isinstance(n, (ast_mod.Assign, ast_mod.AugAssign,
                          ast_mod.AnnAssign)):
            targets = (n.targets if isinstance(n, ast_mod.Assign)
                       else [n.target])
            for t in targets:
                if (n is not g_store
                        and isinstance(t, ast_mod.Subscript)
                        and isinstance(t.value, ast_mod.Name)
                        and t.value.id == pk):
                    return False

    # 5. unique, structurally-matched synchronous helper.
    defs = [f for f in cls_node.body
            if isinstance(f, (ast_mod.FunctionDef,
                              ast_mod.AsyncFunctionDef))
            and f.name == helper_attr]
    if len(defs) != 1 or not isinstance(defs[0], ast_mod.FunctionDef):
        return False
    helper = defs[0]
    pos = helper.args.args
    idx = hc.args.index(cb)
    if idx + 1 >= len(pos):
        return False
    cb_param = pos[idx + 1].arg
    for n in ast_mod.walk(helper):
        if (isinstance(n, ast_mod.Name) and n.id == cb_param
                and not isinstance(n.ctx, ast_mod.Load)):
            return False
    invoked = [False]

    def direct_call_in(stmt, loopvar):
        # review 6: accepted ONLY as the executed expression of a
        # statement, in the two positions justified by the host:
        # (a) the call IS the expression statement; (b) the observed
        # installed line: results.append(call(provider)) - the call
        # is exactly one direct positional argument of <name>.append.
        # Deferred forms (lambda, IfExp, comprehensions) are NOT
        # descended into: presence in a sub-tree proves nothing.
        def is_cb_call(node):
            return (isinstance(node, ast_mod.Call)
                    and isinstance(node.func, ast_mod.Name)
                    and node.func.id == cb_param
                    and len(node.args) == 1
                    and isinstance(node.args[0], ast_mod.Name)
                    and node.args[0].id == loopvar
                    and not node.keywords)
        if not isinstance(stmt, ast_mod.Expr):
            return False
        v = stmt.value
        if is_cb_call(v):
            return True
        return (isinstance(v, ast_mod.Call)
                and isinstance(v.func, ast_mod.Attribute)
                and v.func.attr == "append"
                and isinstance(v.func.value, ast_mod.Name)
                and len(v.args) == 1
                and is_cb_call(v.args[0]))

    helper_params = {a.arg for a in
                     list(helper.args.args) + list(helper.args.kwonlyargs)}
    # reviews 13-14: keywords of the helper call bind ONLY the
    # keyword-only parameters of the real signature (installed:
    # level, providers, exc_info; level= is used by the installed
    # call and must pass). ** unpacking could smuggle in an
    # override, and a keyword naming a POSITIONAL parameter
    # (label=, call=) duplicates the positional: CPython raises
    # TypeError, the helper never runs and no provider is
    # initialized. All fail closed.
    kwonly_params = {a.arg for a in helper.args.kwonlyargs}
    for kw in hc.keywords:
        if kw.arg is None or kw.arg not in kwonly_params:
            return False

    def host_iter(node):
        # reviews 8 and 10 (G4-B2): the loop must iterate the
        # providers list in one of the two observed forms: the plain
        # attribute, or the COMPLETE installed selection expression
        #   self._providers if providers is None else providers
        # where the tested name is a real parameter of the helper
        # and the else-branch is that same parameter. Any other
        # condition or branch (`if False else empty_providers`,
        # foreign names) is rejected: it may select an empty or
        # unrelated collection.
        if (isinstance(node, ast_mod.Attribute)
                and isinstance(node.value, ast_mod.Name)
                and node.value.id == "self"
                and node.attr == "_providers"):
            return True
        return (isinstance(node, ast_mod.IfExp)
                and host_iter(node.body)
                and isinstance(node.test, ast_mod.Compare)
                and len(node.test.ops) == 1
                and isinstance(node.test.ops[0], ast_mod.Is)
                and isinstance(node.test.left, ast_mod.Name)
                and node.test.left.id in helper_params
                and len(node.test.comparators) == 1
                and isinstance(node.test.comparators[0], ast_mod.Constant)
                and node.test.comparators[0].value is None
                and isinstance(node.orelse, ast_mod.Name)
                and node.orelse.id == node.test.left.id)

    def writes_name(stmt, name):
        # review 10 (G4-B3): any write (Store/Del) of the loop
        # variable: rebinding means call(<loopvar>) no longer
        # denotes the iterated provider.
        for n in ast_mod.walk(stmt):
            if (isinstance(n, ast_mod.Name) and n.id == name
                    and isinstance(n.ctx, (ast_mod.Store, ast_mod.Del))):
                return True
        return False

    stop = [False]

    def scan_sequence(stmts, loopvar):
        # review 10 (G4-B1): walk one executable statement sequence.
        # Stop at the first unconditional terminator, including one
        # inside try: a return/raise at the start of a try body
        # exits the function, so everything after it (in the try AND
        # after the try) is unreachable. Also stop at any write to
        # the loop variable before a direct call is found.
        for stmt in stmts:
            if stop[0]:
                return
            # review 12 (G4-B1): break/continue also terminate the
            # current sequence of the loop body: code after them is
            # unreachable for that iteration (they cannot legally
            # appear outside a loop body, so this is not general
            # flow analysis).
            if isinstance(stmt, (ast_mod.Return, ast_mod.Raise,
                                 ast_mod.Break, ast_mod.Continue)):
                stop[0] = True
                return
            if isinstance(stmt, ast_mod.Try):
                scan_sequence(stmt.body, loopvar)
                if not stop[0]:
                    scan_sequence(getattr(stmt, "finalbody", []),
                                  loopvar)
                continue
            # review 12 (G4-B3): a write to the loop variable must
            # invalidate the CONTAINING sequence as well: after
            # 'try: provider = None', the call AFTER the try uses a
            # rebound variable, so stop must propagate out of the
            # try (fail closed: the finalbody is not scanned).
            if writes_name(stmt, loopvar):
                stop[0] = True
                return
            if direct_call_in(stmt, loopvar):
                invoked[0] = True
                return

    for hi, s in enumerate(helper.body):
        # reachable statements only: stop at the first unconditional
        # terminator at this level
        if isinstance(s, (ast_mod.Return, ast_mod.Raise)):
            break
        if isinstance(s, (ast_mod.For, ast_mod.AsyncFor)):
            if not isinstance(s.target, ast_mod.Name):
                continue
            if not host_iter(s.iter):
                continue
            # review 12 (G4-B2): the parameter selected by the
            # IfExp iterator must be intact BEFORE the loop. A
            # reassignment like `providers = []` above the loop
            # makes the expression select an unrelated (possibly
            # empty) collection, while still matching the shape.
            if isinstance(s.iter, ast_mod.IfExp):
                _param = s.iter.test.left.id
                # review 13: the CALL must not override the iterable
                # the recognizer just validated: providers=[] as an
                # explicit argument makes the loop iterate an empty
                # (or foreign) collection, and initialize() is then
                # guaranteed for no provider at all.
                if any(kw.arg == _param for kw in hc.keywords):
                    return False
                if any(writes_name(prev, _param)
                       for prev in helper.body[:hi]):
                    continue
            scan_sequence(s.body, s.target.id)
    return invoked[0]


def _discover_host_root() -> Path:
    """Locate the installed host root through its OWN launcher.

    Deterministic by construction: exactly one PATH candidate (the
    first hit of which()), its exec chain followed up to 8 hops, the
    host root taken from the host's own sys.path insertion. No
    searching, no alternative candidates, no fallbacks. Relative exec
    targets resolve against the directory of the script being read
    (p.parent), never against the entry wrapper's directory; quoted
    exec targets are accepted."""
    exe = shutil.which("hermes")
    if not exe:
        raise HostContractError("hermes executable not found in PATH")
    p = Path(exe)
    root_text = None
    for _hop in range(8):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise HostContractError(f"cannot inspect launcher {p}: {e}")
        m = re.search(r"sys\.path\.insert\(\d+,\s*['\"]+([^'\"]+)['\"]+",
                      text)
        if m:
            root_text = m.group(1)
            break
        m2 = re.search(r"^exec\s+(?:'([^']+)'|\"([^\"]+)\"|(\S+))",
                       text, re.MULTILINE)
        if not m2:
            raise HostContractError(
                "installed host root not discoverable from its launcher")
        target = next(g for g in m2.groups() if g)
        nxt = Path(target)
        if not nxt.is_absolute():
            nxt = p.parent / nxt
        p = nxt
    if root_text is None:
        raise HostContractError("launcher chain too deep to resolve")
    root = Path(root_text)
    if not (root / "agent" / "memory_provider.py").is_file():
        raise HostContractError(
            f"discovered host root {root} lacks agent/memory_provider.py")
    return root


def check_host_contract(host_root=None) -> str:
    """G1-G5 from the authorized D1 contract. Fail-closed: every
    unverifiable condition is a failure. Returns the version on success.

    PERSEUS_GATE_HOST_ROOT (or host_root arg): strict test/diagnostic
    seam — when set it is the ONLY considered root; failure never falls
    back to the real host. No other knobs, no permissive warnings.
    """
    # The validation itself must be READ-ONLY with respect to the
    # host: importing host modules must not write .pyc files into
    # the host tree. Enforced internally, independent of any external
    # PYTHONDONTWRITEBYTECODE setting.
    sys.dont_write_bytecode = True

    override = (host_root or
                os.environ.get("PERSEUS_GATE_HOST_ROOT", "")).strip()
    if override:
        root = Path(override)
        if not (root / "agent" / "memory_provider.py").is_file():
            raise HostContractError(
                f"PERSEUS_GATE_HOST_ROOT={root} is not a host root")
    else:
        root = _discover_host_root()

    import ast as _ast
    import importlib
    import inspect as _inspect

    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    # deterministic inspection: drop any previously-loaded host modules
    for _m in ("hermes_cli", "agent", "agent.memory_provider",
               "agent.memory_manager"):
        sys.modules.pop(_m, None)

    # G1: exact version from the installed host itself
    try:
        hc = importlib.import_module("hermes_cli")
        version = str(getattr(hc, "__version__", "") or "")
    except Exception as e:
        raise HostContractError(
            f"installed host version not readable: {e}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise HostContractError(
            f"installed host version is not unambiguously readable: "
            f"{version!r}")
    if version not in GATE_REQUIRED_VERSIONS:
        raise HostContractError(
            f"this line targets Hermes {' or '.join(GATE_REQUIRED_VERSIONS)} "
            f"(verified hosts); installed host is {version}")

    # G2: spawn_context_thread importable from the real module
    try:
        mp = importlib.import_module("agent.memory_provider")
        if not callable(getattr(mp, "spawn_context_thread", None)):
            raise AttributeError("missing or not callable")
    except HostContractError:
        raise
    except Exception as e:
        raise HostContractError(
            f"spawn_context_thread not importable from the installed "
            f"host: {e}")

    # G3: on_session_switch with explicit parameters (not **kwargs)
    try:
        sig = _inspect.signature(mp.MemoryProvider.on_session_switch)
    except Exception as e:
        raise HostContractError(
            f"on_session_switch not present/inspectable on the installed "
            f"host: {e}")
    for _name in ("new_session_id", "parent_session_id", "reset",
                  "rewound"):
        _p = sig.parameters.get(_name)
        if _p is None or _p.kind == _inspect.Parameter.VAR_KEYWORD:
            raise HostContractError(
                f"on_session_switch parameter {_name!r} is not explicit "
                f"in the installed host")

    # G4: RECOGNITION of the exact Hermes 0.23.1 initialization
    # shape (guarded inject + _each_provider callback with
    # p.initialize(**kwargs), and a synchronously-invoking helper).
    # Anything that is not this demonstrated structure fails closed;
    # structural similarity or a plausible sequence is not evidence.
    try:
        tree = _ast.parse(
            (root / "agent" / "memory_manager.py").read_text(
                encoding="utf-8"))
        clss = [c for c in tree.body
                if isinstance(c, _ast.ClassDef)
                and c.name == "MemoryManager"]
        if len(clss) != 1:
            raise HostContractError(
                "MemoryManager definition is not unique in the "
                "installed host; the initialization contract cannot "
                "be bound to a single definition")
        cls = clss[0]
        # review 6: same uniqueness rule as the class and the helper:
        # exactly one initialize_all definition, and it must be the
        # synchronous FunctionDef form. A second definition would win
        # in the class namespace and be the method actually executed.
        inits = [fn for fn in cls.body
                 if isinstance(fn, (_ast.FunctionDef,
                                    _ast.AsyncFunctionDef))
                 and fn.name == "initialize_all"]
        if len(inits) != 1 or not isinstance(inits[0], _ast.FunctionDef):
            raise HostContractError(
                "initialize_all definition is not unique (or is not a "
                "synchronous def) in the installed host; the executed "
                "method cannot be bound to a single definition")
        init_fn = inits[0]
    except Exception as e:
        raise HostContractError(
            f"initialization contract not verifiable "
            f"(MemoryManager.initialize_all): {e}")
    if not _gate_proves_key_passed(init_fn, cls, _ast, "hermes_home"):
        raise HostContractError(
            "MemoryManager.initialize_all does not match the verified "
            "Hermes 0.23.1 shape that propagates hermes_home to an "
            "initialize() call")

    # G5: declared version == embedded plugin.yaml (BEFORE any write)
    declared_yaml = plugin_yaml_version()
    if declared_yaml != PLUGIN_VERSION:
        raise HostContractError(
            f"internal inconsistency: installer declares {PLUGIN_VERSION} "
            f"but plugin/plugin.yaml declares {declared_yaml!r}")
    return version




# ===========================================================================
# Plugin file installation (modular greenfield: real-file copies)
# ===========================================================================

def write_plugin_files(plugin_dir: Path) -> None:
    """Copy the modular plugin/ tree into the plugin dir (no embedded strings)."""
    missing = [n for n in PLUGIN_FILES if not (PLUGIN_SOURCE_DIR / n).is_file()]
    if missing:
        raise RuntimeError(f"plugin source incomplete: missing {missing}")
    for name in PLUGIN_FILES:
        shutil.copy2(PLUGIN_SOURCE_DIR / name, plugin_dir / name)
    log_ok("Plugin files copied (modular greenfield layout)")
    for name in PLUGIN_FILES:
        digest = hashlib.sha256((plugin_dir / name).read_bytes()).hexdigest()[:12]
        log_ok(f"  {name}: sha256 {digest}")


def write_env_token(hermes_home: Path, token: str) -> None:
    """Persist the token to $HERMES_HOME/.env (the native secret store).

    Additive only: an existing PERSEUS_VAULT_MCP_TOKEN line is left as-is.
    No .bak (zero-backup policy: rollback lives in git; the append is safe
    and idempotent).
    """
    env_file = hermes_home / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("PERSEUS_VAULT_MCP_TOKEN="):
                log_ok("PERSEUS_VAULT_MCP_TOKEN already set in .env (left as-is)")
                return
        with open(env_file, "a") as f:
            f.write(f"\nPERSEUS_VAULT_MCP_TOKEN={token}\n")
    else:
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(f"PERSEUS_VAULT_MCP_TOKEN={token}\n")
    try:
        os.chmod(env_file, 0o600)
    except OSError:
        pass
    log_ok("Token written to .env as PERSEUS_VAULT_MCP_TOKEN")


def write_panel_config(hermes_home: Path, url: str, workspace: str) -> None:
    """Write non-secret panel config to $HERMES_HOME/perseus-vault/config.json
    (the core-managed STORAGE_FLAT_JSON location the dashboard panel reads).

    Atomic (tmp + os.replace), mode 0600, unknown keys preserved, url owned
    by the installer, workspace_hash set only when provided. NO backups
    (zero-backup policy).
    """
    cfg_dir = hermes_home / "perseus-vault"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "config.json"
    data = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                data = loaded
            else:
                log_warn("existing config.json root is not an object; "
                         "writing fresh config")
        except Exception as e:
            log_warn(f"existing config.json unparsable ({e}); writing fresh")
    data["url"] = url
    if workspace:
        data["workspace_hash"] = workspace
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.chmod(0o600)
    os.replace(tmp, path)
    log_ok(f"Panel config written to {path} (url={url})")


def migrate_legacy_config(hermes_home: Path) -> None:
    """--migrate: copy NON-SECRET legacy values into the panel config.

    Reads $HERMES_HOME/perseus-vault.json (legacy sidecar) and fills
    url/workspace_hash into $HERMES_HOME/perseus-vault/config.json ONLY
    when the panel key is missing (existing panel values win). The token
    stays in .env (native secret store): never read, never moved. The
    legacy file is left untouched — delete it manually after verifying
    1-2 sessions (zero-backup policy: rollback lives in git).
    """
    legacy = hermes_home / "perseus-vault.json"
    if not legacy.exists():
        log_info("--migrate: no legacy perseus-vault.json; nothing to do")
        return
    try:
        data = json.loads(legacy.read_text())
    except Exception as e:
        log_warn(f"--migrate: legacy config unreadable ({e}); skipped")
        return
    if not isinstance(data, dict):
        log_warn("--migrate: legacy config root is not an object; skipped")
        return
    url = str(data.get("url") or "").strip()
    ws = data.get("workspace_hash")
    if not url and ws is None:
        log_info("--migrate: legacy config has no url/workspace_hash; skipped")
        return
    cfg_dir = hermes_home / "perseus-vault"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "config.json"
    panel = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text())
            if isinstance(loaded, dict):
                panel = loaded
        except Exception:
            log_warn("--migrate: existing config.json unparsable; "
                     "legacy values will not be merged")
            return
    filled = []
    if url and "url" not in panel:
        panel["url"] = url
        filled.append("url")
    if ws is not None and "workspace_hash" not in panel:
        panel["workspace_hash"] = str(ws)
        filled.append("workspace_hash")
    if not filled:
        log_info("--migrate: panel config already has url/workspace_hash; "
                 "legacy values not needed")
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(panel, indent=2))
    tmp.chmod(0o600)
    os.replace(tmp, path)
    log_ok(f"--migrate: copied {', '.join(filled)} from legacy sidecar into "
           f"{path} (legacy file left untouched; delete after verification)")


# ===========================================================================
# Built-in memory state — READ-ONLY report (never mutates config.yaml)
# ===========================================================================

def _parse_memory_flags(cfg_path: Path):
    """Minimal dependency-free parse of the top-level memory: block.

    Returns (memory_enabled, user_profile_enabled) with None for keys that
    are absent (the documented default for both is true).
    """
    try:
        lines = cfg_path.read_text().splitlines()
    except Exception:
        return None
    in_memory = False
    me = up = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" ") and line.rstrip().endswith(":"):
            in_memory = line.strip() == "memory:"
            continue
        if in_memory:
            key, _, val = line.strip().partition(":")
            val = val.strip()
            if key == "memory_enabled":
                me = val.lower() == "true"
            elif key == "user_profile_enabled":
                up = val.lower() == "true"
    if me is None and up is None:
        return None
    return me, up


def read_builtin_memory_state(hermes_home: Path) -> None:
    """READ-ONLY report of the built-in memory flags (Carlos policy
    2026-12-09): report memory_enabled/user_profile_enabled and warn when
    they are ON (or unset, which defaults to ON) alongside perseus-vault —
    hybrid mode is supported, but MEMORY.md/USER.md and the Vault are then
    both injected. NEVER mutates config.yaml."""
    cfg_path = hermes_home / "config.yaml"
    if not cfg_path.exists():
        log_warn("config.yaml not found; built-in memory state not reported")
        return
    flags = _parse_memory_flags(cfg_path)
    if flags is None:
        log_warn("could not parse the memory: section of config.yaml; "
                 "built-in memory state not reported")
        return
    me, up = flags
    me_s = "unset(default true)" if me is None else str(me).lower()
    up_s = "unset(default true)" if up is None else str(up).lower()
    log_info(f"built-in memory state (read-only): memory_enabled={me_s}, "
             f"user_profile_enabled={up_s}")
    if me or up:
        log_warn("built-in memory is ON alongside perseus-vault: MEMORY.md/"
                 "USER.md and the Vault are both injected (hybrid mode — "
                 "supported, but redundant). For vault-only set in "
                 "config.yaml: memory: {memory_enabled: false, "
                 "user_profile_enabled: false}. The installer will NOT "
                 "change this.")


def main() -> int:
    migrate = "--migrate" in sys.argv[1:]
    print("=" * 60)
    print("  Perseus Vault Memory Provider Installer for Hermes")
    print(f"  Integration version: {PLUGIN_VERSION} (greenfield modular)")
    for _n in PLUGIN_FILES:
        _p = PLUGIN_SOURCE_DIR / _n
        if _p.is_file():
            print(f"    {_n}: sha256 "
                  f"{hashlib.sha256(_p.read_bytes()).hexdigest()[:12]}")
    print("=" * 60)
    print()

    # D1 contract gate (fail-closed): runs BEFORE anything touches the
    # host - no prompts, no host commands, no writes.
    try:
        _cv = check_host_contract()
        log_ok(f"Host contract gate OK (G1-G5): Hermes {_cv}")
    except HostContractError as e:
        log_error(f"Host contract gate: {e}")
        log_error("Aborting with NO changes made (fail closed).")
        return 1

    # Check Hermes
    log_info("Checking Hermes installation...")
    hermes_version = check_hermes()
    if not hermes_version:
        log_error("Hermes not found in PATH. Install Hermes first: "
                  "https://hermes-agent.nousresearch.com")
        return 1
    log_ok(f"Hermes found: {hermes_version}")

    # Line declaration (contract with users; see integrations/hermes/README.md)
    log_info(f"Plugin line: perseus-vault {PLUGIN_VERSION} — supported "
             f"Hermes >= {SUPPORTED_HERMES_MIN} (documented floor), "
             f"verified through {VERIFIED_HERMES_CEILING}.")
    declared = plugin_yaml_version()
    if declared != PLUGIN_VERSION:
        log_error(f"Internal inconsistency: plugin/plugin.yaml declares "
                  f"{declared!r}, installer declares {PLUGIN_VERSION!r}. "
                  "Aborting without changes.")
        return 1

    hermes_home = get_hermes_home()
    log_info(f"Hermes home: {hermes_home}")

    # --migrate first: legacy non-secret values seed the panel config
    # before anything else writes there.
    if migrate:
        migrate_legacy_config(hermes_home)

    # Environment (canonical names only — greenfield removed the legacy
    # bridges MCP_PERSEUS_VAULT_API_KEY / MCP_HOST_PORT).
    env_token = os.environ.get("PERSEUS_VAULT_MCP_TOKEN", "").strip()
    env_url = os.environ.get("PERSEUS_VAULT_URL", "").strip()
    workspace = os.environ.get("PERSEUS_VAULT_WORKSPACE", "").strip()

    print()
    print("--- Perseus Vault MCP Server Configuration ---")

    if not sys.stdin.isatty():
        # Non-interactive: token REQUIRED. Never install with a placeholder.
        if not env_token:
            log_error("Non-interactive mode requires PERSEUS_VAULT_MCP_TOKEN. "
                      "Refusing to install with a placeholder token.")
            return 1
        mcp_url = env_url or "http://localhost:8767/message"
        connection_type = "local" if mcp_url.startswith(
            ("http://localhost", "http://127.0.0.1")) else "remote"
        log_info(f"Non-interactive mode: url={mcp_url}")
        log_info(f"Workspace hash: {workspace or '(global)'}")
    else:
        print("Enter the IP:port of the machine running the Perseus Vault "
              "MCP server")
        print("Example: localhost:8767")
        print()
        location = prompt_with_default(
            "Is the server local or remote? (local/remote)", "local").lower()
        local = location in ("local", "l", "localhost")
        if local:
            mcp_host_port = prompt_with_default("MCP server IP:port",
                                                "localhost:8767")
        else:
            mcp_host_port = prompt_required("MCP server IP:port")
        connection_type = "local" if local else "remote"
        mcp_url = f"http://{mcp_host_port}/message"
        log_info(f"MCP URL: {mcp_url}")
        if env_token:
            log_info("Token taken from environment "
                     "(PERSEUS_VAULT_MCP_TOKEN)")
        else:
            env_token = prompt_required("MCP bearer token")

    # Plugin directory (modular greenfield layout: real files copied).
    plugin_dir = hermes_home / "plugins" / "perseus-vault"
    if plugin_dir.exists() and any(plugin_dir.iterdir()):
        log_warn(f"Existing plugin found at {plugin_dir}; overwriting files")
    plugin_dir.mkdir(parents=True, exist_ok=True)

    write_plugin_files(plugin_dir)

    log_info("Enabling plugin...")
    result = run_cmd(["hermes", "plugins", "enable", "perseus-vault"],
                     capture=False)
    if result.returncode == 0:
        log_ok("Plugin enabled")
    else:
        log_warn("`hermes plugins enable` returned non-zero "
                 "(may already be enabled)")

    write_env_token(hermes_home, env_token)
    write_panel_config(hermes_home, mcp_url, workspace)

    log_info("Setting memory.provider...")
    result = run_cmd(["hermes", "config", "set", "memory.provider",
                      "perseus-vault"], capture=False)
    if result.returncode == 0:
        log_ok("memory.provider = perseus-vault")
    else:
        log_warn("`hermes config set memory.provider` returned non-zero; "
                 "set it manually: hermes config set memory.provider "
                 "perseus-vault")

    log_info("Verifying installation...")
    result = run_cmd(["hermes", "memory", "status"])
    stdout = result.stdout or ""
    if "perseus-vault" in stdout and "available" in stdout.lower():
        log_ok("Installation verified (provider available)")
    else:
        log_warn("`hermes memory status` did not confirm availability; "
                 "the provider may need a gateway/session restart to pick "
                 "up the new .env token")

    # Read-only built-in memory report (never mutates config.yaml).
    read_builtin_memory_state(hermes_home)

    print()
    print("=" * 60)
    print("  Perseus Vault Memory Provider Ready")
    print("=" * 60)
    print()
    print("Commands available:")
    print("  hermes perseus-vault status       # Check connection")
    print("  hermes perseus-vault tools        # List MCP tools")
    print("  hermes perseus-vault recall <q>   # Keyword search")
    print("  hermes perseus-vault semantic <q> # Vector search")
    print("  hermes perseus-vault remember     # Store memory")
    print("  hermes perseus-vault stats        # Vault stats")
    print("  hermes perseus-vault config       # Show config")
    print()
    print("Memory is injected automatically each turn via prefetch().")
    print(f"Connection: {connection_type}")
    print()
    print("Next steps:")
    print("  1. Restart Hermes (or the gateway) so the new .env token is "
          "picked up.")
    print("  2. Optional: `hermes memory setup` to reconfigure interactively.")
    print("  3. Built-in memory state reported above — the installer never "
          "mutates config.yaml; adjust manually if you want vault-only.")
    print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
