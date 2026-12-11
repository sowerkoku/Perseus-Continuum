#!/usr/bin/env python3
"""Greenfield plugin loader for the Hermes integration tests.

The pre-greenfield suite loaded the provider by AST-extracting the embedded
PROVIDER_PY raw string from install-perseus-vault.py.  The greenfield refactor
made the installer thin (it only COPIES the modular plugin/ tree), so the
provider now lives in real modules under integrations/hermes/plugin/.

This helper loads the actual plugin modules (provider.py and its relatives)
instead of any embedded string:

  * stubs the host dependency ``agent.memory_provider`` BEFORE import,
  * puts ``integrations/hermes`` on sys.path so ``plugin`` is a package,
  * purges any cached ``plugin*`` modules so every load is fresh (isolation,
    mirroring the old exec-into-a-new-module semantics),
  * imports ``plugin.provider`` and returns the REAL module object, so callers
    can monkeypatch ``mod.MCPClient`` (the real initialize() resolves it from
    that module's globals) and access ``mod.PerseusVaultProvider`` / ``logger``.

``faithful=True`` reproduces the REAL host spawn_context_thread semantics
(agent/memory_provider.py): the target runs under a copy of the caller's
contextvars.  Spawned threads are recorded in the returned handle so callers
can assert on them / join them (mod._pv_handle).
"""
import contextvars
import importlib
import sys
import threading
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES_DIR = HERE.parent  # integrations/hermes (contains the plugin/ package)


def _stub_host(*, faithful):
    """Install a fresh agent.memory_provider stub; return the spawn handle."""
    stub = types.ModuleType("agent.memory_provider")

    class MemoryProvider:  # minimal host base class
        pass

    handle = {"spawn_calls": [], "threads": []}

    def spawn_context_thread(target, *, name, daemon=True, args=(), kwargs=None):
        handle["spawn_calls"].append(name)
        if faithful:
            t = threading.Thread(
                target=_run_ctx(target),
                args=tuple(args), kwargs=kwargs or {},
                name=name, daemon=daemon)
        else:
            t = threading.Thread(
                target=target, args=tuple(args),
                kwargs=kwargs or {}, name=name, daemon=daemon)
        handle["threads"].append(t)
        return t

    def _run_ctx(fn):
        # reproduce host semantics: run fn under a COPY of the caller contextvars
        ctx = contextvars.copy_context()
        return lambda *a, **k: ctx.run(fn, *a, **k)

    stub.MemoryProvider = MemoryProvider
    stub.spawn_context_thread = spawn_context_thread
    agent_pkg = types.ModuleType("agent")
    agent_pkg.memory_provider = stub
    # NOT setdefault: a fresh stub per load (matches the old per-load semantics)
    sys.modules["agent"] = agent_pkg
    sys.modules["agent.memory_provider"] = stub
    return handle


def _purge_plugin_cache():
    for name in [m for m in sys.modules
                 if m == "plugin" or m.startswith("plugin.")]:
        del sys.modules[name]


def load_plugin_provider(*, faithful=False):
    """Import the greenfield plugin.provider fresh; return the real module.

    The returned module carries ``_pv_handle`` = {"spawn_calls": [...],
    "threads": [...]} so tests can assert on / join spawned workers.
    """
    handle = _stub_host(faithful=faithful)
    hermes_s = str(HERMES_DIR)
    if hermes_s not in sys.path:
        sys.path.insert(0, hermes_s)
    _purge_plugin_cache()
    mod = importlib.import_module("plugin.provider")
    mod._pv_handle = handle
    return mod
