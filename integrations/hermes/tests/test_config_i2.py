#!/usr/bin/env python3
"""Suite E — I2 config contract (D3 with guarantees D9-D11).

Contract under test:
  - api_key in perseus-vault.json is READ-ONLY legacy: never written by
    the installer nor by the panel's save_config, never removed by an
    update (D9: updates must not overwrite or delete an existing token).
  - The effective token comes from the core mechanism (.env ->
    PERSEUS_VAULT_MCP_TOKEN); a single write source (D11). The
    installer's .env write is bootstrap-only: an existing entry is left
    byte-identical.
  - Secrets never appear in plaintext output (D10): memory status shows
    set/MISSING only; config show excludes api_key.

E2 first ran RED against the frozen I1 provider to demonstrate the
provider dependency; the approved save_config patch (guarantees D9-D11)
now makes it green, covering: existing token, absent token, empty
values, core write failure, corrupt file, and no secret leakage.

Standalone: python3 integrations/hermes/tests/test_config_i2.py
"""
import ast
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
INSTALLER = HERE.parent.parent / "install-perseus-vault.py"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}   {name}")
    if detail and not ok:
        print(f"        -> {detail}")


# E3 — .env bootstrap must never overwrite an existing token (D9/D11)
# ----------------------------------------------------------------------

def e3(installer_mod):
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        env = home / ".env"
        env.write_text("OTHER=keep\nPERSEUS_VAULT_MCP_TOKEN=[REDACTED-existing]\n")
        before = env.read_text()
        installer_mod.write_env_token(home, "BOOTSTRAP-SHOULD-NOT-APPEAR")
        after = env.read_text()
        problems = []
        if after != before:
            problems.append("existing .env token mutated")
        if "BOOTSTRAP-SHOULD-NOT-APPEAR" in after:
            problems.append("duplicate/competing token written")
        # other keys survive; append path for .env without token
        env2 = home / ".env"
        env2.write_text("OTHER=keep\n")
        installer_mod.write_env_token(home, "tok-second")
        t2 = env2.read_text()
        if "OTHER=keep" not in t2 or "PERSEUS_VAULT_MCP_TOKEN=tok-second" not in t2:
            problems.append("append path damaged other keys or missed token")
        # fresh .env: mode 600
        home3 = Path(td) / "fresh"
        installer_mod.write_env_token(home3, "tok-fresh")
        if oct((home3 / ".env").stat().st_mode)[-3:] != "600":
            problems.append("fresh .env not mode 600")
        if problems:
            return False, "; ".join(problems)
        return True, ""


# --------------------------------------------------------------------------
# E4 — no plaintext secrets in output (D10)
# ----------------------------------------------------------------------

def e4(provider_mod, cli_src):
    with tempfile.TemporaryDirectory() as td:
        os.environ["HERMES_HOME"] = td
        (Path(td) / "perseus-vault.json").write_text(json.dumps(
            {"url": "http://x/message", "api_key": "[REDACTED-legacy]"}))
        os.environ["PERSEUS_VAULT_MCP_TOKEN"] = "env-tok-E4"
        p = provider_mod.create_provider()
        status = p.get_status_config({})
        blob = json.dumps(status)
        problems = []
        for secret in ("[REDACTED-legacy]", "env-tok-E4"):
            if secret in blob:
                problems.append(f"status leaked secret {secret!r}")
        if status.get("token") != "set":
            problems.append(f"status token field = {status.get('token')!r}")
        # CLI: static guarantee that config show strips api_key
        if 'k != "api_key"' not in cli_src:
            problems.append("CLI config show no longer excludes api_key")
        del os.environ["HERMES_HOME"]
        del os.environ["PERSEUS_VAULT_MCP_TOKEN"]
        if problems:
            return False, "; ".join(problems)
        return True, ""


# --------------------------------------------------------------------------
# E5 — single effective source: core (.env) wins over legacy, read-only
# --------------------------------------------------------------------------

def e5(provider_mod):
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "perseus-vault.json"
        cfg.write_text(json.dumps(
            {"url": "http://x/message", "api_key": "[REDACTED-legacy]"}))
        before = cfg.read_text()
        os.environ["HERMES_HOME"] = td
        os.environ["PERSEUS_VAULT_MCP_TOKEN"] = "env-tok-E5"
        try:
            p = provider_mod.create_provider()
            p._load_config()
            effective = p._config.get("api_key")
            problems = []
            if effective != "env-tok-E5":
                problems.append(f"effective token = {effective!r} "
                                "(core/.env must win over legacy)")
            if cfg.read_text() != before:
                problems.append("reading config MUTATED the JSON "
                                "(legacy must be read-only)")
        finally:
            del os.environ["HERMES_HOME"]
            del os.environ["PERSEUS_VAULT_MCP_TOKEN"]
        if problems:
            return False, "; ".join(problems)
        return True, ""


def main():
    src = INSTALLER.read_text()
    # installer module (functions at module level; asset strings only)
    imod = {}
    tree = ast.parse(src)
    keep = [n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Assign,
                              ast.Import, ast.ImportFrom))
            and not (isinstance(n, ast.Assign)
                     and getattr(n.targets[0], "id", "").endswith("_PY"))]
    mod_ns = imod
    # The thin installer computes PLUGIN_SOURCE_DIR = Path(__file__)... at module
    # level; provide __file__ so the exec'd module-level assigns resolve.
    mod_ns["__file__"] = str(INSTALLER)
    exec(compile(ast.Module(body=keep, type_ignores=[]),
                 "installer_under_test", "exec"), mod_ns)
    imod = type("installer_under_test", (), {})
    for k, v in mod_ns.items():
        setattr(imod, k, v)
    # greenfield: provider loaded from the real plugin modules (no PROVIDER_PY asset)
    from _plugin_loader import load_plugin_provider
    prov = load_plugin_provider(faithful=True)
    # greenfield: the CLI is the real plugin/cli.py module (no CLI_PY asset)
    cli_src = (INSTALLER.parent / "plugin" / "cli.py").read_text()
    with contextlib.redirect_stdout(io.StringIO()):
        ok, det = e3(imod)
    check("E3 .env bootstrap never overwrites existing token", ok, det)
    with contextlib.redirect_stdout(io.StringIO()):
        ok, det = e4(prov, cli_src)
    check("E4 no plaintext secrets in status/config output", ok, det)
    with contextlib.redirect_stdout(io.StringIO()):
        ok, det = e5(prov)
    check("E5 core token wins; legacy read-only; no write on read", ok, det)

    n_pass = sum(1 for _, ok, _ in results if ok)
    print(f"\n{n_pass}/{len(results)} PASS")
    return 0 if n_pass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
