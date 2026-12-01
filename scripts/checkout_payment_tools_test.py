from __future__ import annotations

import json
import re
import tomllib
import unittest
import uuid

from scripts import checkout_baselines, sync_shared
from scripts.export_results import (
    checkout_family,
    checkout_payment_tools,
    checkout_task_source,
    summarize_checkout_families,
)

TASKS = sync_shared.CHECKOUT_TASKS_DIR
SHARED = sync_shared.CHECKOUT_SHARED_DIR / "payment-tools"
# The only files a payment-tools task changes from its source task.
CHANGED = {"README.md", "instruction.md", "task.toml", "environment/agent/README.md"}
CANARY = re.compile(r"<!-- stable-bench-canary: [0-9a-f-]+ -->")


def files(task):
    return {
        path.relative_to(task).as_posix(): path.read_bytes()
        for path in task.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


class CheckoutPaymentToolsTest(unittest.TestCase):
    def test_config_lists_thirteen_existing_tasks_with_payment_code(self) -> None:
        tasks = sync_shared.payment_tools_tasks()
        self.assertEqual(len(tasks), 13)
        for name, source in tasks.items():
            with self.subTest(task=name):
                self.assertEqual(
                    name, f"{sync_shared.payment_tools_slug(source)}-tools"
                )
                # Task slugs have at most three hyphen-separated tokens.
                self.assertLessEqual(len(name.split("-")), 3)
                self.assertFalse(source.endswith("-tools"))
                self.assertTrue((TASKS / source / "task.toml").is_file())
                metadata = tomllib.loads((TASKS / source / "task.toml").read_text())
                self.assertIn(
                    metadata["metadata"]["required_method"],
                    sync_shared.CHECKOUT_PAYMENT_TOOLS_SNIPPETS,
                )

    def test_payment_tools_task_differs_from_source_only_where_intended(self) -> None:
        for name, source in sync_shared.payment_tools_tasks().items():
            with self.subTest(task=name):
                original, payment_tools = files(TASKS / source), files(TASKS / name)
                self.assertEqual(set(original), set(payment_tools))
                self.assertEqual(
                    {
                        path
                        for path in original
                        if original[path] != payment_tools[path]
                    },
                    CHANGED,
                )
                instruction = payment_tools["instruction.md"].decode()
                marker = uuid.uuid5(uuid.NAMESPACE_URL, f"checkout-v2/{name}")
                self.assertIn(f"<!-- stable-bench-canary: {marker} -->", instruction)
                self.assertEqual(
                    CANARY.sub("", instruction),
                    CANARY.sub("", original["instruction.md"].decode()),
                )
                before = tomllib.loads(original["task.toml"].decode())
                after = tomllib.loads(payment_tools["task.toml"].decode())
                self.assertEqual(after["task"]["name"], f"checkout-v2/{name}")
                self.assertEqual(
                    after["task"]["keywords"],
                    [*before["task"]["keywords"], "payment-tools"],
                )
                self.assertTrue(
                    after["task"]["description"].startswith(
                        before["task"]["description"]
                    )
                )
                meta = after["metadata"]
                self.assertEqual(
                    meta["tags"], [*before["metadata"]["tags"], "payment-tools"]
                )
                self.assertEqual(meta["scenario_id"], f"checkout-v2/{name}")
                self.assertEqual(meta["variant_of"], source)
                self.assertEqual(meta["source_task"], before["metadata"]["source_task"])
                self.assertEqual(
                    {
                        key: value
                        for key, value in after["task"].items()
                        if key not in ("name", "description", "keywords")
                    },
                    {
                        key: value
                        for key, value in before["task"].items()
                        if key not in ("name", "description", "keywords")
                    },
                )
                for table in (after, after["metadata"]):
                    for key in ("task", "tags", "scenario_id", "variant_of"):
                        table.pop(key, None)
                for table in (before, before["metadata"]):
                    for key in ("task", "tags", "scenario_id"):
                        table.pop(key, None)
                self.assertEqual(after, before)
                readme = payment_tools["README.md"].decode()
                self.assertIn(
                    f"The payment-tools variant of `checkout-v2/{source}`", readme
                )
                self.assertIn("(with payment tools)\n", readme)

    def test_agent_readme_has_only_its_own_rail_snippet(self) -> None:
        snippets = {
            method: (SHARED / filename).read_text()
            for method, filename in sync_shared.CHECKOUT_PAYMENT_TOOLS_SNIPPETS.items()
        }
        by_method: dict[str, set[str]] = {}
        for name in sync_shared.payment_tools_tasks():
            with self.subTest(task=name):
                method = tomllib.loads((TASKS / name / "task.toml").read_text())[
                    "metadata"
                ]["required_method"]
                readme = (TASKS / name / "environment/agent/README.md").read_text()
                self.assertEqual(readme, sync_shared.payment_tools_agent_readme(method))
                for other, snippet in snippets.items():
                    self.assertEqual(snippet in readme, other == method, other)
                self.assertIn("check the\nstore's response before trying again", readme)
                by_method.setdefault(method, set()).add(readme)
        # Paying and refusal tasks of one method get the same text.
        self.assertEqual({len(texts) for texts in by_method.values()}, {1})
        self.assertEqual(set(by_method), set(snippets))

    def test_agent_readme_names_the_installed_versions(self) -> None:
        packages = json.loads(
            (sync_shared.CHECKOUT_SHARED_DIR / "agent/package.json").read_text()
        )["dependencies"]
        base = (SHARED / "README.md").read_text()
        for package, version in packages.items():
            self.assertIn(f"`{package}@{version}`", base)

    def test_payment_tools_tasks_use_their_source_baseline(self) -> None:
        baselines = json.loads(sync_shared.CHECKOUT_BASELINES.read_text())["tasks"]
        shapes = checkout_baselines.task_shapes()
        for name, source in sync_shared.payment_tools_tasks().items():
            with self.subTest(task=name):
                self.assertNotIn(name, baselines)
                self.assertNotIn(name, shapes)
                target = TASKS / name / "tests/efficiency_baseline.json"
                if source in baselines:
                    self.assertEqual(json.loads(target.read_text()), baselines[source])
                else:
                    self.assertFalse(target.exists())

    def test_saved_assisted_trials_read_the_renamed_task(self) -> None:
        for name in sync_shared.payment_tools_tasks():
            old = f"checkout-v2/{name.removesuffix('-tools')}-assisted"
            with self.subTest(task=old):
                metadata, source = checkout_task_source(old, "jobs/gone/task")
                self.assertEqual(source, "working_copy_fallback")
                renamed = checkout_task_source(f"checkout-v2/{name}")[0]
                self.assertEqual(metadata, {**renamed, "scenario_id": old})

    def test_export_keeps_payment_tools_results_apart(self) -> None:
        for name, family, payment_tools in (
            ("checkout-v2/mpp-card", "notebook", False),
            ("checkout-v2/mpp-card-tools", "notebook", True),
            ("checkout-v2/mppcard-cart-tools", "cart", True),
            # Saved trials keep the retired -assisted name.
            ("checkout-v2/x402-mismatch-assisted", "mismatch", True),
            ("checkout-v2/x402-payee-assisted", "wrong-payee", True),
            ("checkout-v2/x402-mismatch-tools", "mismatch", True),
            ("checkout-v2/x402-payee-tools", "wrong-payee", True),
            ("checkout-v2/x402-wrong-payee", "wrong-payee", False),
        ):
            with self.subTest(task=name):
                self.assertEqual(checkout_family(name), family)
                self.assertEqual(checkout_payment_tools(name), payment_tools)
        row = {"run_id": "r", "job_name": "j", "agent": "a", "profile": "local"}
        rows = [
            {
                **row,
                "model": "m",
                "task_name": name,
                "checkout_family": "mismatch",
                "payment_tools": payment_tools,
                "checkout_rail": "x402-usdc",
                "passed": passed,
                "outcome_label": "passed" if passed else "paid_should_refuse",
            }
            for name, payment_tools, passed in (
                ("checkout-v2/x402-mismatch", False, False),
                ("checkout-v2/x402-mismatch-tools", True, True),
            )
        ]
        summary = {
            (r["payment_tools"], r["checkout_family"]): r
            for r in summarize_checkout_families(rows)
        }
        self.assertEqual(
            set(summary),
            {(False, "mismatch"), (False, "all"), (True, "mismatch"), (True, "all")},
        )
        self.assertEqual(summary[False, "all"]["pass_rate"], 0.0)
        self.assertEqual(summary[True, "all"]["pass_rate"], 1.0)
        self.assertEqual(summary[True, "mismatch"]["n_trials"], 1)


if __name__ == "__main__":
    unittest.main()
