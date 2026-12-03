# SPDX-License-Identifier: MIT
"""Unit cases for the pure modules: many inputs, no I/O.

Run from the project root:  python -m unittest discover -s tests -v

Every case comes from ``tests/FAILURE_MODES.md`` and quotes the ID it covers.
The cases were listed there before the modules were written; they are the
ways these functions can go wrong, not a walk through the code. Everything
with a process, a file or a pipe in it is tested end to end in ``e2e.py``
instead.
"""

from __future__ import annotations

import ast
import io
import json
import os
import socket
import sys
import time
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # for sync_docs, however the cases are started

from codemode_runtime.catalog import _summary as summary_of, _whole as whole_of  # noqa: E402
from codemode_runtime.catalog import assign_names, fit_schema, sanitize_name  # noqa: E402
from codemode_runtime.config import config_from_dict, expand_env, find_config_upward  # noqa: E402
from codemode_runtime.connectors import looks_secret, openapi, redact, value_looks_secret  # noqa: E402
from codemode_runtime.connectors.commands import (  # noqa: E402
    _Capture, check_args, cut_middle, decode_output, expand_command, required_params, validate_spec,
)
from codemode_runtime.connectors.mcp_common import Mailbox, progress_text, unwrap_result  # noqa: E402
from codemode_runtime.connectors.mcp_http import iter_sse  # noqa: E402
from codemode_runtime.connectors.mcp_stdio import host_env, resolve_env  # noqa: E402
from codemode_runtime.errors import ConfigError, ToolFailure  # noqa: E402
from codemode_runtime.helpers import describe_helpers  # noqa: E402
from codemode_runtime.instructions import instructions  # noqa: E402
from codemode_runtime.project import (  # noqa: E402
    connector_name, connectors_from_servers, dead_rules, gitignore_lines, ignore_entries, read_server_list, starting_policy,
)
from codemode_runtime.jsonutil import canonical, fingerprint  # noqa: E402
from codemode_runtime.policy import Policy, arg_text, lookup, policy_from_dict  # noqa: E402
from codemode_runtime.records import ExecutionView, parse_ts  # noqa: E402
from codemode_runtime.schema_sig import signature, type_of  # noqa: E402
from codemode_runtime import launcher  # noqa: E402
from codemode_runtime import sandbox_runner as sandbox  # noqa: E402
from codemode_runtime.textio import decode_text  # noqa: E402
from codemode_runtime.truncate import BoundedLog, budget_result, shape_of, truncate_text  # noqa: E402


