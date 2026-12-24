import concurrent.futures
import contextvars
import importlib.util
import inspect
import itertools
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).parent
REAL_HERMES = importlib.util.find_spec("hermes_constants") is not None


def stand_in(name, **attributes):
    module = types.ModuleType(name)
    vars(module).update(attributes)
    return module


def stand_in_mutation_targets(tool_name, args):
    if tool_name == "patch" and args.get("mode") == "patch":
        return [
            line.split(": ", 1)[1].strip()
            for line in args["patch"].splitlines()
            if re.match(r"\*\*\* (?:Update|Add|Delete) File: ", line)
        ]
    return [args["path"]] if args.get("path") else []


def operations_schema(*text_fields):
    fields = {name: {"type": "string"} for name in text_fields}
    fields["action"] = {"type": "string", "enum": ["patch"]}
    items = {"type": "object", "properties": fields}
    return {
        "parameters": {"properties": {"operations": {"type": "array", "items": items}}}
    }


def operation_text_fields(schema):
    """Free-text fields Hermes advertises for one entry of `operations`."""
    items = schema["parameters"]["properties"]["operations"]["items"]
    return {
        name
        for shape in items.get("anyOf", [items])
        for name, field in shape["properties"].items()
        if field.get("type") == "string" and "enum" not in field
    }


def install_hermes_stand_ins():
    """Provide the few Hermes names the tests use when Hermes is not installed.

    CI installs a released Hermes, so there the same tests run against the real modules.
    """
    home_override = contextvars.ContextVar("home_override", default=None)
    write_origin = contextvars.ContextVar("write_origin", default="foreground")
    session_cwds = {}

    def get_hermes_home():
        return Path(
            home_override.get()
            or os.environ.get("HERMES_HOME")
            or Path.home() / ".hermes"
        )

    def resolve_path_for_task(path, task_id="default"):
        base = session_cwds.get(task_id, os.getcwd())
        return (Path(base) / Path(path).expanduser()).resolve()

    for module in (
        stand_in("agent", __path__=[]),
        stand_in("tools", __path__=[]),
        stand_in(
            "hermes_constants",
            get_hermes_home=get_hermes_home,
            set_hermes_home_override=home_override.set,
            reset_hermes_home_override=home_override.reset,
        ),
        stand_in(
            "agent.tool_dispatch_helpers",
            _extract_file_mutation_targets=stand_in_mutation_targets,
        ),
        stand_in("tools.file_tools", _resolve_path_for_task=resolve_path_for_task),
        stand_in(
            "tools.skill_provenance",
            get_current_write_origin=write_origin.get,
            set_current_write_origin=write_origin.set,
            reset_current_write_origin=write_origin.reset,
        ),
        stand_in(
            "tools.skill_manager_tool",
            SKILL_MANAGE_SCHEMA=operations_schema(
                "name",
                "content",
                "category",
                "old_string",
                "new_string",
                "file_path",
                "file_content",
            ),
        ),
        stand_in(
            "tools.memory_tool",
            MEMORY_SCHEMA=operations_schema("content", "new_text", "old_text"),
        ),
        stand_in(
            "tools.terminal_tool",
            record_session_cwd=session_cwds.__setitem__,
            clear_session_cwd=lambda task_id: session_cwds.pop(task_id, None),
        ),
    ):
        sys.modules[module.__name__] = module


if not REAL_HERMES:
    install_hermes_stand_ins()


