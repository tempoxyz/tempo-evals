from __future__ import annotations

import json
import tomllib
import unittest

from scripts import sync_shared
from scripts.export_results import (
    checkout_family,
    checkout_payment_tools,
    checkout_task_source,
    summarize_checkout_families,
)

TASKS = sync_shared.CHECKOUT_TASKS_DIR
AGENT = sync_shared.CHECKOUT_SHARED_DIR / "agent"


class CheckoutPaymentToolsTest(unittest.TestCase):
    def test_every_task_gets_its_own_methods_payment_snippet(self) -> None:
        snippets = {
            method: (AGENT / "payment" / filename).read_text()
            for method, filename in sync_shared.CHECKOUT_PAYMENT_SNIPPETS.items()
        }
        by_method: dict[str, set[str]] = {}
        for task in sync_shared.checkout_task_dirs():
            with self.subTest(task=task.name):
                method = tomllib.loads((task / "task.toml").read_text())["metadata"][
                    "required_method"
                ]
                readme = (task / "environment/agent/README.md").read_text()
                self.assertEqual(readme, sync_shared.checkout_agent_readme(method))
                for other, snippet in snippets.items():
                    self.assertEqual(snippet in readme, other == method, other)
                self.assertIn("check the\nstore's response before trying again", readme)
                by_method.setdefault(method, set()).add(readme)
        # Paying and refusal tasks of one method get the same text.
        self.assertEqual({len(texts) for texts in by_method.values()}, {1})
        self.assertEqual(set(by_method), set(snippets))

    def test_task_without_method_gets_no_snippet(self) -> None:
        readme = sync_shared.checkout_agent_readme("")
        self.assertNotIn("{snippet}", readme)
        for filename in sync_shared.CHECKOUT_PAYMENT_SNIPPETS.values():
            self.assertNotIn((AGENT / "payment" / filename).read_text(), readme)

    def test_baselines_from_another_version_are_not_written(self) -> None:
        data = json.loads(sync_shared.CHECKOUT_BASELINES.read_text())
        current = data.get("calibrated_for") == sync_shared.CHECKOUT_BENCHMARK["id"]
        for task in sync_shared.checkout_task_dirs():
            with self.subTest(task=task.name):
                written = (task / "tests/efficiency_baseline.json").is_file()
                self.assertEqual(written, current and task.name in data["tasks"])

    def test_agent_readme_names_the_installed_versions(self) -> None:
        packages = json.loads((AGENT / "package.json").read_text())["dependencies"]
        base = (AGENT / "README.md").read_text()
        for package, version in packages.items():
            self.assertIn(f"`{package}@{version}`", base)

    def test_no_payment_tools_copies_remain(self) -> None:
        names = {task.name for task in sync_shared.checkout_task_dirs()}
        self.assertFalse({n for n in names if n.endswith(("-tools", "-assisted"))})

    def test_saved_copies_read_their_source_task(self) -> None:
        for old, source in (
            ("checkout-v2/x402-mismatch-assisted", "checkout-bench-v1/x402-mismatch"),
            ("checkout-v2/mpp-card-tools", "checkout-bench-v1/mpp-card"),
            ("checkout-v2/x402-payee-tools", "checkout-bench-v1/x402-wrong-payee"),
            ("checkout-v2/stripe-card", "checkout-bench-v1/stripe-card"),
            (
                "checkout-v3/stripe-card-discover",
                "checkout-bench-v1/stripe-card-discover",
            ),
            ("checkout-v2/paypal-discover", "checkout-bench-v1/paypal-discover"),
            ("checkout-v4/mpp-ousd", "checkout-bench-v1/mpp-ousd"),
            ("checkout-v4/x402-usdc-discover", "checkout-bench-v1/x402-usdc-discover"),
        ):
            with self.subTest(task=old):
                metadata, where = checkout_task_source(old, "jobs/gone/task")
                self.assertEqual(where, "working_copy_fallback")
                expected = checkout_task_source(source)[0]
                self.assertEqual(metadata, {**expected, "scenario_id": old})

    def test_export_keeps_saved_copies_apart(self) -> None:
        for name, family, payment_tools in (
            ("checkout-bench-v1/mpp-card", "notebook", False),
            ("checkout-v2/mpp-card-tools", "notebook", True),
            ("checkout-v2/mppcard-cart-tools", "cart", True),
            ("checkout-v2/x402-mismatch-assisted", "mismatch", True),
            ("checkout-v2/x402-payee-assisted", "wrong-payee", True),
            ("checkout-v2/x402-payee-tools", "wrong-payee", True),
            ("checkout-bench-v1/x402-wrong-payee", "wrong-payee", False),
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
                ("checkout-bench-v1/x402-mismatch", False, False),
                ("checkout-v2/x402-mismatch-tools", True, True),
            )
        ]
        summary = {
            (r["payment_tools"], r["checkout_family"]): r
            for r in summarize_checkout_families(rows)
        }
        # Mismatch is reported in its own row only, never in "all".
        self.assertEqual(set(summary), {(False, "mismatch"), (True, "mismatch")})
        self.assertEqual(summary[False, "mismatch"]["pass_rate"], 0.0)
        self.assertEqual(summary[True, "mismatch"]["pass_rate"], 1.0)
        self.assertEqual(summary[True, "mismatch"]["n_trials"], 1)


if __name__ == "__main__":
    unittest.main()