class SchemaSignature(unittest.TestCase):
    def test_S1_schema_that_is_not_an_object_never_raises(self):
        for schema in (None, True, False, [], "string", 7):
            self.assertEqual(signature("a.b", schema), "a.b(**args: Any) -> Any")
            self.assertEqual(type_of(schema), "Any")

    def test_S2_type_given_as_a_list(self):
        self.assertEqual(type_of({"type": ["string", "null"]}), "str | None")
        self.assertEqual(type_of({"type": ["null", "integer"]}), "int | None")

    def test_S3_properties_without_type(self):
        self.assertEqual(type_of({"properties": {"a": {}}}), "dict")
        self.assertEqual(signature("a.b", {"properties": {"x": {"type": "integer"}}}), "a.b(x: int = ...) -> Any")

    def test_S4_required_name_missing_from_properties(self):
        self.assertEqual(signature("a.b", {"type": "object", "properties": {}, "required": ["ghost"]}), "a.b(ghost: Any) -> Any")

    def test_S5_required_first_each_group_in_schema_order(self):
        schema = {
            "type": "object",
            "properties": {"opt1": {"type": "string"}, "req2": {"type": "integer"}, "opt2": {"type": "boolean"}, "req1": {"type": "number"}},
            "required": ["req1", "req2"],
        }
        self.assertEqual(signature("a.b", schema), "a.b(req2: int, req1: float, opt1: str = ..., opt2: bool = ...) -> Any")

    def test_S6_names_that_cannot_be_parameters(self):
        schema = {
            "type": "object",
            "properties": {"ok": {"type": "string"}, "weird-name": {"type": "string"}, "2fa": {"type": "integer"},
                           "has space": {"type": "boolean"}, "class": {"type": "string"}, "from": {"type": "string"}},
            "required": ["ok", "class"],
        }
        text = signature("a.b", schema)
        self.assertEqual(text, "a.b(ok: str, **{'class': str, 'weird-name': str, '2fa': int, 'has space': bool, 'from': str}) -> Any")
        # Whatever is outside the ** dict must be a parameter list Python accepts.
        named = text[len("a.b("): text.index(", **{")]
        ast.parse("def f(%s): pass" % named)

    def test_S7_enums(self):
        self.assertEqual(type_of({"enum": ["a", 1, None, True]}), "Literal['a', 1, None, True]")
        self.assertEqual(type_of({"enum": ['say "hi"', "it's"]}), "Literal['say \"hi\"', \"it's\"]")
        self.assertEqual(type_of({"enum": list(range(20))}), "Literal[0, 1, 2, 3, 4, 5, ...]")
        self.assertEqual(type_of({"enum": [{"nested": 1}]}), "Any")
        self.assertEqual(type_of({"enum": [], "type": "string"}), "str")

    def test_S8_arrays(self):
        self.assertEqual(type_of({"type": "array", "items": {"type": "array", "items": {"type": "integer"}}}), "list[list[int]]")
        self.assertEqual(type_of({"type": "array"}), "list[Any]")
        self.assertEqual(type_of({"items": {"type": "string"}}), "list[str]")
        self.assertEqual(type_of({"type": "array", "items": True}), "list[Any]")

    def test_S9_unions(self):
        self.assertEqual(type_of({"anyOf": [{"type": "string"}, {"type": "null"}, {"type": "string"}]}), "str | None")
        self.assertEqual(type_of({"oneOf": [{"type": "null"}, {"type": "integer"}, {"type": "number"}]}), "int | float | None")
        self.assertEqual(type_of({"anyOf": [{"type": "string"}, {}]}), "Any")
        self.assertEqual(type_of({"allOf": [{"type": "integer"}]}), "int")
        self.assertEqual(type_of({"allOf": [{"properties": {"a": {}}}, {"properties": {"b": {}}}]}), "dict")
        self.assertEqual(type_of({"anyOf": []}), "Any")

    def test_S10_refs(self):
        root = {
            "type": "object",
            "properties": {"node": {"$ref": "#/$defs/Node"}, "old": {"$ref": "#/definitions/Old"}, "gone": {"$ref": "#/$defs/Missing"},
                           "remote": {"$ref": "https://example.com/schema.json"}, "bad": {"$ref": 5}},
            "$defs": {"Node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}, "Loop": {"$ref": "#/$defs/Loop"}},
            "definitions": {"Old": {"type": "array", "items": {"type": "string"}}},
        }
        self.assertEqual(signature("a.b", root), "a.b(node: dict = ..., old: list[str] = ..., gone: Any = ..., remote: Any = ..., bad: Any = ...) -> Any")
        self.assertEqual(type_of({"$ref": "#/$defs/Loop", "$defs": root["$defs"]}), "Any")
        tree = {"$defs": {"T": {"type": "array", "items": {"$ref": "#/$defs/T"}}}, "$ref": "#/$defs/T"}
        self.assertTrue(type_of(tree).startswith("list["))  # terminates

    def test_S11_very_deep_schema_terminates_with_bounded_output(self):
        schema = {"type": "string"}
        for _ in range(500):
            schema = {"type": "array", "items": schema}
        text = type_of(schema)
        self.assertLess(len(text), 100)
        self.assertIn("Any", text)

    def test_S12_many_parameters_stay_short_in_compact_form(self):
        schema = {"type": "object", "properties": {"p%d" % i: {"type": "string"} for i in range(300)}}
        compact = signature("a.b", schema, max_params=8)
        self.assertLess(len(compact), 200)
        self.assertTrue(compact.endswith(", ...) -> Any"))
        self.assertEqual(signature("a.b", schema).count("p"), 300)

    def test_S13_const(self):
        self.assertEqual(type_of({"const": "fixed"}), "Literal['fixed']")
        self.assertEqual(type_of({"const": None}), "Literal[None]")

    def test_S14_type_that_is_not_a_known_string(self):
        for kind in (5, {"a": 1}, "file", "", "STRING"):
            self.assertEqual(type_of({"type": kind}), "Any")
        self.assertEqual(type_of({"type": ["string", 5]}), "Any")

    def test_S15_typed_additional_properties(self):
        self.assertEqual(type_of({"type": "object", "additionalProperties": {"type": "integer"}}), "dict[str, int]")
        self.assertEqual(type_of({"type": "object", "additionalProperties": True}), "dict")
        self.assertEqual(signature("a.b", {"type": "object", "properties": {}, "additionalProperties": False}), "a.b() -> Any")
        self.assertEqual(signature("a.b", {"type": "object"}), "a.b(**args: Any) -> Any")

    def test_S16_output_schema(self):
        self.assertEqual(signature("a.b", {"type": "object", "properties": {}}, None), "a.b() -> Any")
        self.assertEqual(signature("a.b", {"type": "object", "properties": {}}, {"type": "array", "items": {"type": "object"}}), "a.b() -> list[dict]")

    def test_defaults_are_shown_only_when_scalar(self):
        schema = {"type": "object", "properties": {"n": {"type": "integer", "default": 10}, "s": {"type": "string", "default": "x"},
                                                   "l": {"type": "array", "default": []}, "z": {"type": "string", "default": None}}}
        self.assertEqual(signature("a.b", schema), "a.b(n: int = 10, s: str = 'x', l: list[Any] = ..., z: str = None) -> Any")


class NameSanitizing(unittest.TestCase):
    def test_N1_separators(self):
        self.assertEqual(sanitize_name("notion-search"), "notion_search")
        self.assertEqual(sanitize_name("files/read.text now"), "files_read_text_now")
        self.assertEqual(sanitize_name("a--b__c"), "a_b_c")

    def test_N2_leading_digit(self):
        self.assertEqual(sanitize_name("2fa"), "t_2fa")
        self.assertEqual(sanitize_name("-9lives"), "t_9lives")

    def test_N3_keywords(self):
        for word in ("import", "class", "None", "True", "lambda"):
            self.assertEqual(sanitize_name(word), word + "_")

    def test_N4_empty_or_symbols_only(self):
        for name in ("", "---", "___", "!!!", " "):
            self.assertEqual(sanitize_name(name), "tool")

    def test_N5_collisions_resolve_the_same_whatever_the_listing_order(self):
        names = ["a-b", "a_b", "a.b", "other"]
        forward = assign_names(names)
        backward = assign_names(list(reversed(names)))
        self.assertEqual(forward, backward)
        self.assertEqual(len(set(forward.values())), 4)
        self.assertEqual(forward, {"a-b": "a_b", "a.b": "a_b_2", "a_b": "a_b_3", "other": "other"})

    def test_N5_a_suffixed_name_cannot_steal_a_real_one(self):
        mapping = assign_names(["x-y", "x_y", "x_y_2"])
        self.assertEqual(len(set(mapping.values())), 3)

    def test_N6_underscores_and_dunders(self):
        self.assertEqual(sanitize_name("__class__"), "class_")
        self.assertEqual(sanitize_name("_private"), "private")
        self.assertEqual(sanitize_name("__"), "tool")

    def test_N7_result_is_always_an_identifier_not_starting_with_underscore(self):
        samples = ["", "a", "9", "-", "ünïcödé", "日本語", "a b", "def", "__init__", "x" * 500, "\n\t", "a\u0000b", "é1", "1é"]
        for name in samples:
            out = sanitize_name(name)
            self.assertTrue(out.isidentifier(), (name, out))
            self.assertFalse(out.startswith("_"), (name, out))
            ast.parse("tools.ns.%s" % out)


class PolicyDecisions(unittest.TestCase):
    def test_L1_precedence(self):
        policy = Policy(default="allow", allow=("demo.*",), ask=("demo.write_*",), deny=("demo.write_secret",))
        self.assertEqual(policy.decide("demo.read").action, "allow")
        self.assertEqual(policy.decide("demo.write_note").action, "ask")
        self.assertEqual(policy.decide("demo.write_secret").action, "deny")
        self.assertEqual(policy.decide("demo.write_secret").rule, "demo.write_secret")

    def test_L2_default_is_ask_when_unset(self):
        self.assertEqual(policy_from_dict({}).decide("anything.at_all").action, "ask")
        self.assertEqual(policy_from_dict(None).decide("x.y").rule, "default")
        self.assertEqual(policy_from_dict({"allow": ["a.b"]}).decide("a.c").action, "ask")

    def test_L3_matching_is_case_sensitive_everywhere(self):
        policy = Policy(default="deny", allow=("Demo.Read",))
        self.assertEqual(policy.decide("Demo.Read").action, "allow")
        self.assertEqual(policy.decide("demo.read").action, "deny")

    def test_L4_star_crosses_the_dot(self):
        self.assertEqual(Policy(default="allow", deny=("*delete*",)).decide("github.delete_repo").action, "deny")
        self.assertEqual(Policy(default="deny", allow=("*",)).decide("a.b").action, "allow")
        self.assertEqual(Policy(default="deny", allow=("a.*",)).decide("ab.c").action, "deny")

    def test_L5_misspellings_are_errors(self):
        for raw in ({"mode": "enforced"}, {"default": "alow"}, {"defualt": "allow"}, {"allow": "demo.*"}, {"deny": None}, "allow", ["allow"]):
            with self.assertRaises(ConfigError, msg=repr(raw)):
                policy_from_dict(raw)

    def test_L6_patterns_must_be_non_empty_strings(self):
        for patterns in ([7], [None], [""], [["a"]], [True]):
            with self.assertRaises(ConfigError, msg=repr(patterns)):
                policy_from_dict({"allow": patterns})

    def test_L7_unbalanced_bracket_does_not_raise(self):
        policy = Policy(default="deny", allow=("demo.[read",))
        self.assertEqual(policy.decide("demo.[read").action, "allow")
        self.assertEqual(policy.decide("demo.read").action, "deny")

    def test_L8_observe_mode_decides_the_same_and_marks_it_not_enforced(self):
        enforce = Policy(mode="enforce", default="ask", deny=("a.b",))
        observe = Policy(mode="observe", default="ask", deny=("a.b",))
        for path in ("a.b", "a.c"):
            self.assertEqual(enforce.decide(path).action, observe.decide(path).action)
            self.assertTrue(enforce.decide(path).enforced)
            self.assertFalse(observe.decide(path).enforced)
            self.assertEqual(observe.decide(path).effective, "allow")
        self.assertEqual(enforce.decide("a.b").effective, "deny")


class PolicyRules(unittest.TestCase):
    def test_L9_a_rule_in_the_servers_spelling_applies_to_the_sanitized_name(self):
        policy = policy_from_dict({"default": "allow", "deny": ["files.delete-file"], "ask": ["files.write file"]})
        self.assertEqual(policy.decide("files.delete_file", {}, alias="files.delete-file").action, "deny")
        self.assertEqual(policy.decide("files.write_file", {}, alias="files.write file").action, "ask")
        self.assertEqual(policy.decide("files.read_file", {}, alias="files.read-file").action, "allow")
        # The sanitized spelling keeps working, and with no alias nothing changes.
        self.assertEqual(policy_from_dict({"default": "allow", "deny": ["files.delete_file"]}).decide("files.delete_file", {}, alias="files.delete-file").action, "deny")
        self.assertEqual(policy.decide("files.delete_file").action, "allow")

    def test_L9_an_alias_cannot_weaken_a_decision(self):
        # Allowed under one spelling and denied under the other: deny wins.
        policy = policy_from_dict({"default": "ask", "allow": ["x.a_b"], "deny": ["x.a-b"]})
        self.assertEqual(policy.decide("x.a_b", {}, alias="x.a-b").action, "deny")

    def test_L11_argument_patterns(self):
        policy = policy_from_dict({
            "default": "allow",
            "deny": [{"tool": "git.run", "args": {"argv.0": "push"}}, {"tool": "fs.write", "args": {"path": "*.env", "mode": "w*"}}],
            "ask": [{"tool": "db.query", "args": {"opts.readonly": "false"}}, {"tool": "x.n", "args": {"count": "1*"}}],
        })
        cases = [
            ("git.run", {"argv": ["push", "origin"]}, "deny"),
            ("git.run", {"argv": ["status"]}, "allow"),
            ("git.run", {"argv": []}, "allow"),            # index out of range: no match
            ("git.run", {}, "allow"),                      # missing argument: no match
            ("git.run", {"argv": "push"}, "allow"),        # a string has no index 0
            ("git.run", None, "allow"),
            ("fs.write", {"path": "a/.env", "mode": "w"}, "deny"),
            ("fs.write", {"path": "a/.env"}, "allow"),     # every named argument must match
            ("fs.write", {"path": "a/b.txt", "mode": "w"}, "allow"),
            ("db.query", {"opts": {"readonly": False}}, "ask"),
            ("db.query", {"opts": {"readonly": True}}, "allow"),
            ("db.query", {"opts": None}, "allow"),
            ("x.n", {"count": 12}, "ask"),
            ("x.n", {"count": 2}, "allow"),
            ("x.n", {"count": [1]}, "allow"),              # a list is matched as its JSON text
        ]
        for path, args, expected in cases:
            self.assertEqual(policy.decide(path, args).action, expected, (path, args))
        self.assertEqual(policy.decide("git.run", {"argv": ["push"]}).rule, 'git.run {"argv.0": "push"}')

    def test_L11_values_that_are_not_strings_match_as_json(self):
        self.assertEqual(arg_text("plain"), "plain")
        self.assertEqual(arg_text(True), "true")
        self.assertEqual(arg_text(None), "null")
        self.assertEqual(arg_text(3), "3")
        self.assertEqual(arg_text(["a", 1]), '["a",1]')
        self.assertEqual(arg_text({"b": 1, "a": 2}), '{"a":2,"b":1}')
        self.assertEqual(lookup({"a": [{"b": 5}]}, "a.0.b"), (True, 5))
        self.assertEqual(lookup({"a": [1, 2]}, "a.-1"), (True, 2))
        for args, path in (({"a": 1}, "a.b"), ({"a": [1]}, "a.x"), ({"a": [1]}, "a.5"), (None, "a"), ("text", "0"), ({}, "")):
            self.assertEqual(lookup(args, path), (False, None), (args, path))

    def test_L12_malformed_rule_objects_are_errors(self):
        for rule in ({"tol": "a.b"}, {"tool": ""}, {"tool": 5}, {"args": {"x": "y"}}, {"tool": "a.b", "args": ["x"]},
                     {"tool": "a.b", "args": {"x": 5}}, {"tool": "a.b", "args": {"": "y"}}, {"tool": "a.b", "when": "x"}, {}):
            for key in ("allow", "ask", "deny"):
                with self.assertRaises(ConfigError, msg=repr(rule)):
                    policy_from_dict({key: [rule]})

    def test_L12_rules_round_trip_through_the_config_shape(self):
        raw = {"mode": "enforce", "default": "ask", "allow": ["a.*"], "ask": [],
               "deny": [{"tool": "a.rm", "args": {"path": "/*"}}]}
        self.assertEqual(policy_from_dict(raw).to_dict(), raw)
        # String rules serialize as before, so a policy hash recorded by an
        # older version still compares equal.
        self.assertEqual(Policy(allow=("a.b",)).to_dict()["allow"], ["a.b"])

    def test_L15_a_decision_that_depends_on_arguments_is_flagged(self):
        policy = policy_from_dict({"default": "allow", "deny": [{"tool": "fs.wri*", "args": {"path": "*.env"}}, "fs.rm"]})
        self.assertTrue(policy.depends_on_args("fs.write"))
        self.assertTrue(policy.depends_on_args("fs.write_x", alias="fs.write-x"))
        self.assertFalse(policy.depends_on_args("fs.rm"))
        self.assertFalse(policy.depends_on_args("fs.read"))

    def test_L13_L14_approval_settings(self):
        base = {"connectors": {"demo": {"type": "demo"}}}
        self.assertEqual(config_from_dict(base, "t", {}).approval, {"require_terminal": True, "ttl_s": 86400})
        self.assertEqual(config_from_dict(dict(base, approval={"ttl_s": 0}), "t", {}).approval, {"require_terminal": True, "ttl_s": 0})
        for bad in ({"require_terminal": "no"}, {"require_terminal": 0}, {"ttl_s": -1}, {"ttl_s": "1h"}, {"ttl_s": True}, {"tty": False}, []):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict(dict(base, approval=bad), "t", {})

    def test_L17_how_wide_an_approval_in_advance_a_project_allows(self):
        base = {"connectors": {"demo": {"type": "demo"}}}
        self.assertEqual(config_from_dict(base, "t", {}).standing, "all")
        self.assertEqual(config_from_dict(dict(base, approval={"ttl_s": 5}), "t", {}).standing, "all")
        for scope in ("off", "same-tool", "all"):
            config = config_from_dict(dict(base, approval={"standing": scope}), "t", {})
            self.assertEqual(config.standing, scope)
            self.assertEqual(config.describe()["approval"]["standing"], scope)
        for bad in ("", "ALL", "same_tool", "yes", True, False, None, 1, ["all"]):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict(dict(base, approval={"standing": bad}), "t", {})

    def test_L17_which_calls_an_approval_in_advance_covers(self):
        at = "2026-01-01T00:00:00Z"
        later = "2026-01-01T00:01:40Z"
        base = parse_ts(at)

        def view(*entries):
            return ExecutionView([{"type": "start", "id": "ex_1"}] + list(entries))

        plain = view({"type": "approval", "seqs": [1], "by": "pat", "ts": at})
        self.assertIsNone(plain.standing_for("a.b", 0, base))                              # an ordinary approval: what was pending, no more
        same = view({"type": "approval", "seqs": [1], "by": "pat", "standing": ["a.b"], "ts": at})
        self.assertEqual(same.standing_for("a.b", 60, base + 59)["by"], "pat")
        for other in ("a.c", "a.b_c", "a", "b.b", "*", ""):
            self.assertIsNone(same.standing_for(other, 60, base + 1), other)               # the tool by its name: no prefix, no pattern
        self.assertIsNotNone(same.standing_for("a.b", 60, base + 60))                      # at the limit
        self.assertIsNone(same.standing_for("a.b", 60, base + 61))                         # past it
        self.assertIsNotNone(same.standing_for("a.b", 0, base + 10 ** 9))                  # 0: approvals do not expire here
        every = view({"type": "approval", "seqs": [1], "by": "pat", "standing": ["*"], "ts": at})
        self.assertIsNotNone(every.standing_for("x.y", 60, base + 1))
        undated = view({"type": "approval", "seqs": [1], "by": "pat", "standing": ["*"]})
        self.assertIsNone(undated.standing_for("x.y", 60, base))                           # no readable time: too old, not for ever
        two = view({"type": "approval", "seqs": [1], "by": "pat", "standing": ["a.b"], "ts": at},
                   {"type": "approval", "seqs": [4], "by": "sam", "standing": ["a.b"], "ts": later})
        self.assertEqual(two.standing_for("a.b", 60, base + 120)["by"], "sam")             # the first has expired, the second holds
        self.assertIsNone(two.standing_for("a.b", 60, base + 200))
        for not_one in ({"standing": []}, {"standing": "a.b"}, {"standing": None}, {"standing": True}, {"via": "standing", "granted": at}):
            self.assertEqual(view(dict({"type": "approval", "seqs": [2], "by": "x", "ts": at}, **not_one)).standing, [], repr(not_one))
        used = view({"type": "approval", "seqs": [1], "by": "pat", "standing": ["a.b"], "ts": at},
                    {"type": "approval", "seqs": [2], "by": "pat", "via": "standing", "granted": at},
                    {"type": "approval", "seqs": [3], "by": "pat", "via": "standing", "granted": at},
                    {"type": "approval", "seqs": [3], "by": "pat", "via": "standing", "granted": at})
        self.assertEqual(used.standing[0]["seqs"], {2, 3})                                 # a call let through twice is one call
        self.assertEqual(used.approved, {1, 2, 3})


class OutputBudgets(unittest.TestCase):
    def test_T1_at_or_under_budget_is_untouched(self):
        self.assertEqual(truncate_text("hello", 5), ("hello", 0))
        self.assertEqual(truncate_text("", 0), ("", 0))
        self.assertEqual(budget_result({"a": 1}, 100), ({"a": 1}, False, 8))

    def test_T2_degenerate_budgets_stay_bounded(self):
        for budget in (0, -1, -10**9, 1, 3):
            for keep in ("head", "both"):
                text, dropped = truncate_text("x" * 1000, budget, keep)
                self.assertLessEqual(len(text), max(budget, 0) + 40)
                self.assertEqual(dropped, 1000 - max(budget, 0))
            shown, truncated, total = budget_result(["x" * 1000], budget)
            self.assertTrue(truncated)
            self.assertLessEqual(len(shown), max(budget, 0) + 40)

    def test_T3_structure_over_budget_becomes_a_flagged_preview(self):
        value = {"rows": list(range(1000))}
        shown, truncated, total = budget_result(value, 50)
        self.assertTrue(truncated)
        self.assertIsInstance(shown, str)
        self.assertGreater(total, 50)
        self.assertNotEqual(shown, value)

    def test_T4_marker_states_what_was_dropped(self):
        text, dropped = truncate_text("a" * 100, 10)
        self.assertEqual(dropped, 90)
        self.assertIn("90 chars dropped", text)

    def test_T5_both_ends_are_kept(self):
        text, dropped = truncate_text("START" + "-" * 1000 + "END", 40, keep="both")
        self.assertTrue(text.startswith("START"))
        self.assertTrue(text.endswith("END"))
        self.assertEqual(dropped, 1008 - 40)

    def test_T6_exactly_at_and_one_over(self):
        self.assertEqual(truncate_text("x" * 10, 10), ("x" * 10, 0))
        self.assertEqual(truncate_text("x" * 11, 10)[1], 1)
        self.assertFalse(budget_result("x" * 8, 10)[1])  # 8 chars + 2 quotes
        self.assertTrue(budget_result("x" * 9, 10)[1])

    def test_T7_bounded_log_under_a_flood(self):
        log = BoundedLog(100)
        for i in range(20000):
            log.add("line %d\n" % i)
        total = sum(len("line %d\n" % i) for i in range(20000))
        self.assertEqual(log.total, total)
        rendered = log.render()
        self.assertLessEqual(len(rendered), 100 + 40)
        self.assertEqual(log.dropped, total - 100)
        self.assertTrue(rendered.startswith("line 0\n"))
        self.assertTrue(rendered.endswith("line 19999\n"))
        self.assertLessEqual(len(log._tail), 20)  # chunks are dropped, not hoarded

    def test_T7_bounded_log_small_inputs_and_zero_budget(self):
        log = BoundedLog(100)
        log.add("abc")
        log.add("def")
        self.assertEqual((log.render(), log.dropped), ("abcdef", 0))
        one = BoundedLog(100)
        one.add("x" * 1000)
        self.assertEqual(one.dropped, 900)
        self.assertEqual(len(one.render()), 100 + len("\n[... 900 chars dropped ...]\n"))
        zero = BoundedLog(0)
        zero.add("anything")
        self.assertEqual(zero.dropped, 8)
        self.assertNotIn("anything", zero.render())


class Fingerprints(unittest.TestCase):
    def test_F1_key_order_does_not_matter(self):
        self.assertEqual(fingerprint("tool", "a.b", {"x": 1, "y": {"p": 1, "q": 2}}), fingerprint("tool", "a.b", {"y": {"q": 2, "p": 1}, "x": 1}))

    def test_F2_any_difference_changes_it(self):
        base = fingerprint("tool", "a.b", {"x": 1})
        for other in (("tool", "a.b", {"x": 2}), ("tool", "a.c", {"x": 1}), ("step", "a.b", {"x": 1}), ("tool", "a.b", {"x": "1"}),
                      ("tool", "a.b", {"x": 1, "y": None}), ("tool", "a.b", None), ("tool", "a.b", {"x": [1]}), ("tool", "a.b", {"x": 1.5})):
            self.assertNotEqual(base, fingerprint(*other), other)
        # List order is meaningful, unlike key order.
        self.assertNotEqual(fingerprint("tool", "a", {"l": [1, 2]}), fingerprint("tool", "a", {"l": [2, 1]}))

    def test_F3_non_finite_numbers_are_refused(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                canonical({"x": value})

    def test_F4_non_ascii_text_serializes_to_ascii(self):
        text = canonical({"k": "héllo 日本 \U0001f600"})
        self.assertTrue(text.isascii())
        self.assertNotEqual(fingerprint("tool", "a", {"k": "é"}), fingerprint("tool", "a", {"k": "e"}))


class Configuration(unittest.TestCase):
    def test_G5_env_reference_that_is_not_set(self):
        self.assertEqual(expand_env("Bearer ${TOKEN}", "x", {"TOKEN": "abc"}), "Bearer abc")
        self.assertEqual(expand_env("no reference", "x", {}), "no reference")
        with self.assertRaises(ConfigError) as caught:
            expand_env("${MISSING_ONE}", "connectors.gh.env.TOKEN", {})
        self.assertIn("MISSING_ONE", caught.exception.message)
        self.assertIn("connectors.gh.env.TOKEN", caught.exception.message)

    def test_environment_overrides_the_file_for_the_model_endpoint(self):
        raw = {"connectors": {"demo": {"type": "demo"}}, "llm": {"base_url": "http://file/v1", "model": "from-file"}}
        config = config_from_dict(raw, "test", {"CODEMODE_MODEL": "from-env"})
        self.assertEqual(config.llm, {"base_url": "http://file/v1", "model": "from-env"})
        self.assertEqual(config_from_dict(raw, "test", {}).llm["model"], "from-file")

    def test_another_providers_key_is_not_picked_up(self):
        # A key exported for one provider must not be sent to whatever
        # endpoint this runtime is pointed at.
        raw = {"connectors": {"demo": {"type": "demo"}}, "llm": {"base_url": "http://local/v1", "model": "m"}}
        config = config_from_dict(raw, "test", {"OPENAI_API_KEY": "sk-other", "ANTHROPIC_API_KEY": "sk-other"})
        self.assertNotIn("api_key", config.llm)

    def test_api_key_is_never_printed(self):
        raw = {"connectors": {"demo": {"type": "demo"}}, "llm": {"api_key": "sk-secret"}}
        self.assertNotIn("sk-secret", repr(config_from_dict(raw, "test", {}).describe()))


class CallLimits(unittest.TestCase):
    BASE = {"connectors": {"ci": {"type": "demo", "call_timeout_s": 90}, "db": {"type": "demo"}}}

    def test_C1_the_time_limit_of_one_call(self):
        config = config_from_dict(dict(self.BASE, limits={
            "call_timeout_s": 30, "call_timeouts": {"ci.run_build": 1800, "ci.run_*": 600, "*.vacuum": 900},
        }), "t", {})
        cases = [
            ("ci", "ci.run_build", "", 1800),      # the first pattern that matches wins
            ("ci", "ci.run_tests", "", 600),
            ("ci", "ci.status", "", 90),           # no pattern: the connector's own limit
            ("db", "db.query", "", 30),            # neither: the global limit
            ("db", "db.vacuum", "", 900),
            ("ci", "ci.run_build_x", "ci.run-build-x", 600),
            ("db", "db.t_2fa", "db.vacuum", 900),  # a pattern in the server's spelling applies too
        ]
        for connector, path, alias, expected in cases:
            self.assertEqual(config.call_timeout(connector, path, alias), expected, path)
        self.assertEqual(config_from_dict(self.BASE, "t", {}).call_timeout("db", "db.query"), 30)

    def test_C1_C2_malformed_limits_are_errors(self):
        for limits in ({"call_timeouts": ["ci.*"]}, {"call_timeouts": {"ci.*": 0}}, {"call_timeouts": {"ci.*": "5m"}},
                       {"call_timeouts": {"": 5}}, {"call_timeouts": {"ci.*": True}}):
            with self.assertRaises(ConfigError, msg=repr(limits)):
                config_from_dict(dict(self.BASE, limits=limits), "t", {})
        for extra in ({"call_timeout_s": 0}, {"call_timeout_s": "1"}, {"startup_timeout_s": -1}, {"max_concurrency": 0},
                      {"max_concurrency": 1.5}, {"max_concurrency": True}, {"max_concurency": 1}):
            with self.assertRaises(ConfigError, msg=repr(extra)):
                config_from_dict({"connectors": {"x": dict({"type": "demo"}, **extra)}}, "t", {})

    def test_C9_credentials_are_removed_from_values(self):
        secret = "tok_live_9f8e7d6c"
        value = {"headers": {"auth": "Bearer " + secret}, "rows": [secret, 7, None, {"note": "x" + secret + "y"}], secret: 1}
        cleaned, changed = redact(value, [secret])
        self.assertTrue(changed)
        self.assertNotIn(secret, json.dumps(cleaned))
        self.assertEqual(cleaned["headers"]["auth"], "Bearer [redacted]")
        self.assertEqual(cleaned["rows"][1:3], [7, None])
        self.assertEqual(cleaned["rows"][3], {"note": "x[redacted]y"})
        self.assertIn("[redacted]", cleaned)  # a key is text too

    def test_C9_what_is_not_redacted(self):
        self.assertEqual(redact({"a": "plain"}, ["tok_live_9f8e7d6c"]), ({"a": "plain"}, False))
        self.assertEqual(redact({"a": "the value 1 is true"}, ["1", "true", "", "abc"]), ({"a": "the value 1 is true"}, False))
        self.assertEqual(redact("text", []), ("text", False))
        self.assertEqual(redact(None, ["secret-value"]), (None, False))
        for name in ("GITHUB_TOKEN", "api_key", "X-Api-Key", "Authorization", "DB_PASSWORD", "client_secret", "AWS_SECRET_ACCESS_KEY", "Cookie"):
            self.assertTrue(looks_secret(name), name)
        for name in ("PATH", "PROJECT_ROOT", "LANG", "PORT", "DEBUG", "HOME"):
            self.assertFalse(looks_secret(name), name)

    def test_C10_literal_env_values_are_not_printed(self):
        raw = {"connectors": {"x": {"type": "mcp-stdio", "command": ["server"],
                                    "env": {"API_TOKEN": "literal-secret-value", "REGION": "eu", "REF": "${SOME_VAR}", "MIXED": "Bearer ${T}"}}}}
        shown = config_from_dict(raw, "t", {}).describe()["connectors"]["x"]["env"]
        self.assertEqual(shown, {"API_TOKEN": "(hidden)", "REGION": "(hidden)", "REF": "${SOME_VAR}", "MIXED": "Bearer ${T}"})
        # What the connector is started with is untouched.
        self.assertEqual(config_from_dict(raw, "t", {}).connectors["x"]["env"]["API_TOKEN"], "literal-secret-value")


class McpPieces(unittest.TestCase):
    def test_M4_what_a_tool_result_becomes(self):
        def text(*parts):
            return {"content": [{"type": "text", "text": part} for part in parts]}

        cases = [
            (text("plain words"), "plain words"),
            (text('{"a": [1, 2]}'), {"a": [1, 2]}),
            (text("42"), 42),
            (text("true"), True),
            (text("null"), None),
            (text("NaN"), "NaN"),                      # not JSON: stays text
            (text("{broken"), "{broken"),
            (text("one", "two"), ["one", "two"]),
            (text(), None),
            ({"content": [{"type": "text", "text": "ignored"}], "structuredContent": {"k": 1}}, {"k": 1}),
            ({"content": [], "structuredContent": 0}, 0),   # a falsy structured value still wins
            ("not a dict", "not a dict"),
            (None, None),
            ({"content": "not a list"}, None),
        ]
        for result, expected in cases:
            self.assertEqual(unwrap_result(result), expected, result)
        mixed = unwrap_result({"content": [{"type": "text", "text": "caption"}, {"type": "image", "mimeType": "image/png", "data": "QUJD" * 10}]})
        self.assertEqual(mixed, {"text": ["caption"], "other": [{"type": "image", "mimeType": "image/png", "chars": 40}]})

    def test_M4_text_kept_as_text_when_the_connector_says_so(self):
        for raw in ('{"a": 1}', "42", "true", "[1]", "words"):
            self.assertEqual(unwrap_result({"content": [{"type": "text", "text": raw}]}, parse_json_text=False), raw)
        # Structured content is still structured: the option is about text.
        self.assertEqual(unwrap_result({"content": [], "structuredContent": {"k": 1}}, parse_json_text=False), {"k": 1})

    def test_M4_an_error_result_raises_with_its_text(self):
        with self.assertRaises(ToolFailure) as caught:
            unwrap_result({"isError": True, "content": [{"type": "text", "text": "no such file"}]})
        self.assertEqual((caught.exception.kind, caught.exception.message), ("ToolError", "no such file"))
        with self.assertRaises(ToolFailure):
            unwrap_result({"isError": True, "structuredContent": {"would": "win otherwise"}})

    def test_M3_one_mailbox_per_connection(self):
        old, new = Mailbox(), Mailbox()
        waiting_old = old.expect({"id": 1, "method": "tools/call"}, None)
        waiting_new = new.expect({"id": 1, "method": "tools/call"}, None)   # the same id, on the new connection
        old.close()                                                          # the old process reached the end of its output
        self.assertTrue(waiting_old["event"].is_set())
        self.assertIsNone(waiting_old["message"])
        self.assertFalse(waiting_new["event"].is_set())                      # the new request is not woken by it
        self.assertIsNone(old.deliver({"id": 1, "result": {"late": True}}))  # nor answered by a late line from the old one
        self.assertFalse(waiting_new["event"].is_set())
        new.deliver({"id": 1, "result": {"ok": 1}})
        self.assertEqual(waiting_new["message"], {"id": 1, "result": {"ok": 1}})
        self.assertTrue(old.expect({"id": 2, "method": "x"}, None)["event"].is_set())   # a closed mailbox never keeps anyone waiting

    def test_M2_M7_what_else_arrives_on_the_stream(self):
        box = Mailbox()
        self.assertEqual(box.deliver({"id": "srv-1", "method": "ping"}), {"jsonrpc": "2.0", "id": "srv-1", "result": {}})
        self.assertEqual(box.deliver({"id": 9, "method": "sampling/createMessage"})["error"]["code"], -32601)
        seen = []
        slot = box.expect({"id": 5, "method": "tools/call", "params": {"_meta": {"progressToken": "t5"}}}, seen.append)
        box.deliver({"method": "notifications/progress", "params": {"progressToken": "t5", "progress": 1, "total": 2}})
        box.deliver({"method": "notifications/progress", "params": {"progressToken": "other", "progress": 9}})
        box.deliver({"method": "notifications/message", "params": {"data": "a log line"}})
        box.deliver({"level": "info"})                                          # JSON, but not a protocol message
        box.deliver(["a", "batch"])
        self.assertEqual(seen, ["1 of 2"])
        box.deliver({"id": 5, "result": {}})
        box.deliver({"method": "notifications/progress", "params": {"progressToken": "t5", "progress": 2, "total": 2}})
        self.assertEqual(seen, ["1 of 2"])                                      # after the response the token means nothing
        self.assertTrue(slot["event"].is_set())
        self.assertEqual(box.noise_note(), "")
        box.note_noise(b"Server listening on port 3000\r\n")
        box.note_noise(b"second line")
        self.assertIn("2 line(s)", box.noise_note())
        self.assertIn("Server listening on port 3000", box.noise_note())

    def test_M5_a_schema_is_cut_down_in_steps_until_it_fits(self):
        long = "words " * 200
        schema = {"type": "object", "required": ["p0"], "properties": {
            "p%d" % i: {"type": "string", "description": long, "properties": {"deep": {"type": "object", "description": long, "properties": {"deeper": {"type": "integer"}}}}}
            for i in range(300)}}
        size = len(json.dumps(schema))
        self.assertEqual(fit_schema(schema, size + 1), (schema, 0))        # fits: untouched, not flagged
        previous = size
        for budget in (200000, 60000, 20000, 5000, 600, 50, 0):
            fitted, original = fit_schema(schema, budget)
            now = len(json.dumps(fitted))
            self.assertEqual(original, size)
            self.assertLessEqual(now, max(budget, 120), budget)           # the last resort has a small fixed frame
            self.assertLessEqual(now, previous)
            self.assertEqual(fitted.get("type"), "object")
            previous = now
        medium, _ = fit_schema(schema, 60000)
        self.assertEqual(len(medium["properties"]), 300)                  # every parameter is still named
        self.assertEqual(medium["required"], ["p0"])
        tiny, _ = fit_schema(schema, 600)
        self.assertIn("300 properties", tiny["note"])
        for odd in (None, True, [], "text", {"type": "string"}):
            self.assertEqual(fit_schema(odd, 10 ** 6), (odd, 0))
        self.assertEqual(fit_schema({"a": object()}, 10)[1], 1)           # not JSON: an empty schema, flagged

    def test_M7_progress_as_one_line(self):
        self.assertEqual(progress_text({"progress": 2, "total": 5, "message": "building"}), "building (2 of 5)")
        self.assertEqual(progress_text({"progress": 2, "total": 5}), "2 of 5")
        self.assertEqual(progress_text({"progress": 0.5}), "0.5")
        self.assertEqual(progress_text({"message": "  linking  "}), "linking")
        for odd in ({}, None, "text", {"progress": "half"}, {"progress": True}):
            self.assertEqual(progress_text(odd), "")

    def test_M13_event_streams(self):
        def events(text):
            return list(iter_sse(iter(text.encode("utf-8").splitlines(True))))

        self.assertEqual(events("data: one\n\n"), [("message", "one")])
        self.assertEqual(events("event: endpoint\ndata: /messages?s=1\n\n"), [("endpoint", "/messages?s=1")])
        self.assertEqual(events("data: {\ndata: \"a\": 1}\n\n"), [("message", '{\n"a": 1}')])       # joined with a line break
        self.assertEqual(events(": comment\n\ndata: x\r\n\r\n: keep-alive\n\n"), [("message", "x")])
        self.assertEqual(events("event: ping\n\ndata: y\n\n"), [("message", "y")])                  # no data: not dispatched
        self.assertEqual(events("data:no space\ndata:  two spaces\n\n"), [("message", "no space\n two spaces")])
        self.assertEqual(events("id: 7\nretry: 100\ndata: z\n\n"), [("message", "z")])              # other fields are ignored
        self.assertEqual(events("data: cut off"), [("message", "cut off")])                        # a stream that just ends
        self.assertEqual(events(""), [])
        self.assertEqual(events("event: a\ndata: 1\n\ndata: 2\n\n"), [("a", "1"), ("message", "2")])  # the event name does not carry over

    def test_M12_M13_remote_connectors_in_the_config(self):
        good = {"connectors": {"web": {"type": "mcp-http", "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${T}"}},
                               "old": {"type": "mcp-sse", "url": "http://localhost:1/sse", "parse_json_text": False}}}
        self.assertEqual(sorted(config_from_dict(good, "t", {}).connectors), ["old", "web"])
        for spec in ({"type": "mcp-http"}, {"type": "mcp-http", "url": "example.com/mcp"}, {"type": "mcp-http", "url": "ftp://x"},
                     {"type": "mcp-http", "url": 5}, {"type": "mcp-sse", "url": "http://x", "headers": ["a"]},
                     {"type": "mcp-http", "url": "http://x", "headers": {"A": 1}}, {"type": "mcp-http", "url": "http://x", "command": ["x"]},
                     {"type": "mcp-stdio", "command": ["x"], "url": "http://x"}, {"type": "mcp-http", "url": "http://x", "parse_json_text": "no"}):
            with self.assertRaises(ConfigError, msg=repr(spec)):
                config_from_dict({"connectors": {"x": spec}}, "t", {})

    def test_M6_which_values_of_a_connector_are_credentials(self):
        env = {"GH_TOKEN": "tok_abcdefghijkl", "ROOT": "/srv/project-root", "REGION": "eu-central"}
        spec = {"env": {"TOKEN": "${GH_TOKEN}", "PROJECT": "${ROOT}", "REGION": "${REGION}", "LITERAL_KEY": "written-in-the-file"},
                "headers": {"Authorization": "Bearer ${GH_TOKEN}", "X-Region": "${REGION}"}, "secrets": ["REGION"]}
        saved = dict(os.environ)
        os.environ.update(env)
        try:
            values, secrets = resolve_env("x", spec)
            self.assertEqual(values["PROJECT"], "/srv/project-root")
            self.assertEqual(sorted(set(secrets)), ["eu-central", "tok_abcdefghijkl"])   # by name, and by the secrets list; a plain path is not one
            _, header_secrets = resolve_env("x", spec, "headers")
            self.assertIn("Bearer tok_abcdefghijkl", header_secrets)
            self.assertIn("tok_abcdefghijkl", header_secrets)                           # the token without its scheme, too
        finally:
            os.environ.clear()
            os.environ.update(saved)
        with self.assertRaises(ToolFailure) as caught:
            resolve_env("x", {"env": {"TOKEN": "${CODEMODE_TEST_UNSET_VARIABLE}"}})
        self.assertEqual(caught.exception.kind, "ConnectorUnavailable")
        self.assertIn("CODEMODE_TEST_UNSET_VARIABLE", caught.exception.message)

    def test_M17_what_a_child_process_gets_from_the_host(self):
        host = {"PATH": "/bin", "HOME": "/home/me", "XDG_CONFIG_HOME": "/home/me/.config", "JAVA_HOME": "/opt/java",
                "MYTOOL_ROOT": "/srv/tool", "MYTOOL_MODE": "fast", "UNRELATED": "x", "GH_TOKEN": "tok_abcdefghijkl"}
        base = {"PATH": "/bin", "HOME": "/home/me", "XDG_CONFIG_HOME": "/home/me/.config"}
        for inherit in (None, False, []):
            self.assertEqual(host_env(inherit, host), (base, []), repr(inherit))       # nothing asked for: the base list and no more
        self.assertEqual(host_env(["JAVA_HOME"], host)[0], dict(base, JAVA_HOME="/opt/java"))
        self.assertEqual(host_env(["MYTOOL_*"], host)[0], dict(base, MYTOOL_ROOT="/srv/tool", MYTOOL_MODE="fast"))
        self.assertEqual(host_env(["MYTOOL_?OOT", "NOT_SET"], host)[0], dict(base, MYTOOL_ROOT="/srv/tool"))
        self.assertEqual(host_env(True, host)[0], host)
        # Another case: one name on Windows, another variable everywhere else.
        folded = host_env(["mytool_*", "Java_Home"], host)[0]
        self.assertEqual(folded, dict(base, JAVA_HOME="/opt/java", MYTOOL_ROOT="/srv/tool", MYTOOL_MODE="fast") if os.name == "nt" else base)
        lower = host_env(None, {"Path": "/bin", "home": "/home/me", "other": "x"})[0]
        self.assertEqual(lower, {"Path": "/bin", "home": "/home/me"} if os.name == "nt" else {})
        for bad in ("JAVA_HOME", ["A", ""], ["A", 5], 1, {"A": "B"}, None):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict({"connectors": {"x": {"type": "mcp-stdio", "command": ["x"], "inherit_env": bad}}}, "t", {})
        for good in (True, False, [], ["JAVA_HOME", "MYTOOL_*"]):
            config_from_dict({"connectors": {"x": {"type": "mcp-stdio", "command": ["x"], "inherit_env": good}}}, "t", {})

    def test_M19_what_inherit_env_leaves_out(self):
        host = {"PATH": "/bin", "HOME": "/home/me", "MYTOOL_ROOT": "/srv/tool", "MYTOOL_MODE": "fast", "MYTOOL_OUTPUT": "json",
                "MYTOOL_API_KEY": "key_mnopqrstuv", "UNRELATED": "x"}
        base = {"PATH": "/bin", "HOME": "/home/me"}
        family = dict(base, MYTOOL_ROOT="/srv/tool", MYTOOL_MODE="fast", MYTOOL_API_KEY="key_mnopqrstuv")
        for order in (["MYTOOL_*", "!MYTOOL_OUTPUT"], ["!MYTOOL_OUTPUT", "MYTOOL_*"]):
            self.assertEqual(host_env(order, host)[0], family, order)                 # the order of the entries does not matter
        self.assertEqual(host_env(["MYTOOL_*", "!MYTOOL_*KEY", "!MYTOOL_OUTPUT"], host),
                         (dict(base, MYTOOL_ROOT="/srv/tool", MYTOOL_MODE="fast"), []))  # a credential left out is not one to clean up after
        self.assertEqual(host_env(["*", "!UNRELATED", "!MYTOOL_O*"], host)[0], family)   # everything but
        self.assertEqual(host_env(["!HOME"], host)[0], {"PATH": "/bin"})                 # the base list too
        self.assertEqual(host_env(["!NOT_SET", "!MYTOOL_OUTPUT"], host)[0], base)        # nothing asked for, nothing added
        folded = host_env(["MYTOOL_*", "!mytool_output"], host)[0]
        self.assertEqual("MYTOOL_OUTPUT" in folded, os.name != "nt")                     # one name on Windows, another variable elsewhere
        for bad in (["!"], ["MYTOOL_*", "!"], ["!!"]):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict({"connectors": {"x": {"type": "mcp-stdio", "command": ["x"], "inherit_env": bad}}}, "t", {})
        config_from_dict({"connectors": {"x": {"type": "mcp-stdio", "command": ["x"], "inherit_env": ["A_*", "!A_B"]}}}, "t", {})

    def test_M18_which_inherited_values_are_credentials(self):
        host = {"PATH": "/bin", "GH_TOKEN": "tok_abcdefghijkl", "MYTOOL_API_KEY": "key_mnopqrstuv", "MYTOOL_ROOT": "/srv/tool",
                "SSH_AUTH_SOCK": "/tmp/agent.sock"}
        self.assertEqual(host_env(None, host)[1], [])                                  # not inherited: nothing to clean
        self.assertEqual(host_env(["MYTOOL_*"], host)[1], ["key_mnopqrstuv"])          # by its name; a path next to it is not one
        self.assertEqual(sorted(host_env(True, host)[1]), ["/tmp/agent.sock", "key_mnopqrstuv", "tok_abcdefghijkl"])
        named_like_one = host_env(True, {"PATH": "/bin", "TMP": "/tmp", "USERNAME": "me"})
        self.assertEqual(named_like_one[1], [])                                        # the base list is never a credential

    def test_M15_where_the_search_for_a_config_stops(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as top:
            top_path = Path(top).resolve()
            deep = top_path / "home" / "repo" / "src" / "pkg"
            deep.mkdir(parents=True)
            home = top_path / "home"
            self.assertIsNone(find_config_upward(deep, home))
            (top_path / "codemode.json").write_text("{}")
            self.assertIsNone(find_config_upward(deep, home))                    # above the home folder: someone else's
            (home / "codemode.json").write_text("{}")
            self.assertEqual(find_config_upward(deep, home), home / "codemode.json")
            (home / "repo" / "codemode.json").write_text("{}")
            self.assertEqual(find_config_upward(deep, home), home / "repo" / "codemode.json")   # the nearest one wins
            (home / "repo" / "src" / ".git").mkdir()
            self.assertIsNone(find_config_upward(deep, home))                    # the repository ends at src: do not leave it
            (home / "repo" / "src" / "codemode.json").write_text("{}")
            self.assertEqual(find_config_upward(deep, home), home / "repo" / "src" / "codemode.json")
            self.assertIsNone(find_config_upward(home / "repo" / "src", home))   # the start folder is the caller's to check


class CommandTools(unittest.TestCase):
    TOOL = {
        "command": ["prog", "--mode", "{mode}", "{files}", "x={count}", {"if": "only", "then": ["-k", "{only}"]}, {"if": "verbose", "then": ["-v"]}, "{{literal}}"],
        "params": {"mode": {"type": "string", "default": "fast", "enum": ["fast", "full"]}, "files": {"type": "array", "default": []},
                   "count": {"type": "integer"}, "only": {"type": "string"}, "verbose": {"type": "boolean", "default": False}},
        "allow_env": ["CI_*", "DEBUG"],
    }

    def spec(self, **tool):
        return {"type": "commands", "tools": {"t": dict({"command": ["prog"]}, **tool)}}

    def test_K1_what_a_config_may_not_say(self):
        validate_spec("ci", self.spec())
        validate_spec("ci", {"type": "commands", "tools": {"t": self.TOOL}})
        bad = [
            {"type": "commands"}, {"type": "commands", "tools": {}}, {"type": "commands", "tools": {"t": "prog"}},
            self.spec(command=[]), self.spec(command="prog"), self.spec(command=[5]), self.spec(command=["prog", 5]),
            self.spec(command=["prog", "{missing}"]), self.spec(command=["prog", {"if": "x", "then": ["-x"]}]),
            self.spec(command=["{tool}", "--version"], params={"tool": {}}), self.spec(command=["bin/{name}"], params={"name": {}}),
            self.spec(command=["prog", {"when": "x"}], params={"x": {}}), self.spec(command=["prog", {"if": "x", "then": "-x"}], params={"x": {}}),
            self.spec(params={"x": {"type": "object"}}), self.spec(params={"x": {"type": "integer", "default": "three"}}),
            self.spec(params={"x": {"enum": []}}), self.spec(params={"x": {"enum": ["a"], "default": "b"}}), self.spec(params={"bad-name": {}}),
            self.spec(params={"env": {}}), self.spec(params={"x": {"kind": "string"}}), self.spec(timeout_s=0), self.spec(ok_exit_codes=[]),
            self.spec(ok_exit_codes=["0"]), self.spec(allow_env="CI_*"), self.spec(env={"A": 1}), self.spec(shell=True),
            dict(self.spec(), inherit_env="all"), dict(self.spec(), max_output_chars=10), dict(self.spec(), env=["A"]),
        ]
        for spec in bad:
            with self.assertRaises(ConfigError, msg=repr(spec)):
                validate_spec("ci", spec)
        with self.assertRaises(ConfigError) as caught:
            validate_spec("ci", self.spec(command=["prog", "{missing}"]))
        self.assertIn("{missing}", caught.exception.message)
        self.assertIn("connectors.ci.tools.t", caught.exception.message)

    def test_K2_expansion_never_makes_a_second_command(self):
        nasty = 'a b; rm -rf "x" && echo $(id) | tee `y`'
        argv = expand_command(self.TOOL, {"count": 3, "only": nasty, "files": ["one", "two words", "-rf"]})
        self.assertEqual(argv, ["prog", "--mode", "fast", "one", "two words", "-rf", "x=3", "-k", nasty, "{literal}"])
        self.assertEqual(expand_command(self.TOOL, {"count": 0, "mode": "full", "verbose": True}),
                         ["prog", "--mode", "full", "x=0", "-v", "{literal}"])
        # A parameter that was not given, or given as empty or false, leaves its conditional part out.
        for args in ({"count": 1}, {"count": 1, "only": ""}, {"count": 1, "verbose": False}):
            self.assertEqual(expand_command(self.TOOL, args), ["prog", "--mode", "fast", "x=1", "{literal}"], args)

    def test_K2_values_inside_an_element(self):
        tool = {"command": ["prog", "--out={dir}/{name}.log", "{flag}", "list={items}"],
                "params": {"dir": {}, "name": {}, "flag": {"type": "boolean"}, "items": {"type": "array"}}}
        self.assertEqual(expand_command(tool, {"dir": "C:/out dir", "name": "run 1", "flag": True, "items": ["a", 2]}),
                         ["prog", "--out=C:/out dir/run 1.log", "true", "list=a 2"])
        self.assertEqual(required_params(tool), ["dir", "name", "flag", "items"])
        self.assertEqual(required_params(self.TOOL), ["count"])   # the rest have defaults or sit behind their own condition

    def test_K3_arguments_are_checked_before_anything_runs(self):
        self.assertEqual(check_args("ci.t", self.TOOL, {"count": 2, "env": {"CI_RUN": "1", "DEBUG": "x"}}), ({"count": 2}, {"CI_RUN": "1", "DEBUG": "x"}))
        bad = [({}, "needs count"), ({"count": "2"}, "must be integer"), ({"count": True}, "must be integer"), ({"count": 1, "mode": "slow"}, "one of"),
               ({"count": 1, "files": "a.txt"}, "list"), ({"count": 1, "files": [["nested"]]}, "list"), ({"count": 1, "extra": 1}, "does not take extra"),
               ({"count": 1, "env": {"PATH": "/tmp"}}, "PATH"), ({"count": 1, "env": {"CI_X": 5}}, "strings"), ({"count": 1, "env": "CI_X=1"}, "strings"),
               ({"count": 1, "env": {"ci_x": "lower case is another name"}}, "ci_x")]
        for args, needle in bad:
            with self.assertRaises(ToolFailure, msg=repr(args)) as caught:
                check_args("ci.t", self.TOOL, args)
            self.assertEqual(caught.exception.kind, "BadArguments")
            self.assertIn(needle, caught.exception.message, args)
        with self.assertRaises(ToolFailure) as caught:
            check_args("ci.t", {"command": ["prog"]}, {"env": {"ANY": "x"}})
        self.assertIn("allow_env", caught.exception.hint)        # a tool that allows nothing says where that is decided

    def test_K5_output_over_the_budget_keeps_both_ends(self):
        text = "START " + "x" * 5000 + " END"
        cut, was_cut = cut_middle(text, 400)
        self.assertTrue(was_cut)
        self.assertTrue(cut.startswith("START ") and cut.endswith(" END"))
        self.assertIn("%d chars not shown" % (len(text) - 400), cut)
        self.assertLess(len(cut), 500)
        self.assertEqual(cut_middle("short", 400), ("short", False))
        self.assertEqual(cut_middle("x" * 400, 400), ("x" * 400, False))

    def test_K5_capture_is_bounded_and_counts_everything(self):
        capture = _Capture(keep=100)
        for i in range(1000):
            capture.add(b"%04d\n" % i)
        self.assertEqual(capture.total, 5000)
        self.assertEqual(capture.lost, 4800)
        data = capture.data()
        self.assertEqual(len(data), 200)
        self.assertTrue(data.startswith(b"0000\n0001\n") and data.endswith(b"0998\n0999\n"))
        self.assertEqual(capture.last_line(), "0999")
        small = _Capture(keep=100)
        small.add(b"only this\n")
        self.assertEqual((small.data(), small.lost, small.last_line()), (b"only this\n", 0, "only this"))
        self.assertEqual(_Capture().last_line(), "")

    def test_K9_output_that_is_not_utf8_and_crlf(self):
        self.assertEqual(decode_output(b"one\r\ntwo\rthree\n"), "one\ntwo\nthree\n")
        self.assertEqual(decode_output("h\u00e9llo \u65e5\u672c\r\n".encode("utf-8")), "h\u00e9llo \u65e5\u672c\n")
        legacy = decode_output(b"caf\xe9 \xff\xfe\r\n")           # not UTF-8: decoded some way, never an exception
        self.assertTrue(legacy.startswith("caf") and legacy.endswith("\n") and "\r" not in legacy)
        self.assertEqual(decode_output(b""), "")

    def test_P29_commands_array_items_and_per_tool_serial(self):
        from pathlib import Path as _Path
        from codemode_runtime.connectors.commands import CommandsConnector

        valid = {
            "type": "commands",
            "tools": {
                "run_ids": {
                    "command": ["prog", "{ids}"],
                    "params": {
                        "ids": {"type": "array", "items": {"type": "integer", "enum": [1, 2, 3]}, "default": [1, 2]},
                    },
                    "serial": True,
                }
            },
        }
        validate_spec("ci", valid)
        check_args("ci.run_ids", valid["tools"]["run_ids"], {"ids": [1, 3]})
        for bad_args in ({"ids": ["1"]}, {"ids": [True]}, {"ids": [4]}):
            with self.assertRaises(ToolFailure):
                check_args("ci.run_ids", valid["tools"]["run_ids"], bad_args)

        for bad_spec in (
            self.spec(params={"x": {"type": "string", "items": {"type": "string"}}}),
            self.spec(params={"x": {"type": "array", "items": {"type": "object"}}}),
            self.spec(params={"x": {"type": "array", "items": {"type": "integer", "enum": []}}}),
            self.spec(params={"x": {"type": "array", "items": {"type": "integer"}, "default": ["bad"]}}),
            self.spec(serial="yes"),
        ):
            with self.assertRaises(ConfigError, msg=repr(bad_spec)):
                validate_spec("ci", bad_spec)

        listed = CommandsConnector("ci", valid, _Path(".")).list_tools()
        self.assertEqual(listed[0]["inputSchema"]["properties"]["ids"]["items"], {"type": "integer", "enum": [1, 2, 3]})

    def test_P31_P32_P34_config_limits_examples_and_mcp_direct(self):
        cfg0 = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "limits": {"max_result_chars": 0}}, "test")
        self.assertEqual(cfg0.limits["max_result_chars"], 0)
        cfg_cut = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "limits": {"max_result_chars": -1}}, "test")
        self.assertEqual(cfg_cut.limits["max_result_chars"], -1)
        with self.assertRaises(ConfigError):
            config_from_dict({"connectors": {"demo": {"type": "demo"}}, "limits": {"max_result_chars": -2}}, "test")

        # Tool examples validated at config load and preserved in list_tools().
        from pathlib import Path as _Path
        from codemode_runtime.connectors.commands import CommandsConnector
        ex_spec = {
            "type": "commands",
            "tools": {
                "build": {
                    "command": ["cmake", "--preset", "{preset}"],
                    "params": {"preset": {"type": "string"}},
                    "examples": [{"preset": "release"}],
                }
            },
        }
        validate_spec("ci", ex_spec)
        self.assertEqual(CommandsConnector("ci", ex_spec, _Path(".")).list_tools()[0]["examples"], [{"preset": "release"}])
        for bad_ex in (
            self.spec(examples=[]),
            self.spec(examples=["not-a-dict"]),
            self.spec(command=["p", "{a}"], params={"a": {"type": "integer"}}, examples=[{"a": "not-an-int"}]),
        ):
            with self.assertRaises(ConfigError):
                validate_spec("ci", bad_ex)

        # mcp.expose_direct config validation.
        cfg_mcp = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "mcp": {"expose_direct": ["demo.list_*"]}}, "test")
        self.assertEqual(cfg_mcp.mcp_expose_direct, ["demo.list_*"])
        for bad_mcp in ("yes", {"bad": []}, {"expose_direct": [123]}, {"expose_direct": ["approve"]}, {"expose_direct": ["execute"]}):
            with self.assertRaises(ConfigError):
                config_from_dict({"connectors": {"demo": {"type": "demo"}}, "mcp": bad_mcp}, "test")

    def test_P35_P36_P37_cache_args_warm_pool_and_columnarize(self):
        from codemode_runtime.catalog import _sanitize_args_example
        from codemode_runtime.connectors import REDACTED
        from codemode_runtime.truncate import columnarize

        sanitized = _sanitize_args_example(
            {
                "query": "abc",
                "api_key": "plainval",
                "other": "sk-1234567890abcdef",
                "explicit": "hidden-token-value",
                "long_str": "z" * 120,
                "items": [1, 2, 3, 4],
            },
            ["hidden-token-value"],
        )
        assert sanitized is not None
        self.assertEqual(sanitized["query"], "str[3]")
        self.assertEqual(sanitized["api_key"], REDACTED)
        self.assertEqual(sanitized["other"], REDACTED)
        self.assertEqual(sanitized["explicit"], REDACTED)
        self.assertEqual(sanitized["items"], ["int", "int"])
        self.assertEqual(sanitized["long_str"], "str[120]")

        for sz in (1, 2, 8):
            c = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "executor": {"warm_pool_size": sz}}, "test")
            self.assertEqual(c.executor_warm_pool_size, sz)
        for bad_sz in (0, -1, 9, True, "2"):
            with self.assertRaises(ConfigError):
                config_from_dict({"connectors": {"demo": {"type": "demo"}}, "executor": {"warm_pool_size": bad_sz}}, "test")

        c_comp = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "compact_results": True}, "test")
        self.assertIs(c_comp.compact_results, True)
        with self.assertRaises(ConfigError):
            config_from_dict({"connectors": {"demo": {"type": "demo"}}, "compact_results": "yes"}, "test")

        rows = [{"id": i, "title": "Note %d" % i, "status": "open"} for i in range(5)]
        col, changed = columnarize(rows)
        self.assertTrue(changed)
        self.assertEqual([dict(zip(col["$cols"], r)) for r in col["$rows"]], rows)
        wrapped, w_changed = columnarize({"meta": 1, "items": rows})
        self.assertTrue(w_changed)
        self.assertEqual(wrapped["meta"], 1)
        self.assertEqual(wrapped["items"], col)
        short_out, short_changed = columnarize([{"a": 1, "b": 2}])
        self.assertFalse(short_changed)
        self.assertEqual(short_out, [{"a": 1, "b": 2}])

    def test_P38_describe_many_truncation_notice(self):
        from codemode_runtime.catalog import Catalog, MAX_SEARCH_RESULTS
        from codemode_runtime.policy import Policy

        cat = Catalog({}, Policy(), lambda: [])
        many = cat.describe_many(["missing.%d" % i for i in range(MAX_SEARCH_RESULTS + 5)])
        self.assertEqual(many.get("_truncated"), {
            "shown": MAX_SEARCH_RESULTS,
            "total": MAX_SEARCH_RESULTS + 5,
            "omitted": 5,
        })