def load_plugin():
    for name in tuple(sys.modules):
        if name == "hermes_learn_policy" or name.startswith("hermes_learn_policy."):
            sys.modules.pop(name)
    spec = importlib.util.spec_from_file_location(
        "hermes_learn_policy",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def start_review(plugin, turn_id):
    ids = {"session_id": f"session-{turn_id}", "turn_id": turn_id}
    gate = sys.modules["hermes_learn_policy.gate"]
    with patch.object(gate, "current_write_origin", return_value="background_review"):
        plugin.pre_llm_call(platform="telegram", **ids)
    return ids


def reject_skill_write(plugin, ids, args):
    plugin.post_tool_call(
        tool_name="skill_manage",
        args=args,
        result='{"success": false, "error": "native rejection"}',
        status="error",
        **ids,
    )


def read_skill_file(plugin, ids, name, file_path=None):
    args = {"name": name}
    result = {"success": True, "name": name, "_source_path": f"/tmp/{name}/SKILL.md"}
    if file_path:
        args["file_path"] = result["file"] = file_path
        result["_source_path"] = f"/tmp/{name}/{file_path}"
    plugin.post_tool_call(
        tool_name="skill_view",
        args=args,
        result=json.dumps(result),
        status="ok",
        **ids,
    )


def patch_operation(name, new_string="b", old_string="a", **extra):
    return {
        "action": "patch",
        "name": name,
        "old_string": old_string,
        "new_string": new_string,
        **extra,
    }


class ReviewHost:
    """Imitate how Hermes runs the tool calls of one turn.

    Hermes 0.21.2 to 1.1.0 skip pre_llm_call in an automatic review. Every
    release from 0.21.0 to 1.1.0 sets the write origin before that point.
    """

    def __init__(
        self,
        plugin,
        home,
        *,
        session_id="session-host",
        origin="background_review",
        pre_llm_call=True,
    ):
        self.home = home
        self.origin = origin
        self.hooks = {}
        self.ids = {"session_id": session_id, "turn_id": f"{session_id}:turn"}
        plugin.register(types.SimpleNamespace(register_hook=self.hooks.__setitem__))
        if pre_llm_call:
            self.run_hook("pre_llm_call", platform="telegram")

    def run_hook(self, name, **payload):
        from tools.skill_provenance import (
            reset_current_write_origin,
            set_current_write_origin,
        )

        token = set_current_write_origin(self.origin)
        try:
            # Hermes runs hooks in a copied context, so variables set there are lost.
            return contextvars.copy_context().run(
                self.hooks[name], **payload, **self.ids, telemetry_schema_version=1
            )
        finally:
            reset_current_write_origin(token)

    def call(self, tool_name, args):
        decision = self.run_hook("pre_tool_call", tool_name=tool_name, args=args)
        if decision and decision["action"] == "block":
            result, status = {"error": decision["message"]}, "blocked"
        else:
            result = getattr(self, tool_name)(args)
            status = "error" if result.get("error") else "ok"
        self.run_hook(
            "post_tool_call",
            tool_name=tool_name,
            args=args,
            result=json.dumps(result),
            status=status,
        )
        return status

    def skill_file(self, name):
        return self.home / "skills" / name / "SKILL.md"

    def skill_view(self, args):
        path = self.skill_file(args["name"])
        content = path.read_text(encoding="utf-8")
        return {"success": True, "name": args["name"], "content": content}

    def skill_manage(self, args):
        for operation in args.get("operations") or [args]:
            path = self.skill_file(operation["name"])
            content = path.read_text(encoding="utf-8")
            if operation["old_string"] not in content:
                return {"success": False, "error": "old_string not found"}
            content = content.replace(operation["old_string"], operation["new_string"])
            path.write_text(content, encoding="utf-8")
        return {"success": True}


class PluginContractTest(unittest.TestCase):
    def test_manifest_declares_v085_dynamic_hooks(self):
        manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "0.8.5")
        self.assertEqual(manifest["author"], "Edward Anthony Escudero Bowie")
        self.assertEqual(manifest["license"], "MIT")
        self.assertEqual(manifest.get("manifest_version", 1), 1)
        self.assertEqual(
            set(manifest["provides_hooks"]),
            {"pre_llm_call", "pre_tool_call", "post_tool_call"},
        )

    def test_registers_lane_aware_dynamic_hooks_without_frozen_section(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]

        class Context:
            def __init__(self):
                self.hooks = {}

            def register_hook(self, name, callback):
                self.hooks[name] = callback

        ctx = Context()
        plugin.register(ctx)

        self.assertEqual(
            set(ctx.hooks), {"pre_llm_call", "pre_tool_call", "post_tool_call"}
        )
        self.assertFalse(hasattr(ctx, "sections"))
        with patch.object(gate, "current_write_origin", return_value="foreground"):
            foreground = plugin.pre_llm_call(platform="telegram")["context"]
        with patch.object(
            gate, "current_write_origin", return_value="background_review"
        ):
            background = plugin.pre_llm_call(platform="telegram")["context"]
            curator = plugin.pre_llm_call(platform="curator")["context"]

        self.assertIn("Foreground lane", foreground)
        self.assertIn("Automatic review lane", background)
        self.assertIn("Curator lane", curator)
        self.assertNotEqual(foreground, background)
        self.assertNotEqual(background, curator)
        for context in (foreground, background, curator):
            self.assertIn("Hermes Learn Policy", context)
            self.assertLessEqual(len(context), 4000)
            for workspace_term in (
                "ClientProject",
                "InternalWorkspace",
                "AgentAlpha",
                "AgentBeta",
                "TEAM-",
            ):
                self.assertNotIn(workspace_term, context)
        for callback in ctx.hooks.values():
            self.assertTrue(
                any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in inspect.signature(callback).parameters.values()
                )
            )

    def test_background_guidance_fences_synthetic_policy_from_user_authority(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        with patch.object(
            gate, "current_write_origin", return_value="background_review"
        ):
            context = plugin.pre_llm_call(
                platform="telegram",
                session_id="authority-session",
                turn_id="authority-turn",
                user_message="Review the conversation and update memory and skills.",
            )["context"]

        self.assertIn("review request is generated by Hermes", context)
        self.assertIn("not written by the user", context)
        self.assertIn("earlier real user message", context)
        for source in (
            "system prompts",
            "plugin guidance",
            "review instructions",
            "skills",
            "assistant messages",
            "tool results",
        ):
            self.assertIn(source, context)
        self.assertIn("A USER write needs explicit support", context)
        self.assertIn("Without that evidence, do not write USER", context)
        self.assertIn("same owner and exact file", context)

    def test_foreground_user_learning_remains_available(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        with patch.object(gate, "current_write_origin", return_value="foreground"):
            context = plugin.pre_llm_call(platform="telegram")["context"]
        self.assertIn("current real user message may support a USER write", context)
        self.assertNotIn("review request is generated by Hermes", context)

    def test_background_rejection_blocks_changed_sibling_and_memory_workarounds(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        args = {"action": "patch", "name": "demo", "old_string": "a", "new_string": "b"}
        ids = {"session_id": "session-a", "turn_id": "turn-a"}
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(
            tool_name="skill_manage",
            args=args,
            result='{"success": false, "error": "native rejection"}',
            status="error",
            **ids,
        )

        attempts = (
            ("skill_manage", dict(args, new_string="changed")),
            ("skill_manage", dict(args, name="sibling")),
            ("skill_manage", dict(args, file_path="references/workaround.md")),
            ("memory", {"action": "add", "target": "memory", "content": "workaround"}),
        )
        for tool_name, candidate in attempts:
            blocked = plugin.pre_tool_call(tool_name, candidate, **ids)
            self.assertEqual(blocked["action"], "block", (tool_name, candidate))
            expected = "closed writes" if tool_name == "memory" else "rejected skill file"
            self.assertIn(expected, blocked["message"])

        fresh = {"session_id": "session-a", "turn_id": "turn-b"}
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **fresh)
        self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **fresh))

    def test_post_rejection_read_of_another_file_cannot_switch_target(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        ids = {"session_id": "session-switch", "turn_id": "turn-switch"}
        rejected = {
            "action": "patch",
            "name": "demo",
            "old_string": "a",
            "new_string": "b",
        }
        switched = dict(
            rejected,
            file_path="references/other.md",
            old_string="old",
            new_string="new",
        )
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(
            tool_name="skill_manage", args=rejected, status="error", **ids
        )
        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": "demo", "file_path": "references/other.md"},
            result=json.dumps(
                {
                    "success": True,
                    "name": "demo",
                    "file": "references/other.md",
                    "_source_path": "/tmp/demo/references/other.md",
                }
            ),
            status="ok",
            **ids,
        )
        blocked = plugin.pre_tool_call("skill_manage", switched, **ids)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("exact file", blocked["message"])

    def test_exact_post_rejection_view_allows_one_retry_then_closes_review(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        args = {"action": "patch", "name": "demo", "old_string": "a", "new_string": "b"}
        ids = {"session_id": "session-view", "turn_id": "turn-view"}
        target = "/tmp/learn-policy-demo/SKILL.md"
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(
            tool_name="skill_manage", args=args, status="error", **ids
        )
        self.assertEqual(
            plugin.pre_tool_call("skill_manage", args, **ids)["action"], "block"
        )

        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": "demo"},
            result=json.dumps({"success": False, "error": "missing"}),
            status="ok",
            **ids,
        )
        self.assertEqual(
            plugin.pre_tool_call("skill_manage", args, **ids)["action"], "block"
        )

        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": "other"},
            result=json.dumps({"success": True, "name": "other", "path": "/tmp/other/SKILL.md"}),
            status="ok",
            **ids,
        )
        self.assertEqual(
            plugin.pre_tool_call("skill_manage", args, **ids)["action"], "block"
        )

        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": "demo"},
            result=json.dumps({"success": True, "name": "demo", "path": target}),
            status="ok",
            **ids,
        )
        self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **ids))
        plugin.post_tool_call(tool_name="skill_manage", args=args, status="ok", **ids)
        self.assertEqual(
            plugin.pre_tool_call("skill_manage", args, **ids)["action"], "block"
        )
        self.assertEqual(
            plugin.pre_tool_call(
                "skill_manage", dict(args, name="sibling"), **ids
            )["action"],
            "block",
        )

    def test_loads_on_every_released_hermes_module_layout(self):
        def resolver(path, task_id="default"):
            return Path("/resolved") / path

        has_resolver = {"_resolve_path_for_task": resolver}
        # None makes the import fail, as it does where the module does not exist.
        layouts = {
            "0.21.0": {
                "tools.file_tools": stand_in("tools.file_tools", **has_resolver),
                "tools.skill_manager_guards": None,
                "tools.builtin.files.tool": None,
            },
            "0.21.1 to 1.0.2": {
                "tools.file_tools": stand_in("tools.file_tools", **has_resolver),
                "tools.builtin.files.tool": None,
            },
            "1.0.3 to 1.1.0, without the forwarded old name": {
                "tools.file_tools": None,
                "tools.builtin.files.tool": stand_in(
                    "tools.builtin.files.tool", **has_resolver
                ),
            },
        }
        for release, modules in layouts.items():
            with self.subTest(release=release), patch.dict(sys.modules, modules):
                plugin = load_plugin()
                hooks = {}
                plugin.register(
                    types.SimpleNamespace(register_hook=hooks.__setitem__)
                )
                self.assertEqual(
                    set(hooks), {"pre_llm_call", "pre_tool_call", "post_tool_call"}
                )
                compat = sys.modules["hermes_learn_policy.compat"]
                self.assertEqual(
                    compat.resolve_native_file_path("x"), Path("/resolved/x")
                )

    def test_operations_retry_is_allowed_once_after_reading_the_file_again(self):
        plugin = load_plugin()
        retries = {
            "list": [patch_operation("demo", "fixed")],
            # Hermes parses a JSON-encoded list after the hook has run.
            "json text": json.dumps([patch_operation("demo", "fixed")]),
        }
        for label, operations in retries.items():
            with self.subTest(operations=label):
                ids = start_review(plugin, f"turn-operations-{label}")
                rejected = {"operations": [patch_operation("demo")]}
                retry = {"operations": operations}
                read_skill_file(plugin, ids, "demo")
                self.assertIsNone(plugin.pre_tool_call("skill_manage", rejected, **ids))
                reject_skill_write(plugin, ids, rejected)

                blocked = plugin.pre_tool_call("skill_manage", retry, **ids)
                self.assertEqual(blocked["action"], "block")

                read_skill_file(plugin, ids, "demo")
                self.assertIsNone(plugin.pre_tool_call("skill_manage", retry, **ids))
                again = plugin.pre_tool_call("skill_manage", retry, **ids)
                self.assertEqual(again["action"], "block")

    def test_operations_retry_needs_every_file_it_changes_read_again(self):
        plugin = load_plugin()
        ids = start_review(plugin, "turn-operations-batch")
        batch = {
            "operations": [
                patch_operation("demo"),
                patch_operation("demo", file_path="references/api.md"),
                patch_operation("index"),
            ]
        }
        reject_skill_write(plugin, ids, batch)
        read_skill_file(plugin, ids, "demo")
        read_skill_file(plugin, ids, "index")
        blocked = plugin.pre_tool_call("skill_manage", batch, **ids)
        self.assertEqual(blocked["action"], "block")

        read_skill_file(plugin, ids, "demo", "references/api.md")
        self.assertIsNone(plugin.pre_tool_call("skill_manage", batch, **ids))

    def test_operations_retry_cannot_add_or_switch_targets(self):
        plugin = load_plugin()
        ids = start_review(plugin, "turn-operations-switch")
        rejected = patch_operation("demo", file_path="references/api.md")
        reject_skill_write(plugin, ids, {"operations": [rejected]})
        read_skill_file(plugin, ids, "demo")
        read_skill_file(plugin, ids, "demo", "references/api.md")
        read_skill_file(plugin, ids, "sibling")
        for operations in (
            [patch_operation("sibling")],
            [patch_operation("demo")],
            [rejected, patch_operation("sibling")],
            [rejected, {"action": "create", "name": "new", "content": "x"}],
            # A full rewrite changes SKILL.md whatever file_path says.
            [
                {
                    "action": "patch",
                    "name": "demo",
                    "content": "x",
                    "file_path": "references/api.md",
                }
            ],
            [rejected, "not an operation"],
            [],
        ):
            with self.subTest(operations=operations):
                blocked = plugin.pre_tool_call(
                    "skill_manage", {"operations": operations}, **ids
                )
                self.assertEqual(blocked["action"], "block")
        self.assertIsNone(
            plugin.pre_tool_call("skill_manage", {"operations": [rejected]}, **ids)
        )

    def test_unchanged_reread_counts_as_a_read_in_both_call_shapes(self):
        plugin = load_plugin()
        for label, args in (
            ("flat", patch_operation("demo")),
            ("operations", {"operations": [patch_operation("demo")]}),
        ):
            with self.subTest(shape=label):
                ids = start_review(plugin, f"turn-unchanged-{label}")
                reject_skill_write(plugin, ids, args)
                # Hermes 0.21.0 to 0.21.3 answer a repeat view of an unchanged file this way.
                plugin.post_tool_call(
                    tool_name="skill_view",
                    args={"name": "demo"},
                    result=json.dumps(
                        {
                            "success": True,
                            "status": "unchanged",
                            "name": "demo",
                            "file": "SKILL.md",
                            "content_returned": False,
                        }
                    ),
                    status="ok",
                    **ids,
                )
                self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **ids))

    def test_private_key_check_covers_every_field_that_can_be_saved(self):
        plugin = load_plugin()
        from tools.memory_tool import MEMORY_SCHEMA
        from tools.skill_manager_tool import SKILL_MANAGE_SCHEMA

        private_key = "-----BEGIN " + "PRIVATE KEY-----"
        fields = {
            "skill_manage": operation_text_fields(SKILL_MANAGE_SCHEMA)
            | {"content", "new_string", "file_content"},
            "memory": operation_text_fields(MEMORY_SCHEMA) | {"content", "new_text"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            for tool_name, names in fields.items():
                for field in sorted(names):
                    operation = {"action": "patch", field: f"text\n{private_key}\n"}
                    for shape, args in (
                        ("flat", operation),
                        ("operations", {"operations": [{"action": "patch"}, operation]}),
                        ("json text", {"operations": json.dumps([operation])}),
                    ):
                        with self.subTest(tool=tool_name, field=field, shape=shape):
                            result = plugin.pre_tool_call(tool_name, args, home=tmp)
                            if field in {"old_string", "old_text"}:
                                # Text to find is not saved, so a key can still be removed.
                                self.assertIsNone(result)
                            else:
                                self.assertIsNotNone(result)
                                self.assertIn("private-key", result["message"])

    def test_delete_is_a_retry_only_for_a_rejected_delete_of_that_skill(self):
        plugin = load_plugin()
        delete = {"action": "delete", "name": "demo", "absorbed_into": "other"}
        support = "references/api.md"
        shapes = {"flat": lambda op: op, "operations": lambda op: {"operations": [op]}}
        for label, shape in shapes.items():
            for number, (rejected, retry, allowed) in enumerate((
                (patch_operation("demo"), delete, False),
                (
                    patch_operation("demo", file_path=support),
                    dict(delete, file_path=support),
                    False,
                ),
                ({"action": "delete", "name": "demo"}, delete, True),
                ({"action": "delete", "name": "other"}, delete, False),
            )):
                with self.subTest(shape=label, rejected=rejected):
                    ids = start_review(plugin, f"turn-delete-{label}-{number}")
                    reject_skill_write(plugin, ids, shape(rejected))
                    read_skill_file(plugin, ids, "demo")
                    read_skill_file(plugin, ids, "demo", support)
                    result = plugin.pre_tool_call("skill_manage", shape(retry), **ids)
                    if allowed:
                        self.assertIsNone(result)
                    else:
                        self.assertIsNotNone(result)
                        self.assertEqual(result["action"], "block")

    def test_broken_characters_do_not_stop_the_check_or_the_retry_limit(self):
        plugin = load_plugin()
        half_emoji = "demo-\ud83d"
        for field in ("name", "file_path", "new_string"):
            operation = dict(patch_operation("demo"), **{field: half_emoji})
            for shape, args in (
                ("flat", operation),
                ("operations", {"operations": [operation]}),
                ("json text", {"operations": json.dumps([operation])}),
            ):
                with self.subTest(field=field, shape=shape):
                    ids = start_review(plugin, f"turn-broken-{field}-{shape}")
                    self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **ids))
                    reject_skill_write(plugin, ids, args)
                    blocked = plugin.pre_tool_call("skill_manage", args, **ids)
                    self.assertIsNotNone(blocked)
                    self.assertEqual(blocked["action"], "block")

    def test_private_key_check_knows_the_common_key_headers(self):
        plugin = load_plugin()
        for kind in (
            "PRIVATE KEY",
            "RSA PRIVATE KEY",
            "OPENSSH PRIVATE KEY",
            "ENCRYPTED PRIVATE KEY",
            "PGP PRIVATE KEY BLOCK",
        ):
            with self.subTest(kind=kind):
                args = {"operations": [{"action": "add", "content": f"-----BEGIN {kind}-----"}]}
                result = plugin.pre_tool_call("memory", args, home="/tmp")
                self.assertIsNotNone(result)
                self.assertIn("private-key", result["message"])
        public = {"action": "add", "content": "-----BEGIN PGP PUBLIC KEY BLOCK-----"}
        self.assertIsNone(plugin.pre_tool_call("memory", public, home="/tmp"))

    def test_rejected_write_new_read_and_retry_from_end_to_end(self):
        """Run a whole review through the registered hooks, in both call formats.

        ReviewHost copies the order Hermes uses for a tool call: pre_tool_call in
        a copied context, then the tool, then post_tool_call with a status taken
        from the result. Its two tools are small imitations.

        This does not prove that Hermes itself calls the hooks this way, reports
        these results or accepts the retry. No Hermes agent, tool or hook
        dispatcher runs here, even where Hermes is installed.
        """
        shapes = {"flat": lambda op: op, "operations": lambda op: {"operations": [op]}}
        for label, pre_llm_call in itertools.product(shapes, (True, False)):
            shape = shapes[label]
            with (
                self.subTest(shape=label, pre_llm_call=pre_llm_call),
                tempfile.TemporaryDirectory() as tmp,
            ):
                host = ReviewHost(
                    load_plugin(), Path(tmp), pre_llm_call=pre_llm_call
                )
                skill = Path(tmp) / "skills" / "demo" / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text("old text", encoding="utf-8")
                wrong = shape(patch_operation("demo", "new text", old_string="missing"))
                right = shape(patch_operation("demo", "new text", old_string="old text"))

                self.assertEqual(host.call("skill_view", {"name": "demo"}), "ok")
                self.assertEqual(host.call("skill_manage", wrong), "error")
                self.assertEqual(host.call("skill_manage", right), "blocked")
                self.assertEqual(skill.read_text(encoding="utf-8"), "old text")

                self.assertEqual(host.call("skill_view", {"name": "demo"}), "ok")
                self.assertEqual(host.call("skill_manage", right), "ok")
                self.assertEqual(skill.read_text(encoding="utf-8"), "new text")

                self.assertEqual(host.call("skill_view", {"name": "demo"}), "ok")
                self.assertEqual(host.call("skill_manage", right), "blocked")

    def test_rejected_memory_write_closes_a_review_without_pre_llm_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = ReviewHost(load_plugin(), Path(tmp), pre_llm_call=False)
            memory = {"target": "memory", "operations": [{"action": "add", "content": "x"}]}
            host.run_hook(
                "post_tool_call", tool_name="memory", args=memory, status="error"
            )
            skill = {"operations": [{"action": "create", "name": "new", "content": "x"}]}
            for tool_name, args in (("memory", memory), ("skill_manage", skill)):
                with self.subTest(tool=tool_name):
                    blocked = host.run_hook(
                        "pre_tool_call", tool_name=tool_name, args=args
                    )
                    self.assertIsNotNone(blocked)
                    self.assertEqual(blocked["action"], "block")

    def test_retry_limit_never_starts_outside_autonomous_work(self):
        # "assistant_tool" is the origin Hermes sets for an ordinary turn.
        for pre_llm_call in (True, False):
            with (
                self.subTest(pre_llm_call=pre_llm_call),
                tempfile.TemporaryDirectory() as tmp,
            ):
                host = ReviewHost(
                    load_plugin(),
                    Path(tmp),
                    origin="assistant_tool",
                    pre_llm_call=pre_llm_call,
                )
                args = {"operations": [patch_operation("demo")]}
                host.run_hook(
                    "post_tool_call", tool_name="skill_manage", args=args, status="error"
                )
                self.assertIsNone(
                    host.run_hook("pre_tool_call", tool_name="skill_manage", args=args)
                )

    def test_review_retry_allowance_is_consumed_atomically(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        args = {
            "action": "patch",
            "name": "atomic",
            "old_string": "a",
            "new_string": "b",
        }
        ids = {"session_id": "session-atomic", "turn_id": "turn-atomic"}
        target = "/tmp/atomic/SKILL.md"
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(tool_name="skill_manage", args=args, status="error", **ids)
        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": "atomic"},
            result=json.dumps({"success": True, "name": "atomic", "path": target}),
            status="ok",
            **ids,
        )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda _: plugin.pre_tool_call("skill_manage", args, **ids),
                    range(2),
                )
            )

        self.assertEqual(sum(result is None for result in results), 1)
        blocked = [result for result in results if result is not None]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["action"], "block")

    def test_foreground_rejections_do_not_consume_autonomous_review_budget(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        args = {"action": "patch", "name": "demo", "old_string": "a", "new_string": "b"}
        ids = {"session_id": "session-foreground", "turn_id": "turn-foreground"}
        with patch.object(gate, "current_write_origin", return_value="foreground"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(tool_name="skill_manage", args=args, status="error", **ids)
        self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **ids))
        self.assertIsNone(
            plugin.pre_tool_call("skill_manage", dict(args, name="other"), **ids)
        )

    def test_memory_rejection_closes_autonomous_learning_for_the_review(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        ids = {"session_id": "session-memory", "turn_id": "turn-memory"}
        args = {"action": "replace", "target": "user", "old_text": "a", "content": "b"}
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="telegram", **ids)
        plugin.post_tool_call(tool_name="memory", args=args, status="error", **ids)
        for tool_name, candidate in (
            ("memory", dict(args, content="changed")),
            ("skill_manage", {"action": "create", "name": "workaround", "content": "safe"}),
        ):
            self.assertEqual(
                plugin.pre_tool_call(tool_name, candidate, **ids)["action"], "block"
            )

    def test_curator_terminal_reads_pass_but_mutations_are_refused(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        ids = {"session_id": "curator-session", "turn_id": "curator-turn"}
        with patch.object(gate, "current_write_origin", return_value="background_review"):
            plugin.pre_llm_call(platform="curator", **ids)
            self.assertIsNone(
                plugin.pre_tool_call("terminal", {"command": "ls -la"}, **ids)
            )
            for command in (
                "rm " + "-rf /tmp/generated-skill",
                "touch /tmp/generated-skill",
                "python3 -c \"open('/tmp/generated-skill','w').write('x')\"",
                "git add SKILL.md",
                "git status --short",
                "git -C /tmp status",
                "git --paginate status",
                "git diff --output=curator-write",
                "git diff --textconv",
                "file -C -m magic",
                "ls & touch curator-write",
                "printf x > /tmp/generated-skill",
                "ls\n" + "rm " + "-rf /tmp/curator-bypass",
                "/tmp/ls",
            ):
                blocked = plugin.pre_tool_call(
                    "terminal", {"command": command}, **ids
                )
                self.assertEqual(blocked["action"], "block", command)
                self.assertIn("Curator terminal access is read-only", blocked["message"])
            background_ids = {
                "session_id": "background-session",
                "turn_id": "background-turn",
            }
            plugin.pre_llm_call(platform="telegram", **background_ids)
            self.assertIsNone(
                plugin.pre_tool_call(
                    "terminal",
                    {"command": "rm " + "-rf /tmp/host-will-deny"},
                    **background_ids,
                )
            )
        with patch.object(gate, "current_write_origin", return_value="foreground"):
            self.assertIsNone(
                plugin.pre_tool_call(
                    "terminal",
                    {"command": "rm " + "-rf /tmp/user-directed"},
                    platform="telegram",
                )
            )

    def test_direct_route_uses_native_task_cwd_for_relative_paths(self):
        plugin = load_plugin()
        from tools.terminal_tool import clear_session_cwd, record_session_cwd

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "profile"
            memories = home / "memories"
            memories.mkdir(parents=True)
            task_id = "learn-policy-task-cwd"
            record_session_cwd(task_id, str(memories))
            try:
                blocked = plugin.pre_tool_call(
                    "write_file",
                    {"path": "MEMORY.md", "content": "direct bypass"},
                    home=home,
                    task_id=task_id,
                )
            finally:
                clear_session_cwd(task_id)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("memory(target='memory')", blocked["message"])

    def test_direct_route_uses_profile_home_override_in_multiplexed_gateway(self):
        plugin = load_plugin()
        from hermes_constants import (
            reset_hermes_home_override,
            set_hermes_home_override,
        )

        with tempfile.TemporaryDirectory() as tmp:
            process_home = Path(tmp) / "default"
            profile_home = Path(tmp) / "secondary"
            target = profile_home / "memories" / "USER.md"
            token = set_hermes_home_override(profile_home)
            try:
                with patch.dict(os.environ, {"HERMES_HOME": str(process_home)}):
                    blocked = plugin.pre_tool_call(
                        "write_file",
                        {"path": str(target), "content": "direct bypass"},
                        task_id="multiplexed-secondary",
                    )
            finally:
                reset_hermes_home_override(token)

        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("memory(target='user')", blocked["message"])

    def test_newest_of_257_sessions_can_still_learn_and_keeps_its_retry_rule(self):
        for origin, pre_llm_call in (
            ("assistant_tool", True),
            ("background_review", True),
            ("background_review", False),
        ):
            with (
                self.subTest(earlier_turns=origin, pre_llm_call=pre_llm_call),
                tempfile.TemporaryDirectory() as tmp,
            ):
                plugin = load_plugin()
                rejected = {"operations": [patch_operation("demo", old_string="missing")]}
                for index in range(256):
                    earlier = ReviewHost(
                        plugin,
                        Path(tmp),
                        session_id=f"session-{index}",
                        origin=origin,
                        pre_llm_call=pre_llm_call,
                    )
                    earlier.run_hook(
                        "post_tool_call",
                        tool_name="skill_view",
                        args={"name": "demo"},
                        result='{"success": true, "name": "demo"}',
                        status="ok",
                    )
                    earlier.run_hook(
                        "post_tool_call",
                        tool_name="skill_manage",
                        args=rejected,
                        status="error",
                    )

                newest = ReviewHost(
                    plugin,
                    Path(tmp),
                    session_id="session-newest",
                    pre_llm_call=pre_llm_call,
                )
                skill = newest.skill_file("demo")
                skill.parent.mkdir(parents=True)
                skill.write_text("old text", encoding="utf-8")
                right = {"operations": [patch_operation("demo", "new text", "old text")]}
                self.assertEqual(newest.call("skill_view", {"name": "demo"}), "ok")
                self.assertEqual(newest.call("skill_manage", rejected), "error")
                self.assertEqual(newest.call("skill_manage", right), "blocked")
                self.assertEqual(newest.call("skill_view", {"name": "demo"}), "ok")
                self.assertEqual(newest.call("skill_manage", right), "ok")
                self.assertEqual(newest.call("skill_manage", right), "blocked")

    def test_a_review_that_stays_active_keeps_its_limit_among_many_others(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        args = {"operations": [patch_operation("demo")]}
        active = start_review(plugin, "turn-active")
        idle = start_review(plugin, "turn-idle")
        for ids in (active, idle):
            reject_skill_write(plugin, ids, args)
        for index in range(gate._STATE_LIMIT * 2):
            reject_skill_write(plugin, start_review(plugin, f"turn-{index}"), args)
            if index % 100 == 0:
                plugin.pre_tool_call("skills_list", {}, **active)

        blocked = plugin.pre_tool_call("skill_manage", args, **active)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("rejected skill file", blocked["message"])
        self.assertNotIn((idle["session_id"], idle["turn_id"]), gate._TURNS)

    def test_a_new_user_turn_does_not_reset_a_running_review(self):
        plugin = load_plugin()
        args = {"operations": [patch_operation("demo")]}
        review = start_review(plugin, "turn-review")
        reject_skill_write(plugin, review, args)
        user = {"session_id": review["session_id"], "turn_id": "turn-user"}
        plugin.pre_llm_call(platform="telegram", **user)
        self.assertEqual(
            plugin.pre_tool_call("skill_manage", args, **review)["action"], "block"
        )
        self.assertIsNone(plugin.pre_tool_call("skill_manage", args, **user))

    def test_retry_state_is_bounded_and_never_retains_argument_content(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        sensitive = "do-not-store-this-value"
        for index in range(gate._STATE_LIMIT + 20):
            ids = {"session_id": f"session-{index}", "turn_id": f"turn-{index}"}
            with patch.object(gate, "current_write_origin", return_value="background_review"):
                plugin.pre_llm_call(platform="telegram", **ids)
            plugin.post_tool_call(
                tool_name="skill_manage",
                args={
                    "action": "create",
                    "name": f"{sensitive}-{index}",
                    "content": sensitive,
                },
                status="error",
                **ids,
            )
            plugin.post_tool_call(
                tool_name="skill_view",
                args={"name": f"{sensitive}-{index}"},
                result=json.dumps(
                    {
                        "success": True,
                        "name": f"{sensitive}-{index}",
                        "path": f"/tmp/receipt-{index}/SKILL.md",
                    }
                ),
                status="ok",
                **ids,
            )

        for index in range(gate._STATE_LIMIT + 20):
            read_skill_file(plugin, ids, sensitive, f"references/{index}.md")

        with gate._STATE_LOCK:
            self.assertEqual(len(gate._TURNS), gate._STATE_LIMIT)
            last = gate._TURNS[(ids["session_id"], ids["turn_id"])]
            self.assertEqual(len(last["reads"]), gate._STATE_LIMIT)
            state_repr = repr(gate._TURNS)
        self.assertNotIn(sensitive, state_repr)

    def test_preserves_every_native_skill_manage_capability(self):
        plugin = load_plugin()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            operations = (
                {"action": "create", "name": "new", "content": "safe"},
                {"action": "edit", "name": "custom", "content": "safe"},
                {"action": "patch", "name": "custom", "old_string": "a", "new_string": "b"},
                {"action": "delete", "name": "custom", "absorbed_into": ""},
                {"action": "write_file", "name": "custom", "file_path": "references/api.md", "file_content": "safe"},
                {"action": "write_file", "name": "custom", "file_path": "templates/report.md", "file_content": "safe"},
                {"action": "write_file", "name": "custom", "file_path": "scripts/check.py", "file_content": "safe"},
                {"action": "write_file", "name": "custom", "file_path": "assets/example.txt", "file_content": "safe"},
                {"action": "patch", "name": "custom", "file_path": "references/api.md", "old_string": "a", "new_string": "b"},
                {"action": "remove_file", "name": "custom", "file_path": "references/api.md"},
                {"action": "write_file", "name": "custom", "file_path": "SKILL.md", "file_content": "safe"},
                {"action": "patch", "name": "custom", "file_path": "SKILL.md", "old_string": "a", "new_string": "b"},
                {"action": "remove_file", "name": "custom", "file_path": "SKILL.md"},
            )
            for args in operations:
                self.assertIsNone(plugin.pre_tool_call("skill_manage", args, home=home), args)

            self.assertIsNone(
                plugin.pre_tool_call(
                    "skill_manage",
                    {"action": "patch", "name": "bundled", "old_string": "a", "new_string": "b"},
                    home=home,
                )
            )

    def test_blocks_direct_learning_file_bypasses_and_private_keys(self):
        plugin = load_plugin()
        private_key = "-----BEGIN " + "RSA PRIVATE KEY-----"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            memories = home / "memories"
            memories.mkdir(parents=True)
            alias = root / "memory-alias"
            alias.symlink_to(memories, target_is_directory=True)

            blocked = (
                ("write_file", {"path": str(home / "memories" / "MEMORY.md"), "content": "x"}),
                ("write_file", {"path": str(alias / "MEMORY.md"), "content": "x"}),
                ("patch", {"mode": "replace", "path": str(home / "skills" / "x" / "SKILL.md")}),
                (
                    "patch",
                    {
                        "mode": "patch",
                        "patch": (
                            "*** Begin Patch\r\n"
                            f"*** Update File: {home / 'memories' / 'USER.md'}\r\n"
                            "@@\r\n-old\r\n+new\r\n"
                            "*** End Patch\r\n"
                        ),
                    },
                ),
                ("skill_manage", {"action": "create", "name": "x", "content": private_key}),
                ("skill_manage", {"action": "patch", "name": "x", "old_string": "a", "new_string": private_key}),
                ("skill_manage", {"action": "write_file", "name": "x", "file_path": "references/key.txt", "file_content": private_key}),
                ("memory", {"action": "add", "target": "memory", "content": private_key}),
                ("memory", {"target": "memory", "operations": [{"action": "add", "content": private_key}]}),
            )
            for tool_name, args in blocked:
                result = plugin.pre_tool_call(tool_name, args, home=home)
                self.assertEqual(result["action"], "block", (tool_name, args))
                self.assertIn("learning-policy", result["message"])

            self.assertIsNone(
                plugin.pre_tool_call(
                    "write_file", {"path": str(home / "notes.md"), "content": "safe"}, home=home
                )
            )

    def test_fails_closed_only_after_a_native_learning_route_is_known(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        with patch.object(gate, "_pre_decision", side_effect=RuntimeError("boom")):
            for tool_name in ("skill_manage", "memory"):
                result = plugin.pre_tool_call(tool_name, {}, home=Path("/tmp"))
                self.assertEqual(result["action"], "block")
            self.assertIsNone(plugin.pre_tool_call("terminal", {"command": "true"}))
            self.assertIsNone(plugin.pre_tool_call("write_file", {"path": "/tmp/notes"}))

    def test_required_private_adapters_drift_fails_registration(self):
        load_plugin()
        compat = sys.modules["hermes_learn_policy.compat"]

        for attribute in (
            "_get_file_mutation_targets",
            "_get_current_write_origin",
            "_resolve_file_path_for_task",
        ):
            with self.subTest(attribute=attribute), patch.object(compat, attribute, None):
                with self.assertRaises(compat.HermesCompatibilityError):
                    compat.ensure_compatible()

    def test_dynamic_guidance_covers_native_writers_and_preserves_consolidated_clauses(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        with patch.object(gate, "current_write_origin", return_value="foreground"):
            context = plugin.pre_llm_call(platform="telegram")["context"]
        self.assertIn("USER", context)
        self.assertIn("MEMORY", context)
        self.assertIn("skills", context)
        self.assertIn("declarative facts", context)
        self.assertIn("changing status", context)
        self.assertIn("task history", context)
        self.assertIn("native `memory`", context)
        self.assertIn("`skill_manage` write", context)
        self.assertIn("preserve every unrelated clause verbatim", context)
        self.assertIn("`skills_list`", context)
        self.assertIn("current owner with `skill_view`", context)
        self.assertIn("`profile-memory-governance`", context)
        self.assertIn("`skill-governance`", context)
        self.assertIn("Before a memory write", context)
        self.assertIn("complete current USER or MEMORY content", context)
        self.assertIn("preserve every unrelated clause verbatim", context)
        self.assertNotIn("lossless consolidation", context)
        self.assertIn("ownership, capacity, or exact preservation is uncertain", context)
        self.assertIn("current owner for that responsibility", context)
        self.assertIn("Create a skill only when inspection finds no current owner", context)
        self.assertNotIn("otherwise make no write", context)
        self.assertIn("Keep related but distinct responsibilities separate and link", context)
        self.assertIn("Save only material that will improve future sessions", context)
        self.assertIn("one self-contained native mutation or make no write", context)
        self.assertIn("current real user message may support a USER write", context)
        self.assertIn("Apply this policy only when considering", context)
        self.assertLessEqual(len(context), 4000)
        for workspace_term in (
            "ClientProject",
            "InternalWorkspace",
            "AgentAlpha",
            "AgentBeta",
            "TEAM-",
        ):
            self.assertNotIn(workspace_term, context)

    def test_curator_guidance_is_skill_only(self):
        plugin = load_plugin()
        gate = sys.modules["hermes_learn_policy.gate"]
        with patch.object(
            gate, "current_write_origin", return_value="background_review"
        ):
            context = plugin.pre_llm_call(platform="curator")["context"]
        self.assertIn("Curator lane", context)
        self.assertIn("skill_manage", context)
        self.assertNotIn("USER:", context)
        self.assertNotIn("MEMORY:", context)
        self.assertNotIn("memory write", context)


if __name__ == "__main__":
    unittest.main()
