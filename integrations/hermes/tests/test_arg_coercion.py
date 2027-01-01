#!/usr/bin/env python3
"""Suite E — gateway string-arg coercion for boolean tool fields.

Root cause (observed 2027-01-01 in the gateway log): the Hermes gateway
delivers boolean tool arguments as the STRINGS "True"/"False". The
provider coerced numeric strings (limit/offset/preview_cap) but not
booleans, so the vault server rejected every call carrying
include_conflict_flags / validity_annotate / include_outcome etc. with:

    Invalid recall arguments: invalid type: string "True", expected a boolean

and the agent saw {"success": false, "count": 0} for recall variants
that the server itself handles fine (verified via direct MCP probe:
HTTP 200 with conflict_flags assembled).

Fix under test: provider coerces "true"/"false" strings (case-
insensitive) ONLY for fields the tool's own JSON schema declares as
type boolean (_BOOL_FIELDS derived from SCHEMAS, never hardcoded);
real bools pass through; string-typed fields are never touched.

Fail-first: E1/E2/E6 are RED against the unfixed provider (the wire
args keep the string); E3/E4/E5 are invariant guards that must keep
passing.

Standalone: python3 integrations/hermes/tests/test_arg_coercion.py
"""
import json
import pathlib
import tempfile

import _harness as c


class CapturingClient:
    """Records every call_tool invocation; returns a canned ok result."""

    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments=None, timeout=30):
        self.calls.append((name, dict(arguments or {})))
        return {"ok": True,
                "text": json.dumps({"items": [], "total": 0}),
                "data": None}


def main():
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print(f"{'PASS' if ok else 'FAIL'}   {name}")
        if detail and not ok:
            print(f"        -> {detail}")

    mod = c.load_provider(tag="coercion")
    fake = CapturingClient()
    with tempfile.TemporaryDirectory() as td:
        p = c.make_ready(mod, session_id="s-coercion",
                         hermes_home=pathlib.Path(td),
                         gsk="gsk-test", client=fake)

        # E1: the observed failure — include_conflict_flags arrives "True"
        out = json.loads(p.handle_tool_call(
            "perseus_vault_recall",
            {"query": "regla", "include_conflict_flags": "True"}))
        _, args = fake.calls[-1]
        check("E1 recall include_conflict_flags 'True' -> bool True",
              args.get("include_conflict_flags") is True,
              f"sent={args.get('include_conflict_flags')!r}")
        check("E1b provider reports success on ok result",
              out.get("success") is True)

        # E2: "False" string -> False (markdown flag)
        p.handle_tool_call("perseus_vault_recall",
                           {"query": "q",
                            "include_conflict_flags_markdown": "False"})
        _, args = fake.calls[-1]
        check("E2 markdown flag 'False' -> bool False",
              args.get("include_conflict_flags_markdown") is False,
              f"sent={args.get('include_conflict_flags_markdown')!r}")

        # E3: real booleans pass through untouched
        p.handle_tool_call("perseus_vault_recall",
                           {"query": "q", "validity_annotate": True})
        _, args = fake.calls[-1]
        check("E3 real bool passthrough",
              args.get("validity_annotate") is True)

        # E4: numeric coercion still works (no regression of the 2026-12-05 fix)
        p.handle_tool_call("perseus_vault_recall", {"query": "q", "limit": "5"})
        _, args = fake.calls[-1]
        check("E4 numeric coercion intact", args.get("limit") == 5)

        # E5: string-typed fields are NEVER boolean-coerced
        p.handle_tool_call("perseus_vault_recall",
                           {"query": "q", "topic_path": "true"})
        _, args = fake.calls[-1]
        check("E5 string field 'true' stays string",
              args.get("topic_path") == "true"
              and isinstance(args.get("topic_path"), str),
              f"sent={args.get('topic_path')!r}")

        # E6: write-tool boolean (remember skip_dedup) coerced too
        p.handle_tool_call("perseus_vault_remember",
                           {"category": "decision", "key": "k",
                            "body_json": "{}", "skip_dedup": "True"})
        _, args = fake.calls[-1]
        check("E6 remember skip_dedup 'True' -> bool True",
              args.get("skip_dedup") is True,
              f"sent={args.get('skip_dedup')!r}")

    try:
        c.join_workers(mod)
    except Exception:
        pass

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} PASS")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())