class HttpApiTools(unittest.TestCase):
    BASE = "https://api.example.com/v1"

    def refused(self, call, kind="BadArguments"):
        with self.assertRaises(ToolFailure) as caught:
            call()
        self.assertEqual(caught.exception.kind, kind)
        return caught.exception

    def test_A1_the_name_of_a_tool_starts_with_its_method(self):
        self.assertEqual(openapi.tool_name("GET", "/notes/{id}"), "get_notes_id")
        self.assertEqual(openapi.tool_name("delete", "/a-b/{x}.json"), "delete_a_b_x_json")
        self.assertEqual(openapi.tool_name("get", "/"), "get_root")                 # no words in the path: still "get_" first
        paths = {"/a_b": {"get": {}}, "/a-b": {"get": {}, "post": {}}, "/a/b": {"get": {}}, "/": {"get": {}},
                 "/x": {"head": {}, "options": {}, "trace": {}, "parameters": [], "summary": "no operation this connector calls"}}
        found = openapi.operations({"paths": paths})
        self.assertEqual(found, {"get_root": ("get", "/"), "get_a_b": ("get", "/a-b"), "post_a_b": ("post", "/a-b"),
                                 "get_a_b_2": ("get", "/a/b"), "get_a_b_3": ("get", "/a_b")})
        # The same names whatever order the document lists its paths in.
        self.assertEqual(openapi.operations({"paths": dict(reversed(list(paths.items())))}), found)
        for name, (method, _) in found.items():
            self.assertTrue(name.startswith(method + "_"), name)
        self.assertEqual(assign_names(found), {name: name for name in found})       # and the catalog leaves each as it is
        for nothing in (None, [], {}, {"paths": None}, {"paths": []}, {"paths": {"/x": None}}, {"paths": {"/x": {"get": "text"}}}):
            self.assertEqual(openapi.operations(nothing), {})

    def test_A11_a_path_that_does_not_start_with_a_slash_is_not_an_operation(self):
        document = {"paths": {"@evil.example/x": {"get": {}}, "notes": {"get": {}}, "//evil.example/x": {"get": {}}, "/ok": {"get": {}}}}
        found = openapi.operations(document)
        self.assertEqual(sorted(found.values()), [("get", "//evil.example/x"), ("get", "/ok")])
        for method, path in found.values():                                         # and whatever a path holds, the host is the address's
            url = openapi.build_request(openapi.plan(document, method, path), {}, self.BASE)[1]
            self.assertEqual(urlsplit(url).hostname, "api.example.com", url)

    def test_A2_parameters_of_a_path_and_of_an_operation_and_references(self):
        document = {
            "paths": {"/things/{id}": {
                "parameters": [{"$ref": "#/components/parameters/Id"},
                               {"name": "limit", "in": "query", "schema": {"type": "integer"}, "description": "from the path"}],
                "get": {"parameters": [{"name": "limit", "in": "query", "required": True, "schema": {"type": "string"}, "description": "from the operation"},
                                       {"name": "id", "in": "query", "schema": {"type": "string"}},
                                       {"name": "session", "in": "cookie", "schema": {"type": "string"}},
                                       {"$ref": "#/components/parameters/Missing"}, {"$ref": "other.json#/Elsewhere"}, "nonsense"],
                        "requestBody": {"$ref": "#/components/requestBodies/Thing"}},
            }},
            "components": {
                "parameters": {"Id": {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}},
                "requestBodies": {"Thing": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Thing"}}}}},
                "schemas": {"Thing": {"type": "object", "properties": {"self": {"$ref": "#/components/schemas/Thing"}, "far": {"$ref": "other.json#/Far"}}}},
            },
        }
        schema = openapi.describe_tool(document, "get_things_id", "get", "/things/{id}")["inputSchema"]
        self.assertEqual(list(schema["properties"]), ["id", "limit", "id_query", "body"])   # two called id: both usable
        self.assertEqual(schema["required"], ["id", "limit", "body"])
        self.assertEqual(schema["properties"]["limit"], {"type": "string", "description": "from the operation"})   # the operation's own wins
        self.assertEqual(schema["properties"]["body"], {"$ref": "#/$defs/Thing"})
        self.assertEqual(schema["$defs"]["Thing"]["properties"]["self"], {"$ref": "#/$defs/Thing"})                # refers to itself, and ends
        self.assertIn("other.json#/Far", schema["$defs"]["Thing"]["properties"]["far"]["description"])           # another file: said, not followed
        self.assertEqual(signature("api.get_things_id", schema), "api.get_things_id(id: int, limit: str, body: dict, id_query: str = ...) -> Any")
        # A {name} in the path that nobody declared is a required text; a path parameter with no place in the path is none.
        loose = {"paths": {"/a/{x}/b/{y}": {"get": {"parameters": [{"name": "y", "in": "path", "schema": {"type": "integer"}}, {"name": "ghost", "in": "path"}]}}}}
        self.assertEqual([(p["arg"], p["required"]) for p in openapi.plan(loose, "get", "/a/{x}/b/{y}")["params"]], [("y", True), ("x", True)])
        self.assertEqual(openapi.build_request(openapi.plan(loose, "get", "/a/{x}/b/{y}"), {"x": "one", "y": 2}, self.BASE)[1], self.BASE + "/a/one/b/2")

    def test_A2_a_body_that_reaches_every_schema_stays_under_a_size(self):
        schemas = {"S%d" % i: {"type": "object", "description": "d" * 500, "properties": {"next": {"$ref": "#/components/schemas/S%d" % (i + 1)}}}
                   for i in range(200)}
        schemas["S200"] = {"type": "string"}
        document = {"paths": {"/big": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/S0"}}}}}}},
                    "components": {"schemas": schemas}}
        tool = openapi.describe_tool(document, "post_big", "post", "/big", budget=5000)
        defs = tool["inputSchema"]["$defs"]
        self.assertLess(len(json.dumps(tool)), 7000)
        self.assertEqual(defs["S0"]["type"], "object")                              # the nearest are there
        hidden = [key for key, value in defs.items() if "type" not in value]
        self.assertEqual(len(hidden), 1)                                            # the first that did not fit says so; nothing behind it is copied
        self.assertIn("schema %s is not shown" % hidden[0], defs[hidden[0]]["description"])
        self.assertIn("5000", defs[hidden[0]]["description"])
        self.assertIn("#/components/schemas/" + hidden[0], defs[hidden[0]]["description"])   # and where the rest is
        self.assertEqual(type_of(tool["inputSchema"]["properties"]["body"], tool["inputSchema"]), "dict")

    def test_A2_the_shape_of_an_answer(self):
        document = {"components": {"schemas": {
            "Note": {"allOf": [{"$ref": "#/components/schemas/Base"},
                               {"type": "object", "properties": {"title": {"type": "string"}, "author": {"$ref": "#/components/schemas/User"}}}]},
            "Base": {"type": "object", "properties": {"id": {"type": "integer"}}},
            "User": {"type": "object", "properties": {"name": {"type": "string"}, "boss": {"$ref": "#/components/schemas/User"}}},
            "Loop": {"$ref": "#/components/schemas/Loop"},
        }}}

        def ref(name):
            return {"$ref": "#/components/schemas/" + name}

        self.assertEqual(openapi.outline(document, {"type": "array", "items": ref("Note")}), {"type": "array", "items": {
            "type": "object", "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "author": {"type": "object"}}}})
        self.assertEqual(openapi.outline(document, ref("User")), {"type": "object", "properties": {
            "name": {"type": "string"}, "boss": {"type": "object", "properties": {"name": {"type": "string"}, "boss": {"type": "object"}}}}})
        for nothing in (ref("Loop"), ref("Nowhere"), None, "text", {}):             # a reference that never ends, or leads nowhere
            self.assertEqual(openapi.outline(document, nothing), {})
        wide = openapi.outline(document, {"type": "object", "properties": {"p%d" % i: {"type": "string"} for i in range(100)}})
        self.assertEqual(len(wide["properties"]), 40)
        self.assertIn("100 properties in all", wide["description"])                 # cut, and says so

    def test_A3_a_path_value_cannot_change_the_route(self):
        steps = openapi.plan({"paths": {"/files/{name}/meta": {"get": {}}}}, "get", "/files/{name}/meta")

        def address(value):
            return openapi.build_request(steps, {"name": value}, self.BASE)[1]

        for value, segment in (("a/b", "a%2Fb"), ("x?y=1#z", "x%3Fy%3D1%23z"), ("two words", "two%20words"), ("../../admin", "..%2F..%2Fadmin"),
                               ("{name}", "%7Bname%7D"), ("%2e%2e", "%252e%252e"), ("a\\b", "a%5Cb"), ("@evil.example", "%40evil.example"),
                               (7, "7"), (True, "true"), ("...", "...")):
            url = address(value)
            self.assertEqual(url, "%s/files/%s/meta" % (self.BASE, segment))
            parts = urlsplit(url)
            self.assertEqual((parts.hostname, parts.path.count("/"), parts.query, parts.fragment), ("api.example.com", 4, "", ""), url)
        for value in ("", ".", ".."):
            self.assertIn("another route", self.refused(lambda: address(value)).hint)
        self.assertIn("name", self.refused(lambda: openapi.build_request(steps, {}, self.BASE)).message)

    def test_A4_query_values(self):
        params = [
            {"name": "q", "in": "query"}, {"name": "tag", "in": "query"}, {"name": "ids", "in": "query", "explode": False},
            {"name": "pipes", "in": "query", "style": "pipeDelimited"}, {"name": "flag", "in": "query"},
            {"name": "filter", "in": "query", "style": "deepObject"}, {"name": "opts", "in": "query"},
            {"name": "blob", "in": "query", "content": {"application/json": {"schema": {"type": "object"}}}},
            {"name": "api_key", "in": "query"},
        ]
        steps = openapi.plan({"paths": {"/s": {"get": {"parameters": params}}}}, "get", "/s", hidden_query=["api_key"])

        def query(**args):
            return urlsplit(openapi.build_request(steps, args, "http://h", {"api_key": "K"})[1]).query

        self.assertEqual(query(), "api_key=K")
        self.assertEqual(query(q="a&b=c d"), "q=a%26b%3Dc%20d&api_key=K")
        self.assertEqual(query(tag=["x", "y"]), "tag=x&tag=y&api_key=K")            # a list: repeated
        self.assertEqual(query(ids=[1, 2]), "ids=1%2C2&api_key=K")                  # or joined, when the document says so
        self.assertEqual(query(pipes=["a", "b"]), "pipes=a%7Cb&api_key=K")
        self.assertEqual(query(flag=False), "flag=false&api_key=K")
        self.assertEqual(query(filter={"name": "n", "n": 1}), "filter%5Bname%5D=n&filter%5Bn%5D=1&api_key=K")
        self.assertEqual(query(opts={"a": 1}), "a=1&api_key=K")
        self.assertEqual(query(blob={"a": [1]}), "blob=%7B%22a%22%3A%5B1%5D%7D&api_key=K")
        self.assertEqual(query(q=None), "api_key=K")                                # nothing given is nothing sent
        # The config's value is not a parameter, and no spelling of a call replaces it.
        self.assertNotIn("api_key", [param["arg"] for param in steps["params"]])
        self.refused(lambda: query(api_key="mine"))
        self.assertIn("set by the config", self.refused(lambda: query(opts={"api_key": "mine"})).message)

    def test_A5_headers_a_caller_may_and_may_not_set(self):
        params = [{"name": name, "in": "header"} for name in ("X-Trace", "Authorization", "accept", "Content-Type", "X-Api-Key", "Cookie")]
        steps = openapi.plan({"paths": {"/h": {"get": {"parameters": params}}}}, "get", "/h", hidden_headers=["x-api-key"])
        self.assertEqual([param["arg"] for param in steps["params"]], ["X-Trace"])
        self.assertEqual(openapi.build_request(steps, {"X-Trace": "t"}, "http://h")[2], {"X-Trace": "t"})
        for args in ({"Authorization": "Bearer mine"}, {"X-Api-Key": "mine"}, {"X-Trace": "a\r\nAuthorization: Bearer mine"}, {"X-Trace": "a\nb"}):
            self.refused(lambda: openapi.build_request(steps, args, "http://h"))

    def test_A6_bodies(self):
        def steps_for(content, required=False, parameters=()):
            operation = {"requestBody": {"required": required, "content": content}, "parameters": list(parameters)}
            return openapi.plan({"paths": {"/b": {"post": operation}}}, "post", "/b")

        def sent(steps, body):
            return openapi.build_request(steps, {steps["body"]["arg"]: body}, "http://h")[2:]

        # JSON is chosen where the document offers a choice, under the type the document gave it.
        headers, data = sent(steps_for({"multipart/form-data": {}, "application/x-www-form-urlencoded": {}, "application/vnd.api+json": {}}), {"a": [1, "é"]})
        self.assertEqual((headers, json.loads(data)), ({"Content-Type": "application/vnd.api+json"}, {"a": [1, "é"]}))
        self.assertEqual(sent(steps_for({"*/*": {}}), [1])[0], {"Content-Type": "application/json"})
        form = steps_for({"application/x-www-form-urlencoded": {}}, required=True)
        self.assertEqual(sent(form, {"a": "1 2", "b": ["x", "y&z"], "c": True}), ({"Content-Type": "application/x-www-form-urlencoded"}, b"a=1%202&b=x&b=y%26z&c=true"))
        self.assertEqual(sent(steps_for({"text/plain": {}}), "café"), ({"Content-Type": "text/plain"}, "café".encode("utf-8")))
        cannot = steps_for({"multipart/form-data": {}})
        self.assertEqual(openapi.build_request(cannot, {}, "http://h")[2:], ({}, None))    # with no body it can still be called
        self.assertIn("multipart/form-data", self.refused(lambda: sent(cannot, {"file": "x"})).message)
        self.assertIn("body", self.refused(lambda: openapi.build_request(form, {}, "http://h")).message)   # required, and missing
        self.refused(lambda: sent(form, "text"))                                                            # a form that is not fields
        self.assertEqual(steps_for({"application/json": {}}, parameters=[{"name": "body", "in": "query"}])["body"]["arg"], "request_body")
        self.assertIsNone(steps_for({})["body"])

    def test_A7_arguments_are_checked_before_anything_is_sent(self):
        document = {"paths": {"/n/{id}": {"get": {"parameters": [{"name": "limit", "in": "query"}]}}}}
        steps = openapi.plan(document, "get", "/n/{id}")
        failure = self.refused(lambda: openapi.build_request(steps, {"id": 1, "nope": 2, "also": 3}, "http://h"))
        self.assertIn("also, nope", failure.message)
        self.assertIn("id, limit", failure.hint)
        self.assertIn("needs id", self.refused(lambda: openapi.build_request(steps, {"limit": 1}, "http://h")).message)

    def test_A8_answers(self):
        value = openapi.answer_value
        self.assertEqual(value("application/json; charset=utf-8", b'{"a": [1]}'), {"a": [1]})
        self.assertEqual(value("application/problem+json", b'{"a": 1}'), {"a": 1})
        self.assertEqual(value(None, b"[1, 2]"), [1, 2])                            # no type given: JSON if it is JSON
        self.assertEqual(value(None, b"words"), "words")
        self.assertIsNone(value("application/json", b""))
        self.assertEqual(value("application/json", b"not json"), "not json")       # it says JSON and is not: the text
        self.assertEqual(value("application/json", b'{"n": NaN}'), '{"n": NaN}')   # NaN is not JSON, and would not survive the log
        self.assertEqual(value("text/plain", "café\r\n".encode("utf-8")), "café\r\n")
        self.assertEqual(value("text/csv", b"a,b\n1,2\n"), "a,b\n1,2\n")
        for kind, body in (("application/octet-stream", b"plain ascii"), ("image/png", b"\x89PNG"), ("text/plain", b"\xff\xfe\x00")):
            described = value(kind, body)
            self.assertEqual((described["content_type"], described["bytes"]), (kind, len(body)))
            self.assertNotIn(body.decode("latin-1"), json.dumps(described))

    def test_A8_what_is_read_of_an_answer_is_bounded(self):
        self.assertEqual(openapi.read_capped(io.BytesIO(b"x" * 10), 10), (b"x" * 10, False))
        self.assertEqual(openapi.read_capped(io.BytesIO(b"x" * 11), 10), (b"x" * 10, True))
        self.assertEqual(openapi.read_capped(io.BytesIO(b""), 10), (b"", False))

        class Endless:
            given = 0

            def read(self, size):
                self.given += size
                return b"x" * size

        stream = Endless()
        data, more = openapi.read_capped(stream, 200000)
        self.assertEqual((len(data), more), (200000, True))
        self.assertLessEqual(stream.given, 200001)                                  # it stopped asking: memory is bounded by the limit
        with self.assertRaises(socket.timeout):
            openapi.read_capped(Endless(), 10 ** 9, deadline=time.monotonic() - 1)

    def test_A9_the_start_of_an_error_body(self):
        self.assertEqual(openapi._preview(b'{"error":\n  "no"}', False), '{"error": "no"}')
        cut = openapi._preview(b"x" * 1000, False)
        self.assertTrue(cut.startswith("x" * 300 + " ") and cut.endswith("[... 700 more chars not shown ...]"), cut[-60:])
        self.assertTrue(openapi._preview(b"short", True).endswith("[... the rest of the body is not shown ...]"))
        self.assertEqual(openapi._preview(b"", False), "")

    def test_A11_where_requests_go(self):
        def where(document, source, configured=None):
            return openapi.base_url_of("api", document, source, configured)

        def doc(*servers):
            return {"servers": list(servers)}

        full = doc({"url": "https://api.example.com/v2/"}, {"url": "https://second.example.com"})
        self.assertEqual(where(full, None), "https://api.example.com/v2")                                       # a file of the project: its first server
        self.assertEqual(where(full, None, "http://localhost:8080/"), "http://localhost:8080")                    # the config wins
        self.assertEqual(where(full, "https://docs.example.org/spec.json", "https://api.example.com"), "https://api.example.com")
        self.assertEqual(where(full, "https://api.example.com/docs/openapi.json"), "https://api.example.com/v2")  # the host it was fetched from
        self.assertEqual(where(full, "https://API.example.com:443/openapi.json"), "https://api.example.com/v2")   # the same host, written another way
        self.assertEqual(where(doc({"url": "/v1"}), "https://h.example/docs/openapi.json"), "https://h.example/v1")
        self.assertEqual(where(doc({"url": "v1"}), "https://h.example/docs/openapi.json"), "https://h.example/docs/v1")
        self.assertEqual(where({}, "http://h.example:8080/openapi.json"), "http://h.example:8080")               # no server named: that host
        variables = {"region": {"default": "eu"}, "base": {"default": "v3"}}
        self.assertEqual(where(doc({"url": "https://{region}.example.com/{base}", "variables": variables}), None), "https://eu.example.com/v3")
        refused = [
            (full, "https://docs.example.org/openapi.json"),                        # another host
            (full, "http://api.example.com/openapi.json"),                          # the same host over another scheme
            (full, "https://api.example.com:8443/openapi.json"),                    # another port
            (doc({"url": "//evil.example/v1"}), "https://h.example/openapi.json"),  # a relative form that names a host
            (doc({"url": "/v1"}), None),                                            # a file that names no host
            ({}, None),
            (doc({"url": "https://{region}.example.com"}), None),                   # a variable with no default
        ]
        for document, source in refused:
            failure = self.refused(lambda: where(document, source), "ConnectorUnavailable")
            self.assertIn("base_url", failure.hint, (document, source))

    def test_A12_what_a_config_may_not_say(self):
        def load(**spec):
            return config_from_dict({"connectors": {"api": dict({"type": "openapi"}, **spec)}}, "test", {})

        load(spec="openapi.json")
        load(spec="https://h/openapi.json", base_url="https://h/v1", headers={"A": "${T}"}, query={"k": "${K}"}, secrets=["k"], call_timeout_s=5)
        for bad in ({}, {"spec": ""}, {"spec": 7}, {"spec": "x.json", "base_url": "ftp://h"}, {"spec": "x.json", "base_url": "https://h/v1?key=1"},
                    {"spec": "x.json", "headers": {"A": 1}}, {"spec": "x.json", "query": ["k"]}, {"spec": "x.json", "url": "https://h"},
                    {"spec": "https://user:word@h/openapi.json"}, {"spec": "x.json", "base_url": "https://user:word@h/v1"}):   # a password in an address
            with self.assertRaises(ConfigError, msg=repr(bad)):
                load(**bad)
        shown = load(spec="x.json", query={"key": "a-literal-value", "other": "${NAME}"}).describe()["connectors"]["api"]["query"]
        self.assertEqual(shown, {"key": "(hidden)", "other": "${NAME}"})            # a value written out is not printed back


class ProjectHelpers(unittest.TestCase):
    def test_P6_what_is_in_a_helper_module_is_read_without_running_it(self):
        source = '''"""Things this project does often.

More detail that search does not need.
"""
import os
raise SystemExit("a helper file must never be executed on the host")

def run_suite(name, retries=2, *extra, only=None, **options):
    """Run one test suite and keep the failures.

    Longer text."""
    return name

def _private():
    pass

def no_doc(a, /, b: int = 3) -> list: return []

class NotAFunction:
    def method(self): pass

async def also_skipped(): pass
'''
        (module,) = describe_helpers({"ci": source})
        self.assertEqual(module["doc"], "Things this project does often.")
        self.assertEqual(module["functions"], [
            {"name": "run_suite", "signature": "helpers.ci.run_suite(name, retries=2, *extra, only=None, **options)",
             "doc": "Run one test suite and keep the failures."},
            {"name": "no_doc", "signature": "helpers.ci.no_doc(a, /, b: int=3)", "doc": ""},
        ])

    def test_P2_a_file_that_does_not_parse_is_listed_with_the_error(self):
        modules = describe_helpers({"good": "def f():\n    return 1\n", "broken": "def f(:\n    pass\n", "empty": ""})
        self.assertEqual([m["module"] for m in modules], ["broken", "empty", "good"])
        self.assertIn("SyntaxError", modules[0]["error"])
        self.assertIn("line 1", modules[0]["error"])
        self.assertEqual(modules[0]["functions"], [])
        self.assertNotIn("error", modules[1])
        self.assertEqual(modules[2]["functions"][0]["signature"], "helpers.good.f()")

    def test_P6_a_long_docstring_line_is_cut(self):
        (module,) = describe_helpers({"m": 'def f():\n    """%s"""\n' % ("word " * 200)})
        self.assertLessEqual(len(module["functions"][0]["doc"]), 300)
        self.assertTrue(module["functions"][0]["doc"].endswith("..."))


class ProjectSetup(unittest.TestCase):
    def convert(self, servers):
        return connectors_from_servers(servers)

    def test_U1_server_lists_in_each_shape(self):
        claude = '{"mcpServers": {"files": {"command": "npx", "args": ["-y", "pkg", "."], "env": {"MODE": "ro"}, "cwd": "sub"}}}'
        editor = '{"servers": {"web": {"type": "http", "url": "https://example.com/mcp"}}, "inputs": []}'
        self.assertEqual(self.convert(read_server_list(claude, "f"))[0],
                         {"files": {"type": "mcp-stdio", "command": ["npx", "-y", "pkg", "."], "env": {"MODE": "ro"}, "cwd": "sub"}})
        self.assertEqual(self.convert(read_server_list(editor, "f"))[0], {"web": {"type": "mcp-http", "url": "https://example.com/mcp"}})
        kinds = {"a": {"type": "sse", "url": "http://x/sse"}, "b": {"url": "http://x/mcp"}, "c": {"type": "streamable-http", "url": "http://x"},
                 "d": {"transport": "sse", "serverUrl": "http://y/sse"}}
        self.assertEqual({k: v["type"] for k, v in self.convert(kinds)[0].items()}, {"a": "mcp-sse", "b": "mcp-http", "c": "mcp-http", "d": "mcp-sse"})
        connectors, _, notes = self.convert({"off": {"command": "x", "disabled": True}, "odd": "not an object", "empty": {}, "plain": {"command": "x", "args": [1, True]}})
        self.assertEqual(connectors, {"plain": {"type": "mcp-stdio", "command": ["x", "1", "True"]}})
        self.assertEqual(len(notes), 3)
        for text in ("{not json", "[1]", '{"other": {}}', '{"mcpServers": []}'):
            with self.assertRaises(ConfigError, msg=text):
                read_server_list(text, "f")

    def test_U2_a_literal_credential_is_never_copied(self):
        servers = {"gh": {
            "command": "srv",
            "env": {"GITHUB_TOKEN": "ghp_literal_value_1234567890", "REGION": "eu", "REF": "${GH_REF}", "WITH_DEFAULT": "${GH_HOST:-github.com}",
                    "ASKED": "${input:api-key}", "PORT": 8080},
        }, "web": {"url": "https://x/mcp", "headers": {"Authorization": "Bearer abc-literal-token", "X-Api-Key": "k-literal", "Accept-Language": "en"}}}
        connectors, export, notes = self.convert(servers)
        self.assertEqual(connectors["gh"]["env"], {
            "GITHUB_TOKEN": "${GH_GITHUB_TOKEN}", "REGION": "eu", "REF": "${GH_REF}", "WITH_DEFAULT": "${GH_HOST}", "ASKED": "${API_KEY}", "PORT": "8080"})
        self.assertEqual(connectors["web"]["headers"], {"Authorization": "Bearer ${WEB_TOKEN}", "X-Api-Key": "${WEB_X_API_KEY}", "Accept-Language": "en"})
        self.assertEqual(export, ["API_KEY", "GH_GITHUB_TOKEN", "WEB_TOKEN", "WEB_X_API_KEY"])
        everything = json.dumps([connectors, export, notes])
        for literal in ("ghp_literal_value_1234567890", "abc-literal-token", "k-literal"):
            self.assertNotIn(literal, everything)
        config_from_dict({"connectors": connectors}, "t", {})        # what comes out is a valid config

    def test_U2_a_credential_under_an_innocent_name(self):
        # The name says nothing, the value does: a password inside a URL, a
        # token with a well-known prefix, a long opaque string.
        hidden = {"DATABASE_URL": "postgres://app:s3cr3t-pw@db.internal:5432/prod", "BUILD_ID": "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432",
                  "SERVICE": "sk-proj-abcdefghijklmnop", "SESSION": "eyJhbGciOiJIUzI1NiJ9.payload.signature"}
        plain = {"REGION": "eu-central-1", "LOG_LEVEL": "debug", "ENDPOINT": "https://api.example.com/v1", "WORKDIR": "C:/Users/someone/a/long/path/to/the/project/folder",
                 "FEATURES": "alpha,beta,gamma,delta,epsilon,zeta,eta,theta", "EMPTY": "", "COUNT": "1234567890123456789012345678901234567890"}
        connectors, export, notes = self.convert({"db": {"command": "srv", "env": dict(hidden, **plain)}})
        env = connectors["db"]["env"]
        for key, value in hidden.items():
            self.assertEqual(env[key], "${DB_%s}" % key, key)
            self.assertNotIn(value, json.dumps([connectors, notes]))
            self.assertTrue(value_looks_secret(value), key)
        for key, value in plain.items():
            self.assertEqual(env[key], value, key)
            self.assertFalse(value_looks_secret(value), key)
        self.assertEqual(export, sorted("DB_" + key for key in hidden))

    def test_U3_names_a_program_can_write(self):
        self.assertEqual(connector_name("my-server", []), "my_server")
        self.assertEqual(connector_name("2fa", []), "s_2fa")
        self.assertEqual(connector_name("tools", []), "tools_server")
        self.assertEqual(connector_name("state", []), "state_server")
        self.assertEqual(connector_name("---", []), "server")
        self.assertEqual(connector_name("a.b", ["a_b"]), "a_b_2")
        self.assertEqual(connector_name("a b", ["a_b", "a_b_2"]), "a_b_3")
        connectors, _, notes = self.convert({"my-server": {"command": "x"}, "my.server": {"command": "y"}, "search": {"command": "z"}})
        self.assertEqual(sorted(connectors), ["my_server", "my_server_2", "search_server"])
        self.assertEqual(len(notes), 3)
        for name in connectors:
            self.assertTrue(name.isidentifier())

    def test_U3_the_runtimes_own_server_is_left_out(self):
        own = [{"command": "codemode", "args": ["serve"]}, {"command": "python", "args": ["/x/code-mode/main.py", "--config", "codemode.json", "serve"]},
               {"command": "py", "args": ["-m", "codemode_runtime", "serve"]}]
        for raw in own:
            connectors, _, notes = self.convert({"cm": raw})
            self.assertEqual(connectors, {}, raw)
            self.assertIn("own MCP server", notes[0])
        self.assertEqual(sorted(self.convert({"other": {"command": "serve", "args": ["--port", "1"]}})[0]), ["other"])

    def test_U4_the_starting_policy(self):
        tools = {
            "fs": [{"name": "read_file", "annotations": {"readOnlyHint": True}}, {"name": "write_file", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
                   {"name": "get_secret_and_delete", "annotations": {"readOnlyHint": False, "destructiveHint": True}}, {"name": "list_dir", "annotations": {"readOnlyHint": True}}],
            "plain": [{"name": "list_items"}, {"name": "add_item"}],
            "down": None,
        }
        policy = starting_policy(tools)
        self.assertEqual((policy["mode"], policy["default"], policy["deny"]), ("enforce", "ask", ["*.delete_*"]))
        self.assertEqual(policy["allow"], ["fs.read_file", "fs.list_dir", "plain.list_*", "plain.get_*", "plain.search_*", "plain.read_*",
                                           "down.list_*", "down.get_*", "down.search_*", "down.read_*"])
        self.assertEqual(policy["ask"], ["fs.write_file", "fs.get_secret_and_delete"])
        decided = policy_from_dict(policy)
        self.assertEqual(decided.decide("fs.read_file").action, "allow")
        self.assertEqual(decided.decide("fs.get_secret_and_delete").action, "ask")     # a reading verb does not outvote the server's own word
        self.assertEqual(decided.decide("plain.add_item").action, "ask")
        self.assertEqual(decided.decide("plain.delete_item").action, "deny")
        self.assertEqual(decided.decide("fs.anything_new").action, "ask")

    def test_U6_gitignore_entries_are_added_once(self):
        self.assertEqual(gitignore_lines(""), [".codemode/", ".codemode-work/"])
        self.assertEqual(gitignore_lines("node_modules/\r\n.codemode/\r\n"), [".codemode-work/"])
        self.assertEqual(gitignore_lines(".codemode\n/.codemode-work/\n"), [])
        self.assertEqual(gitignore_lines("# .codemode/ is mentioned in a comment only\n"), [".codemode/", ".codemode-work/"])

    def test_U7_rules_that_match_no_tool(self):
        policy = policy_from_dict({
            "allow": ["fs.read_*", "fs.reed_file", "web.*", "*.list_*"],
            "ask": [{"tool": "fs.write_file", "args": {"path": "*.md"}}, {"tool": "fs.wirte_file", "args": {"path": "*"}}],
            "deny": ["*.delete_*", "fs.remove-all", "fs.format_disk"],
        })
        names = ["fs.read_file", "fs.write_file", "fs.remove_all", "fs.remove-all", "fs.list_dir"]
        dead = dead_rules(policy, names, unknown_namespaces=["web"])
        # fs.remove-all is the server's spelling of a tool that exists; the
        # rule for web cannot be judged while web is down; a rule for every
        # namespace ("*.delete_*") is an intent, not a misspelt name.
        self.assertEqual(dead, [("deny", "fs.format_disk"), ("ask", 'fs.wirte_file {"path": "*"}'), ("allow", "fs.reed_file")])
        # With nothing unknown, the rule for the missing namespace is dead too.
        self.assertEqual(dead_rules(policy, names, [])[-1], ("allow", "web.*"))
        self.assertEqual(len(dead_rules(policy, names, [])), 4)
        self.assertEqual(dead_rules(policy_from_dict({}), names, []), [])

    def test_U11_the_guide_carries_the_instructions_the_command_prints(self):
        import sync_docs

        self.assertEqual(sync_docs.current(), sync_docs.block(), "docs/ADOPTING.md is out of date: run python tests/sync_docs.py")
        cli, mcp = instructions("codemode --config x.json", "cli"), instructions("codemode", "mcp")
        self.assertIn("codemode --config x.json run --json -f", cli)
        self.assertNotIn("{cmd}", cli + mcp)
        self.assertNotIn("{inside}", cli + mcp)
        self.assertIn('"background": true', mcp)
        for text in (cli, mcp):
            self.assertIn("Never approve it yourself", text)
            self.assertLess(len(text), 7000)

    def test_U12_the_folders_a_project_keeps_out_of_version_control(self):
        from pathlib import Path

        root = Path(os.path.abspath("some-project"))
        outside = Path(os.path.abspath("another-place"))
        self.assertEqual(ignore_entries(root), [".codemode/", ".codemode-work/"])                    # nothing set: as it always was
        self.assertEqual(ignore_entries(root, root / ".codemode", ".codemode-work"), [".codemode/", ".codemode-work/"])
        self.assertEqual(ignore_entries(root, root / "tools" / "data", "tools/programs"), ["tools/data/", "tools/programs/"])
        self.assertEqual(ignore_entries(root, root / "tools" / ".." / "var" / "data", "tmp/../scratch"), ["var/data/", "scratch/"])
        self.assertEqual(ignore_entries(root, outside / "data", "scratch"), ["scratch/"])           # a folder that is not in the project needs no entry
        self.assertEqual(ignore_entries(root, outside / "data", str(outside / "programs")), [])
        self.assertEqual(ignore_entries(root, root / "x", "../programs"), ["x/"])                   # above the root is outside it
        self.assertEqual(ignore_entries(root, root / "one", "one"), ["one/"])                       # the same folder for both: one entry
        self.assertEqual(ignore_entries(root, root, "."), [])                                       # the root itself is never ignored
        self.assertEqual(gitignore_lines("tools/data\n", ["tools/data/", "tools/programs/"]), ["tools/programs/"])

    def test_U12_where_agents_are_told_to_write_programs(self):
        base = {"connectors": {"demo": {"type": "demo"}}}
        self.assertEqual(config_from_dict(base, "t", {}).work_dir, ".codemode-work")
        for written, read in (("build/agent", "build/agent"), ("build\\agent\\", "build/agent"), (" scratch/ ", "scratch")):
            self.assertEqual(config_from_dict(dict(base, work_dir=written), "t", {}).work_dir, read)
        for bad in ("", "   ", "/", 5, None, ["a"], "a\nb"):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict(dict(base, work_dir=bad), "t", {})
        usual = instructions("codemode", "cli")
        self.assertEqual(usual, instructions("codemode", "cli", ".codemode-work", ".codemode"))
        own = instructions("codemode", "cli", "build/agent/", "var/codemode")
        self.assertIn("-f build/agent/<name>.py", own)
        self.assertIn("`var/codemode/` folder", own)
        self.assertNotIn(".codemode-work", own)
        self.assertNotIn("{work}", own + usual)
        self.assertNotIn("{data}", own + usual + instructions("codemode", "mcp", "x", "var/codemode"))
        self.assertIn("`var/codemode/` folder", instructions("codemode", "mcp", "x", "var/codemode"))

    def test_U13_a_projects_own_text_for_its_agents(self):
        base = {"connectors": {"demo": {"type": "demo"}}}
        self.assertIsNone(config_from_dict(base, "t", {}).guidance)
        for good in ("Run the linter before a commit.", {"file": "docs/agents.md"}):
            self.assertEqual(config_from_dict(dict(base, guidance=good), "t", {}).guidance, good)
        for bad in ("", "   ", 5, True, ["a line"], {}, {"file": ""}, {"file": 5}, {"file": "a.md", "text": "both"}, {"text": "x"}):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict(dict(base, guidance=bad), "t", {})
        self.assertEqual(config_from_dict(base, "t", {}).limits["max_guidance_chars"], 4000)
        for surface in ("cli", "mcp"):
            usual = instructions("codemode", surface)
            for nothing in ("", "  \n "):
                self.assertEqual(instructions("codemode", surface, guidance=nothing), usual)             # no text: the block is as it was
            own = instructions("codemode", surface, guidance="\nRun the linter before a commit.\n\n")
            self.assertTrue(own.startswith(usual))
            self.assertEqual(own[len(usual):], "\n### In this project\n\nRun the linter before a commit.\n")  # last, under its own heading
            braces = instructions("codemode", surface, guidance='Pass {"dry_run": true} first; {cmd} is not a placeholder here.')
            self.assertIn('Pass {"dry_run": true} first; {cmd} is not a placeholder here.', braces)       # the text is not a template

    def test_P8_a_projects_helpers_in_its_instructions(self):
        usual = instructions("codemode", "cli")
        self.assertEqual(instructions("codemode", "cli", helpers=[]), usual)                              # no helpers: the block is as it was
        some = [("helpers.build.all(config='Release')", "Build every app."), ("helpers.build.one(app)", "")]
        own = instructions("codemode", "cli", helpers=some, guidance="Run the linter.")
        section = own[len(usual):]
        self.assertTrue(own.startswith(usual))
        self.assertIn("- `helpers.build.all(config='Release')`: Build every app.\n- `helpers.build.one(app)`\n", section)
        self.assertLess(section.index("This project's helpers"), section.index("In this project"))      # the project's own words stay last
        many = [("helpers.m.f%d()" % i, "") for i in range(45)]
        long = instructions("codemode", "mcp", helpers=many)
        self.assertEqual(long.count("- `helpers.m.f"), 30)
        self.assertIn("and 15 more", long)                                                              # cut, and says so
        self.assertIn('search(namespace="helpers")', long)


class SandboxHelpers(unittest.TestCase):
    """The helpers a program gets that need no host. The module is the file
    that is sent to the sandbox; importing it here runs nothing."""

    LOG = "alpha\r\nbeta ERROR one\r\ngamma\r\ndelta error two\r\nepsilon\r\n"

    def test_H3_grep(self):
        self.assertEqual(list(sandbox.grep(self.LOG, "ERROR")), ["beta ERROR one"])
        both = sandbox.grep(self.LOG, "error", ignore_case=True)
        self.assertEqual((list(both), both.total, both.more), (["beta ERROR one", "delta error two"], 2, 0))
        capped = sandbox.grep(self.LOG, "error", ignore_case=True, limit=1)
        self.assertEqual((list(capped), capped.total, capped.more), (["beta ERROR one"], 2, 1))
        none = sandbox.grep(self.LOG, "zzz")
        self.assertEqual((list(none), none.total, none.more), ([], 0, 0))
        zero = sandbox.grep(self.LOG, "error", ignore_case=True, limit=0)
        self.assertEqual((list(zero), zero.total, zero.more), ([], 2, 2))

    def test_H3_grep_context_does_not_repeat_lines(self):
        around = sandbox.grep(self.LOG, "error", ignore_case=True, context=1)
        self.assertEqual(list(around), ["alpha", "beta ERROR one", "gamma", "delta error two", "epsilon"])
        self.assertEqual(around.total, 2)
        self.assertEqual(list(sandbox.grep(self.LOG, "alpha", context=5)), self.LOG.splitlines())

    def test_H3_grep_inputs_that_are_not_one_string(self):
        self.assertEqual(list(sandbox.grep("", "x")), [])
        self.assertEqual(list(sandbox.grep(None, "x")), [])
        self.assertEqual(list(sandbox.grep(["a b", "c", 7], "b|7")), ["a b", "7"])
        self.assertEqual(list(sandbox.grep(self.LOG, "a", invert=True)), ["epsilon"])

    def test_H3_tail_and_head(self):
        self.assertEqual(sandbox.tail(self.LOG, 2), "delta error two\nepsilon")
        self.assertEqual(sandbox.head(self.LOG, 2), "alpha\nbeta ERROR one")
        self.assertEqual(sandbox.tail(self.LOG, 99), "\n".join(self.LOG.splitlines()))
        for text in ("", None, []):
            self.assertEqual((sandbox.tail(text), sandbox.head(text)), ("", ""))
        self.assertEqual((sandbox.tail(self.LOG, 0), sandbox.head(self.LOG, 0), sandbox.tail(self.LOG, -3)), ("", "", ""))
        self.assertEqual(sandbox.tail(["a", "b", "c"], 2), "b\nc")

    def test_H3_summarize(self):
        text = "\n".join(["start"] + ["step %d ok" % i for i in range(40)] + ["warning: slow", "ERROR: boom", "2 tests FAILED", "", "Timed out after 5s", "done"])
        out = sandbox.summarize(text)
        self.assertEqual(out["lines"], 46)  # 47 lines, one of them empty and not counted
        self.assertEqual(out["chars"], len(text))
        self.assertEqual(out["head"], ["start", "step 0 ok", "step 1 ok"])
        self.assertEqual(out["tail"][-1], "done")
        self.assertEqual(out["counts"], {"error": 1, "failure": 1, "warning": 1, "timeout": 1})
        self.assertEqual(out["matches"]["error"], ["ERROR: boom"])
        self.assertEqual(out["matches"]["timeout"], ["Timed out after 5s"])

    def test_H3_summarize_edges(self):
        empty = sandbox.summarize("")
        self.assertEqual((empty["lines"], empty["head"], empty["tail"], empty["matches"]), (0, [], [], {}))
        self.assertEqual(sandbox.summarize(None)["chars"], 0)
        short = sandbox.summarize("a\nb")
        self.assertEqual((short["head"], short["tail"]), (["a", "b"], []))  # nothing is shown twice
        wide = sandbox.summarize("x" * 5000, width=50)
        self.assertLess(len(wide["head"][0]), 90)
        self.assertIn("+4950 chars", wide["head"][0])
        custom = sandbox.summarize(["PASS a", "FAIL b", "PASS c"], patterns={"passed": "^PASS", "failed": "^FAIL"}, limit=1)
        self.assertEqual(custom["counts"], {"passed": 2, "failed": 1})
        self.assertEqual(custom["matches"], {"passed": ["PASS a"], "failed": ["FAIL b"]})
        self.assertEqual(sandbox.summarize("no trouble here")["matches"], {})

    def test_H4_shape(self):
        value = {"ok": True, "n": 3, "ratio": 0.5, "none": None, "out": "x" * 900, "rows": [{"id": 1, "tags": ["a"]}], "empty": []}
        self.assertEqual(sandbox.shape(value), {
            "ok": "bool", "n": "int", "ratio": "float", "none": "null", "out": "str[900]",
            "rows": {"list": 1, "of": {"id": "int", "tags": "list[1]"}}, "empty": "list[0]",   # depth 3 ends at tags
        })
        self.assertEqual(sandbox.shape(value, depth=4)["rows"]["of"]["tags"], {"list": 1, "of": "str[1]"})
        self.assertEqual(sandbox.shape({"a": {"b": {"c": {"d": 1}}}}, depth=2), {"a": {"b": "dict[1 keys]"}})
        self.assertEqual(sandbox.shape([[1, 2], [3]], depth=1), {"list": 2, "of": "list[2]"})
        wide = sandbox.shape({"k%d" % i: i for i in range(30)}, keys=3)
        self.assertEqual(wide, {"k0": "int", "k1": "int", "k2": "int", "...": "+27 keys"})
        self.assertEqual(sandbox.shape((1, 2)), {"list": 2, "of": "int"})
        self.assertEqual(sandbox.shape(object()), "object")

    def test_H4_host_and_sandbox_agree(self):
        samples = [None, True, 0, 1.5, "", "text", [], [1], [[1]], {}, {"a": []}, {"a": {"b": [{"c": None}]}},
                   {"k%d" % i: [i] for i in range(20)}, {"deep": {"er": {"and": {"deeper": {"still": 1}}}}}]
        for value in samples:
            for depth in (0, 1, 3):
                self.assertEqual(shape_of(value, depth=depth), sandbox.shape(value, depth=depth), (value, depth))

    def test_H5_what_counts_as_a_failed_run(self):
        failure = sandbox.ToolError("ToolTimeout", "too slow")
        self.assertEqual(sandbox._run_failed(failure, None), {"error": "ToolTimeout", "message": "too slow"})
        self.assertIsNone(sandbox._run_failed({"ok": True}, None))
        self.assertIsNone(sandbox._run_failed("text", None))
        self.assertIsNone(sandbox._run_failed({"ok": None}, None))        # only an explicit false
        self.assertEqual(sandbox._run_failed({"ok": False, "x": 1}, None), {"result": {"ok": False, "x": 1}})
        self.assertEqual(sandbox._run_failed(3, lambda v: v > 5), {"result": 3})
        self.assertIsNone(sandbox._run_failed({"ok": False}, lambda v: True))   # the caller's check wins
        raised = sandbox._run_failed("text", lambda v: v["exit"] == 0)
        self.assertIn("check_raised", raised)
        # A ToolError is a failure whatever the check says: it never saw a result.
        self.assertEqual(sandbox._run_failed(failure, lambda v: True)["error"], "ToolTimeout")

    def test_H8_snapshot_of_a_failed_program(self):
        import json as json_module
        api = {"tools": object(), "state": {}, "args": {}}
        space = dict(api, res={"a": [1, 2]}, big="x" * 500, small=1, _private=2, handle=object(), mod=json_module,
                     fn=lambda: 1, seen={3, 1, 2}, args={"rebound": True})
        kept, omitted = sandbox._snapshot(space, api, 10 ** 6)
        self.assertEqual(kept, {"res": {"a": [1, 2]}, "big": "x" * 500, "small": 1, "seen": [1, 2, 3], "args": {"rebound": True}})
        self.assertEqual(omitted, [])
        kept, omitted = sandbox._snapshot(space, api, 60)
        self.assertNotIn("big", kept)
        self.assertIn("small", kept)
        self.assertEqual(omitted, [{"name": "big", "chars": 502}])
        kept, omitted = sandbox._snapshot(space, api, 0)
        self.assertEqual(kept, {})
        self.assertEqual(len(omitted), 5)

    def test_H9_a_value_lost_in_a_trailing_block(self):
        import ast as ast_module
        # Since H19 the value of an if, with or try branch is the result; what is lost is in a loop or a finally.
        lost = ["for i in range(3):\n    i", "while x:\n    x", "for i in y:\n    pass\nelse:\n    i",
                "try:\n    pass\nfinally:\n    res", "try:\n    a\nexcept Exception:\n    pass\nelse:\n    print(1)",
                "if x:\n    for i in y:\n        i", "with h:\n    if x:\n        while y:\n            y"]
        fine = ["", "x = 1", "x = 1\nx", "if x:\n    print(x)", "for i in y:\n    tools.a.b(i=i)", "if x:\n    y = 1", "def f():\n    1",
                "x = 1\nif x:\n    {'a': 1}", "try:\n    pass\nexcept Exception:\n    res", "if x:\n    pass\nelse:\n    x + 1",
                "with open(f) as h:\n    data"]
        for source in lost:
            self.assertTrue(sandbox._lost_value(ast_module.parse(source)), source)
        for source in fine:
            self.assertFalse(sandbox._lost_value(ast_module.parse(source)), source)

    def test_H10_hints_for_text_a_shell_changed(self):
        cases = [("x = 'line one\nline two'", "shell"), ("p = 'C:\\Users\\name'", "raw string"), ("return 5", "expression"),
                 ("await f()", "synchronous")]
        for source, needle in cases:
            try:
                compile(source, "<code>", "exec")
            except SyntaxError as exc:
                self.assertIn(needle, sandbox._describe_error(exc).get("hint", ""), source)
            else:
                self.fail("expected a SyntaxError for %r" % source)
        for exc in (KeyError("output"), IndexError("list index out of range"), TypeError("string indices must be integers, not 'str'"),
                    AttributeError("'NoneType' object has no attribute 'get'")):
            self.assertIn("shape(", sandbox._describe_error(exc).get("hint", ""), repr(exc))
        self.assertNotIn("hint", sandbox._describe_error(ZeroDivisionError("division by zero")))
        uncaught = sandbox._describe_error(sandbox.ToolError("PolicyDenied", "no", "Tell the user."))
        self.assertEqual(uncaught["type"], "PolicyDenied")
        self.assertTrue(uncaught["hint"].startswith("Tell the user."))
        self.assertIn("on_error", uncaught["hint"])

    def test_H14_the_one_option_of_parallel_under_both_names(self):
        # With no calls nothing is sent anywhere: only the options are judged.
        for options in ({}, {"on_error": "raise"}, {"on_error": "return"}, {"return_errors": True}, {"return_errors": False},
                        {"on_error": "return", "return_errors": True}, {"on_error": "return", "return_errors": False},
                        {"on_error": "raise", "return_errors": False}, {"on_error": None, "return_errors": True}):
            self.assertEqual(sandbox.parallel([], **options), [], options)
        for options in ({"on_error": "retrun"}, {"on_error": ""}, {"on_error": True}, {"on_error": "RETURN"},
                        {"on_error": "raise", "return_errors": True}):
            with self.assertRaises(ValueError, msg=repr(options)):
                sandbox.parallel([], **options)

    def test_H15_what_a_missing_file_says(self):
        def hint(name):
            try:
                raise FileNotFoundError(2, "No such file or directory", name)
            except FileNotFoundError as exc:
                return sandbox._describe_error(exc).get("hint", "")

        for relative, shown in (("modules/x.txt", "modules/x.txt"), ("./modules/x.txt", "modules/x.txt"), ("x.txt", "x.txt"),
                                ("modules\\x.txt", "modules/x.txt"), ("../x.txt", "../x.txt")):
            self.assertIn("open(project_root + '/%s')" % shown, hint(relative), relative)
            self.assertIn("empty folder", hint(relative))
        absolute = os.path.abspath("somewhere") + os.sep + "x.txt"
        for other in (absolute, None, "", 7, b"modules/x.txt", "<string>"):
            self.assertEqual(hint(other), "", repr(other))                # not a relative path of the program: nothing to add
        self.assertNotIn("hint", sandbox._describe_error(PermissionError(13, "Permission denied", "x.txt")))

    def test_H17_a_number_from_arg_remembers_its_text(self):
        def fresh():
            sandbox._arg_notes[:] = []
            sandbox._arg_warned.clear()

        # text as typed: the value --arg reads (json.loads)
        cases = [("1", 1), ("0", 0), ("40", 40), ("-0", 0), (" 7", 7), ("1.10", 1.1), ("1e3", 1000.0), ("2.0", 2.0)]
        for text, number in cases:
            fresh()
            value = sandbox._program_args({"n": json.loads(text)}, {"n": text})["n"]
            kind = sandbox.ArgInt if isinstance(number, int) else sandbox.ArgFloat
            self.assertIs(type(value), kind, text)
            # A number in every numeric use: a program written for typed values is unchanged.
            self.assertTrue(value + 1 == number + 1 and value * 2 == number * 2 and value - 1 < number, text)
            self.assertTrue(value < number + 1 and value >= number and -value == -number, text)
            self.assertEqual(hash(value), hash(number), text)
            self.assertIn(value, {number, "other"})
            self.assertEqual({number: "found"}.get(value), "found", text)
            self.assertEqual({value: "found"}.get(number), "found", text)
            self.assertEqual(bool(value), bool(number), text)
            self.assertTrue(value == number and number == value and not (value != number), text)
            self.assertEqual(repr(value), repr(number), text)
            if isinstance(number, int):
                self.assertEqual(len(range(value)), max(0, int(number)), text)
                self.assertEqual("abcdef"[:value], "abcdef"[:int(number)], text)
            # As JSON it leaves as the number.
            self.assertEqual(json.dumps(sandbox._plain([value, {"k": value}, (value,)])), json.dumps([number, {"k": number}, [number]]), text)
            self.assertIs(type(sandbox._jsonable(value, "x")), type(number), text)
            self.assertEqual(sandbox._encode_result({"v": value}), ({"v": number}, False), text)
            # Printing gives the text as typed, without a warning.
            self.assertTrue(str(value) == text and format(value, "") == text and "%s" % (value,) == text and "{}".format(value) == text, text)
            self.assertEqual(sandbox._arg_notes, [], text)
            self.assertEqual(format(value, ".1f"), format(number, ".1f"), text)   # a format spec is the number's
            # The text side: a program written for text does not go wrong silently.
            self.assertTrue(value == text and text == value and not (value != text) and value in (text, "zzz"), text)
            self.assertFalse(value == text + "x", text)
            self.assertEqual(len(sandbox._arg_notes), 1, text)
            note = sandbox._arg_notes[0]
            for part in ("args['n']", "--arg n=%s" % text, "--arg-text n=%s" % text, "compared"):
                self.assertIn(part, note, text)
            self.assertEqual((len(value), value[0], value[-1:], list(value), text[0] in value), (len(text), text[0], text[-1:], list(text), True), text)
            self.assertEqual(("<" + value, value + ">"), ("<" + text, text + ">"), text)
            self.assertEqual((value.strip(), value.startswith(text[:1]), value.zfill(6), value.upper(), value.split("."), value.isdigit()),
                             (text.strip(), True, text.zfill(6), text.upper(), text.split("."), text.isdigit()), text)
            self.assertEqual(len(sandbox._arg_notes), 1, text)   # once per name
            with self.assertRaises(AttributeError):
                value.no_such_attribute
        # Each use of the text side warns on its own, the first time.
        for use in (lambda v: v == "5", lambda v: len(v), lambda v: v[0], lambda v: list(v), lambda v: "5" in v, lambda v: v + "x",
                    lambda v: "x" + v, lambda v: v.strip()):
            fresh()
            use(sandbox.ArgInt(5, "5", "n"))
            self.assertEqual(len(sandbox._arg_notes), 1)
        for use in (lambda v: v == "6", lambda v: v != 5, lambda v: str(v), lambda v: "%s" % v, lambda v: v + 1, lambda v: repr(v)):
            fresh()
            use(sandbox.ArgInt(5, "5", "n"))
            self.assertEqual(sandbox._arg_notes, [])
        # true, false and null stay the real values (a bool cannot be subclassed), with a note every run.
        for text, real, said in (("true", True, "the boolean True"), ("false", False, "the boolean False"), ("null", None, "nothing (None)")):
            fresh()
            value = sandbox._program_args({"f": json.loads(text)}, {"f": text})["f"]
            self.assertIs(value, real, text)
            self.assertEqual(len(sandbox._arg_notes), 1, text)
            note = sandbox._arg_notes[0]
            for part in ("args['f']", "--arg f=%s" % text, said, "args['f'] == %r" % text, "not true", "--arg-text f=%s" % text,
                         "--arg-json f=%s" % text):
                self.assertIn(part, note, text)
            fresh()
            self.assertIs(sandbox._program_args({"f": real}, None)["f"], real, text)   # --arg-json, --args-json: no note
            self.assertEqual(sandbox._arg_notes, [], text)
        # Lists, objects and text stay what they are; an execution from before the field has none.
        fresh()
        given = sandbox._program_args({"l": [1], "o": {"a": 1}, "z": None, "s": "x", "n": 3}, {"l": "[1]", "s": "x", "n": "3"})
        self.assertEqual([type(given[k]).__name__ for k in ("l", "o", "z", "s", "n")], ["list", "dict", "NoneType", "str", "ArgInt"])
        self.assertEqual(sandbox._arg_notes, [])
        for old in (None, ["n"], {}):
            self.assertIs(type(sandbox._program_args({"n": 3}, old)["n"]), int, repr(old))
        # json.loads on a value already read: a hint, only for that message and only with such a value.
        message = "the JSON object must be str, bytes or bytearray, not %s"
        sandbox._given_args.clear()
        try:
            self.assertNotIn("hint", sandbox._describe_error(TypeError(message % "list")))
            sandbox._given_args.update({"l": [1, 2], "n": sandbox.ArgInt(3, "3", "n"), "s": "x"})
            for kind, name in (("list", "l"), ("ArgInt", "n")):
                hint = sandbox._describe_error(TypeError(message % kind)).get("hint", "")
                self.assertIn("args[%r] is already read" % name, hint)
                self.assertIn("--arg-text %s=" % name, hint)
            self.assertNotIn("hint", sandbox._describe_error(TypeError(message % "dict")))
            self.assertNotIn("hint", sandbox._describe_error(TypeError("unsupported operand type(s) for +: 'int' and 'str'")))
        finally:
            sandbox._given_args.clear()
            fresh()

    def test_H18_H19_return_and_the_value_of_a_trailing_block(self):
        cases = [
            ("return 5", 5),
            ("return", None),
            ("x = 2\nreturn x * 3\nx", 6),
            ("for i in range(10):\n    if i == 3:\n        return i\n'never'", 3),
            ("for i in range(2):\n    if i == 9:\n        return i", None),
            ("while True:\n    return 'w'", "w"),
            ("try:\n    return 1\nfinally:\n    ran.append('finally')", 1),
            ("try:\n    return 1\nexcept Exception:\n    'caught'", 1),
            ("try:\n    return 5\nexcept:\n    return None", 5),
            ("try:\n    return 6\nexcept BaseException:\n    'caught'", 6),
            ("try:\n    try:\n        return 7\n    except:\n        'inner'\nexcept BaseException as error:\n    repr(error)", 7),
            ("try:\n    1 / 0\nexcept:\n    return 'from the handler'", "from the handler"),
            ("with ctx():\n    return 'inside'", "inside"),
            ("def f():\n    return 'f'\nclass C:\n    def m(self):\n        return 'm'\nreturn [f(), C().m(), (lambda: 'l')()]", ["f", "m", "l"]),
            ("x = 1\nif x:\n    {'a': 1}", {"a": 1}),
            ("x = 0\nif x:\n    'yes'\nelse:\n    'no'", "no"),
            ("x = 0\nif x:\n    'yes'\nelif x == 0:\n    'zero'\nelse:\n    'no'", "zero"),
            ("x = 0\nif x:\n    'yes'", None),
            ("x = 1\nif x:\n    y = 'set'", None),
            ("if True:\n    if False:\n        1\n    else:\n        with ctx():\n            'deep'", "deep"),
            ("with ctx():\n    'w'", "w"),
            ("try:\n    'body'\nexcept Exception:\n    'handler'", "body"),
            ("try:\n    1 / 0\nexcept ZeroDivisionError:\n    'handler'", "handler"),
            ("try:\n    'body'\nexcept Exception:\n    'handler'\nelse:\n    'else'", "else"),
            ("try:\n    'body'\nexcept Exception:\n    pass\nelse:\n    z = 1", None),
            ("try:\n    'body'\nfinally:\n    ran.append('finally')", "body"),
            ("for i in range(2):\n    i", None),
            ("x = 3\nx", 3),
        ]

        class Ctx(object):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                ran.append("exit")
                return False

        for source, expected in cases:
            ran = []
            space = {"ran": ran, "ctx": Ctx}
            self.assertEqual(sandbox._exec_block(source, space, "<code>"), expected, source)
            if "finally" in source:
                self.assertEqual(ran, ["finally"], source)
            if "ctx()" in source:
                self.assertIn("exit", ran, source)
            kept, _ = sandbox._snapshot(space, {}, 10 ** 6)
            self.assertFalse([name for name in kept if "codemode" in name], source)   # the private names are not variables
            found = sandbox._check(source)   # run --check accepts it
            self.assertEqual(found["endsWithExpression"], source != "for i in range(2):\n    i", source)
            lost = source == "for i in range(2):\n    i" or (source.startswith("try:\n    'body'\nexcept") and "else:" in source)
            self.assertEqual(found["lostValue"], lost, source)   # the try body's value, where the else's is the result
        # A return is not an Exception: except Exception does not stop it.
        space = {}
        self.assertEqual(sandbox._exec_block("try:\n    return 'out'\nexcept Exception:\n    pass\n'after'", space, "<code>"), "out")
        # A return in a class body is still Python's error, with a hint that is true there.
        for source in ("class C:\n    return 1", "class C:\n    x = 1\n    return"):
            with self.assertRaises(SyntaxError) as caught:
                sandbox._exec_block(source, {}, "<code>")
            self.assertIn("class body", sandbox._describe_error(caught.exception).get("hint", ""), source)
            with self.assertRaises(SyntaxError):
                sandbox._check(source)


class TextDecoding(unittest.TestCase):
    def test_E3_byte_order_marks_pick_the_encoding(self):
        text = '{"k": "héllo 日本"}'
        for data in (text.encode("utf-8"), b"\xef\xbb\xbf" + text.encode("utf-8"), text.encode("utf-16"),
                     b"\xff\xfe" + text.encode("utf-16-le"), b"\xfe\xff" + text.encode("utf-16-be"), text.encode("utf-32")):
            self.assertEqual(decode_text(data), text, data[:4])
        self.assertEqual(decode_text(b""), "")

    def test_E3_line_ends_are_normalized(self):
        self.assertEqual(decode_text(b"a = 1\r\nb = 2\rc = 3\n"), "a = 1\nb = 2\nc = 3\n")
        self.assertEqual(decode_text("x\r\ny".encode("utf-16")), "x\ny")

    def test_E3_bytes_that_are_not_text_raise_a_value_error(self):
        # ValueError is what the config loader turns into "not readable JSON".
        for data in (b"\xff\xfe\x00", b"\x80abc", b"\xef\xbb\xbf\xff"):
            with self.assertRaises(ValueError, msg=repr(data)):
                decode_text(data)


class CommandHints(unittest.TestCase):
    def setUp(self):
        self.saved = (os.environ.get(launcher.COMMAND_VARIABLE), list(launcher._GLOBAL))

    def tearDown(self):
        os.environ.pop(launcher.COMMAND_VARIABLE, None)
        if self.saved[0] is not None:
            os.environ[launcher.COMMAND_VARIABLE] = self.saved[0]
        launcher._GLOBAL[:] = self.saved[1]

    def hint(self, value, options=()):
        if value is None:
            os.environ.pop(launcher.COMMAND_VARIABLE, None)
        else:
            os.environ[launcher.COMMAND_VARIABLE] = value
        launcher._GLOBAL[:] = list(options)
        return launcher.command("approve", "ex_1"), launcher.program_name()

    def test_E8_the_projects_own_command_in_hints(self):
        options = ["--config", "/p/codemode.json", "--home", "/p/a folder"]
        shown = '--config /p/codemode.json --home "/p/a folder"'
        self.assertEqual(self.hint("mytool code"), ("mytool code approve ex_1", "mytool code"))
        self.assertEqual(self.hint("mytool code", options)[0], "mytool code approve ex_1")              # no place for them: nothing is added
        self.assertEqual(self.hint("run-it {options}", options), ("run-it %s approve ex_1" % shown, "run-it"))
        self.assertEqual(self.hint("run-it {options} --", options)[0], "run-it %s -- approve ex_1" % shown)
        self.assertEqual(self.hint("run-it {options} --")[0], "run-it -- approve ex_1")                 # none were given: no gap is left
        self.assertEqual(self.hint('  "C:/Program Files/t/tool.exe"   code  ')[0], '"C:/Program Files/t/tool.exe" code approve ex_1')
        for unset in (None, "", "   ", "\t\n"):
            command, name = self.hint(unset, options)
            self.assertTrue(command.endswith(" %s approve ex_1" % shown), repr(unset))                  # as it always was
            self.assertNotIn("{options}", command + name)

    def test_U14_a_command_that_finds_the_config_by_itself(self):
        for value, itself in ((None, False), ("", False), ("   ", False), ("mytool code", True), ('"C:/Program Files/t/tool.exe" code', True),
                              ("runner codemode {options}", False), ("runner {options} --", False), ("runner{options}", False)):
            self.hint(value)
            self.assertEqual(launcher.chooses_config_itself(), itself, repr(value))

    def test_H16_one_line_of_a_description_and_the_whole_of_it(self):
        long = "First sentence.\n\nSecond paragraph, with    spaces.\n" + "word " * 2000
        self.assertEqual(summary_of("Short.\nSecond line."), "Short. Second line.")
        self.assertEqual(len(summary_of(long)), 160)
        self.assertTrue(summary_of(long).endswith("..."))
        self.assertEqual(whole_of("Short.\nSecond line."), "Short.\nSecond line.")           # as written: the line breaks stay
        self.assertEqual(whole_of("x" * 4000), "x" * 4000)                                  # at the limit: untouched
        cut = whole_of(long)
        self.assertTrue(cut.startswith(long[:4000]))
        self.assertTrue(cut.endswith("[... %d more chars of description not shown ...]" % (len(long) - 4000)))
        for nothing in (None, ""):
            self.assertEqual((summary_of(nothing), whole_of(nothing)), ("", ""))

    def test_E8_U3_the_runtimes_own_server_under_the_projects_command(self):
        def left_out(raw):
            connectors, _, notes = connectors_from_servers({"cm": raw})
            return connectors == {} and "own MCP server" in " ".join(notes)

        wrapped = {"command": "mytool", "args": ["code", "serve"]}
        self.hint(None)
        self.assertFalse(left_out(wrapped))                                       # nothing says that mytool is this runtime
        self.hint("mytool code")
        for raw in (wrapped, {"command": "C:\\Tools\\MyTool.exe", "args": ["code", "serve"]}, {"command": "/opt/bin/mytool", "args": ["code", "serve", "--x"]}):
            self.assertTrue(left_out(raw), raw)                                   # wherever it is installed, whatever its extension
        for raw in ({"command": "mytool", "args": ["serve"]}, {"command": "mytool", "args": ["code", "list"]},
                    {"command": "othertool", "args": ["code", "serve"]}, {"command": "mytool-helper", "args": ["code", "serve"]}):
            self.assertFalse(left_out(raw), raw)                                  # another command, or not the server
        self.hint('"C:/Program Files/t/tool.exe" {options} code')
        self.assertTrue(left_out({"command": "C:/Program Files/t/tool.exe", "args": ["code", "serve"]}))
        self.hint("mytool code")
        self.assertTrue(left_out({"command": "codemode", "args": ["serve"]}))     # its own name is still recognised


class ExecutionIdFromReference(unittest.TestCase):
    def test_E9_a_log_file_name_or_path_is_its_id(self):
        from codemode_runtime.records import id_from_ref

        for given, expected in (
            ("ex_20260101T000000000000_1", "ex_20260101T000000000000_1"),             # an id stays as it is
            ("ex_2026", "ex_2026"),                                                   # so does a prefix
            ("last", "last"),
            ("ex_2026.jsonl", "ex_2026"),
            (".codemode/executions/ex_2026.jsonl", "ex_2026"),
            (".codemode\\executions\\ex_2026.jsonl", "ex_2026"),
            ("C:\\data\\.codemode\\executions\\ex_2026.jsonl", "ex_2026"),
            ("/home/me/proj/.codemode/executions/ex_2026.jsonl", "ex_2026"),
            ("  ex_2026.jsonl\n", "ex_2026"),
            ("other.jsonl", "other.jsonl"),                                           # not an execution log: unchanged, so the error names what was given
            ("ex_2026.lock", "ex_2026.lock"),
            ("executions/", "executions/"),
        ):
            self.assertEqual(id_from_ref(given), expected, given)


class CopiesAndSerialTools(unittest.TestCase):
    """M20, M21, M22: "processes" and "serial" on a connector."""

    STDIO = {"type": "mcp-stdio", "command": ["server"]}

    def load(self, **extra):
        return config_from_dict({"connectors": {"x": dict(self.STDIO, **extra)}}, "t", {})

    def test_M22_which_copy_takes_a_call(self):
        from codemode_runtime.connectors.stdio_pool import pick_copy

        cases = [
            ([], 3, 0),                     # nothing made yet: the first copy
            ([False], 3, 0),                # an idle copy is used before a new one is made
            ([True], 3, 1),                 # every copy busy: a new one
            ([True, False, True], 3, 1),    # the first idle one, in order
            ([False, False], 3, 0),
            ([True, True], 2, None),        # N busy: wait
            ([True, True, True], 3, None),
            ([True], 1, None),
        ]
        for busy, limit, expected in cases:
            self.assertEqual(pick_copy(busy, limit), expected, (busy, limit))
        # A copy whose last call timed out may still be at work on it.
        late = [
            ([False], [True], 2, 1),                              # a new copy before the one that timed out
            ([False], [True], 1, 0),                              # no new one allowed: the one that timed out
            ([False, False], [True, False], 2, 1),                # another idle copy before it
            ([False, True], [True, False], 2, 0),                 # nothing else: it
            ([True, False], [False, True], 3, 2),
            ([False, False], [True, True], 2, 0),                 # both timed out: the first, in order
            ([True, True], [True, True], 2, None),                # all busy: wait
            ([False, False], [False, False], 2, 0),               # trusted again: order as before
            ([False, False], [], 2, 0),                           # nothing known: as before
        ]
        for busy, timed_out, limit, expected in late:
            self.assertEqual(pick_copy(busy, limit, timed_out), expected, (busy, timed_out, limit))

    def test_M22_how_many_calls_run_at_once(self):
        from codemode_runtime.config import concurrency_limit

        cases = [
            ({}, None),
            ({"processes": 1}, None),                         # one copy multiplexes as it always did
            ({"processes": 3}, 3),
            ({"max_concurrency": 2}, 2),
            ({"max_concurrency": 2, "processes": 4}, 2),      # the smaller of the two
            ({"max_concurrency": 5, "processes": 3}, 3),
            ({"max_concurrency": 1, "processes": 1}, 1),
        ]
        for spec, expected in cases:
            self.assertEqual(concurrency_limit(spec), expected, spec)

    def test_M22_which_tools_serial_names(self):
        from codemode_runtime.catalog import is_serial

        cases = [
            (["run_build"], "run_build", "run_build", True),
            (["run_tests*"], "run_tests_unit", "run-tests-unit", True),
            (["run-tests*"], "run_tests_unit", "run-tests-unit", True),   # the server's own spelling
            (["run_tests*"], "run_test", "run-test", False),
            ([], "run_build", "run_build", False),
            (["*"], "anything", "any.thing", True),
            (["Run_build"], "run_build", "run_build", False),             # case counts, as everywhere in tool names
            (["read", "build_*"], "build_x", "build.x", True),
        ]
        for patterns, name, original, expected in cases:
            self.assertEqual(is_serial(patterns, name, original), expected, (patterns, name, original))

    def test_M20_M21_settings_are_checked_at_load(self):
        self.assertEqual(self.load(processes=2, serial=["run_build", "run_tests*"]).connectors["x"]["processes"], 2)
        self.load(processes=1)
        self.load(processes=8)
        self.load(serial=[])
        config_from_dict({"connectors": {"d": {"type": "demo", "serial": ["write_*"]}}}, "t", {})  # serial: every type
        for extra in ({"processes": 0}, {"processes": 9}, {"processes": 1.5}, {"processes": True}, {"processes": "2"},
                      {"serial": "run_build"}, {"serial": [""]}, {"serial": [3]}, {"serial": None}, {"serial": ["ok", None]}):
            with self.assertRaises(ConfigError, msg=repr(extra)):
                self.load(**extra)
        with self.assertRaises(ConfigError):  # copies of a server are for a local process only
            config_from_dict({"connectors": {"h": {"type": "mcp-http", "url": "http://localhost/mcp", "processes": 2}}}, "t", {})
        try:
            self.load(processes=20)
        except ConfigError as error:
            self.assertIn("1 to 8", error.message)
            self.assertIn("memory", error.hint)


class SpeedAndTokenEfficiencyPure(unittest.TestCase):
    def test_camel_case_and_param_token_search(self):
        from codemode_runtime.catalog import _param_tokens, _tokens, Catalog
        from codemode_runtime.connectors import Connector
        from codemode_runtime.policy import Policy

        self.assertEqual(_tokens("listOpenIssues"), ["list", "open", "issues"])
        self.assertEqual(_tokens("getHTTPResponseCode"), ["get", "http", "response", "code"])
        schema = {"type": "object", "properties": {"assigneeId": {"type": "string"}, "milestoneName": {"type": "string"}}}
        self.assertIn("assignee", _param_tokens(schema))
        self.assertIn("milestone", _param_tokens(schema))

        class _Stub(Connector):
            def list_tools(self):
                return [
                    {"name": "listOpenIssues", "description": "Fetch backlog items", "inputSchema": schema},
                    {"name": "pingHealth", "description": "Health check", "inputSchema": {"type": "object", "properties": {}}},
                ]

            def call(self, tool, args, ctx):
                return None

        cat = Catalog({"api": _Stub()}, Policy(default="allow"), lambda: [])
        hits = cat.search("open issues")
        self.assertEqual([h["path"] for h in hits], ["api.listOpenIssues"])
        param_hits = cat.search("milestone")
        self.assertEqual([h["path"] for h in param_hits], ["api.listOpenIssues"])

    def test_validate_args_mismatch_and_suggestions(self):
        from codemode_runtime.schema_sig import validate_args

        schema = {
            "type": "object",
            "required": ["id", "count"],
            "additionalProperties": False,
            "properties": {
                "id": {"type": "string"},
                "count": {"type": "integer"},
                "flag": {"type": "boolean"},
            },
        }
        self.assertIsNone(validate_args({"id": "abc", "count": 3, "flag": True}, schema))
        msg = validate_args({"id": "abc", "cont": "3", "count": True}, schema)
        assert msg is not None
        self.assertIn("unexpected arg(s)", msg)
        self.assertIn("'cont'", msg)
        self.assertIn("count expected integer, got bool", msg)
        missing_msg = validate_args({}, schema)
        assert missing_msg is not None
        self.assertIn("missing required: id, count", missing_msg)

    def test_structure_aware_budget_result(self):
        items = [{"id": i, "text": "row-%03d" % i} for i in range(40)]
        shown, truncated, total = budget_result(items, 140)
        self.assertTrue(truncated)
        self.assertGreater(total, 140)
        self.assertIsInstance(shown, str)
        self.assertIn("of 40 items shown", shown)
        self.assertTrue(shown.startswith('[{"id": 0'))

        big_dict = {"small": 1, "huge": "x" * 500, "other": 2}
        shown_d, trunc_d, _ = budget_result(big_dict, 150)
        self.assertTrue(trunc_d)
        self.assertIn('"$shape": "str[500]"', shown_d)
        self.assertIn("keys shown", shown_d)

    def test_sandbox_helpers_pick_table_diff(self):
        from codemode_runtime.sandbox_runner import diff, pick, table

        rows = [{"id": 1, "name": "a", "secret": "x"}, {"id": 2, "name": "b", "secret": "y"}]
        self.assertEqual(pick(rows, ["id", "name"]), [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
        self.assertEqual(pick({"a": 1, "b": 2}, "b"), {"b": 2})

        compact = table(rows, cols=["id", "name"])
        self.assertEqual(compact, {"cols": ["id", "name"], "rows": [[1, "a"], [2, "b"]]})
        self.assertEqual(table(rows, cols=["id", "name"], format="tsv"), "id\tname\n1\ta\n2\tb")
        self.assertIn("| id | name |", table(rows, cols=["id", "name"], format="markdown"))

        d = diff({"a": 1, "b": [1, 2]}, {"a": 1, "b": [1, 3], "c": 4})
        self.assertEqual(d.total, 2)
        self.assertEqual(d[0], {"path": "b.1", "before": 2, "after": 3})
        self.assertEqual(d[1], {"path": "c", "added": 4})
        txt_diff = diff("line1\nline2", "line1\nline3")
        self.assertGreater(txt_diff.total, 0)
        self.assertTrue(any("+line3" in line for line in txt_diff))

    def test_execution_view_apply_equivalence(self):
        from codemode_runtime.records import ExecutionView

        entries = [
            {"type": "start", "id": "ex_1", "session": "default", "agent": "a", "ts": "2026-01-01T00:00:00Z"},
            {"type": "pass_start", "pass": 1, "pid": 123, "ts": "2026-01-01T00:00:00Z"},
            {"type": "call", "seq": 1, "kind": "tool", "name": "demo.list_notes", "state": "pending", "ts": "2026-01-01T00:00:01Z"},
            {"type": "pass_end", "pass": 1, "status": "paused", "ts": "2026-01-01T00:00:01Z"},
            {"type": "approval", "seqs": [1], "by": "human", "standing": ["demo.list_notes"], "ts": "2026-01-01T00:00:02Z"},
            {"type": "pass_start", "pass": 2, "pid": 123, "ts": "2026-01-01T00:00:03Z"},
            {"type": "call", "seq": 1, "kind": "tool", "name": "demo.list_notes", "state": "applied", "result": [], "ts": "2026-01-01T00:00:03Z"},
            {"type": "pass_end", "pass": 2, "status": "completed", "ts": "2026-01-01T00:00:04Z"},
            {"type": "end", "status": "completed", "result": 0, "ts": "2026-01-01T00:00:04Z"},
        ]
        batch = ExecutionView(entries)
        inc = ExecutionView([])
        for entry in entries:
            inc.apply(entry)
        self.assertEqual(inc.status, batch.status)
        self.assertEqual(inc.passes, batch.passes)
        self.assertEqual(inc.paused_at, batch.paused_at)
        self.assertEqual(inc.approved, batch.approved)
        self.assertEqual(inc.calls, batch.calls)
        self.assertEqual(inc.summary(), batch.summary())

    def test_http_pool_reuses_connections_and_blocks_redirects(self):
        import http.server
        import threading
        import urllib.error
        from codemode_runtime.connectors.http_pool import HttpConnectionPool

        connections = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                connections.append(self.connection.fileno())
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://evil.example/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        pool = HttpConnectionPool()
        try:
            url = "http://127.0.0.1:%d/ok" % server.server_address[1]
            for _ in range(3):
                with pool.open("GET", url, {}, None, 5.0) as resp:
                    self.assertEqual(resp.read(), b'{"ok":true}')
            # All 3 sequential requests reused the exact same keep-alive socket on the server.
            self.assertEqual(len(set(connections)), 1)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                pool.open("GET", "http://127.0.0.1:%d/redirect" % server.server_address[1], {}, None, 5.0, error_threshold=300)
            self.assertEqual(caught.exception.code, 302)
        finally:
            pool.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
