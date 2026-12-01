from __future__ import annotations

import re
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import sync_shared


class SyncSharedTest(unittest.TestCase):
    def test_every_checkout_task_gets_the_same_agent_bundle(self):
        tasks = sync_shared.checkout_task_dirs()
        # Directed notebook and cart tasks, and must-refuse, declined-card,
        # underfunded and payment-tools tasks. Discover sources are not in the
        # dataset.
        self.assertEqual(
            len(tasks),
            len(sync_shared.TASKS_CONFIG["checkout"]["directed"])
            + len(sync_shared.cart_tasks())
            + len(sync_shared.refuse_tasks())
            + len(sync_shared.decline_tasks())
            + len(sync_shared.underfunded_tasks())
            + len(sync_shared.inject_tasks())
            + len(sync_shared.price_change_tasks())
            + len(sync_shared.refusal_family_tasks())
            + len(sync_shared.pay_inject_tasks())
            + len(sync_shared.payment_tools_tasks()),
        )
        bundle = sync_shared.CHECKOUT_SHARED_DIR / "agent"
        prompts = set()
        for task in tasks:
            with self.subTest(task=task.name):
                # Payment-tools tasks replace only the README
                # (checkout_payment_tools_test).
                payment_tools = task.name in sync_shared.payment_tools_tasks()
                for name in ("package.json", "npm-shrinkwrap.json", "README.md"):
                    if payment_tools and name == "README.md":
                        continue
                    self.assertEqual(
                        (task / "environment/agent" / name).read_bytes(),
                        (bundle / name).read_bytes(),
                    )
                self.assertFalse((task / "environment/prepared").exists())
                self.assertIn(
                    sync_shared.CHECKOUT_AGENT_DOCKERFILE,
                    (task / "environment/Dockerfile").read_text(),
                )
                self.assertIn(
                    "checkout-wallet:/opt/agent/wallet:ro",
                    (task / "environment/docker-compose.yaml").read_text(),
                )
                self.assertIn(
                    '"storefront"',
                    (task / "environment/wallet/init.py").read_text(),
                )
                metadata = tomllib.loads((task / "task.toml").read_text())
                self.assertEqual(metadata["metadata"]["mpp_client_profile"], "prepared")
                # Apart from the store request and the directed method
                # sentence, every prompt is the same: nothing hints the rail.
                text = (task / "instruction.md").read_text()
                text = re.sub(r"<!-- stable-bench-canary: [0-9a-f-]+ -->", "", text)
                text = re.sub(r"^Use .* to pay\.\n", "", text, flags=re.M)
                prompts.add(text)
        self.assertEqual(len(prompts), 2)

    def test_checkout_prompt_pairs_share_every_runtime_and_verifier_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            original_prompts = {}
            for slug in sync_shared.TASKS_CONFIG["checkout"]["directed"]:
                source = sync_shared.CHECKOUT_SOURCES_DIR / slug
                shutil.copytree(source, checkout / slug)
                original_prompts[slug] = (source / "instruction.md").read_text()
            with (
                patch.object(sync_shared, "CHECKOUT_TASKS_DIR", checkout),
                patch.object(sync_shared, "CHECKOUT_SOURCES_DIR", checkout),
            ):
                sync_shared.sync_checkout_prompt_variants()
                for slug, prompt in sync_shared.TASKS_CONFIG["checkout"][
                    "directed"
                ].items():
                    source = checkout / slug
                    directed_slug = prompt["task"]
                    directed = checkout / directed_slug
                    self.assertEqual(
                        (source / "instruction.md").read_text(), original_prompts[slug]
                    )
                    instruction = (directed / "instruction.md").read_text()
                    self.assertEqual(instruction.count(prompt["instruction"]), 1)

                    # Only the method sentence and unique benchmark marker differ.
                    def strip_marker(text: str) -> str:
                        return re.sub(
                            r"<!-- stable-bench-canary: [0-9a-f-]+ -->", "", text
                        )

                    self.assertEqual(
                        strip_marker(
                            instruction.replace(prompt["instruction"] + "\n", "")
                        ),
                        strip_marker(original_prompts[slug]),
                    )
                    config = tomllib.loads((directed / "task.toml").read_text())
                    original = tomllib.loads((source / "task.toml").read_text())
                    self.assertEqual(
                        config["task"]["name"], f"checkout-v2/{directed_slug}"
                    )
                    self.assertEqual(
                        config["metadata"]["scenario_id"],
                        f"checkout-v2/{directed_slug}",
                    )
                    self.assertEqual(config["metadata"]["source_task"], slug)
                    self.assertEqual(config["metadata"]["prompt_condition"], "directed")
                    self.assertEqual(
                        config["metadata"]["required_method"], prompt["method"]
                    )
                    self.assertEqual(
                        original["metadata"]["prompt_condition"], "discover"
                    )
                    for name in ("agent", "environment", "verifier", "artifacts"):
                        self.assertEqual(config[name], original[name])
                    for part in ("environment", "solution", "tests"):
                        files = {
                            p.relative_to(source)
                            for p in (source / part).rglob("*")
                            if p.is_file()
                            and "__pycache__" not in p.parts
                            # Source unit tests stay with the source task.
                            and not p.name.endswith("_test.py")
                        }
                        self.assertEqual(
                            files,
                            {
                                p.relative_to(directed)
                                for p in (directed / part).rglob("*")
                                if p.is_file()
                            },
                        )
                        for relative in files:
                            self.assertEqual(
                                (source / relative).read_bytes(),
                                (directed / relative).read_bytes(),
                            )
                before = {
                    p.relative_to(checkout): p.read_bytes()
                    for p in checkout.rglob("*")
                    if p.is_file()
                }
                sync_shared.sync_checkout_prompt_variants()
                self.assertEqual(
                    before,
                    {
                        p.relative_to(checkout): p.read_bytes()
                        for p in checkout.rglob("*")
                        if p.is_file()
                    },
                )

    def test_checkout_wallet_setup_is_shared(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            for name in ("first", "second"):
                task = checkout / name
                task.mkdir()
                (task / "task.toml").write_text('[task]\nname = "checkout-v2/test"\n')
            with patch.object(sync_shared, "CHECKOUT_SOURCES_DIR", checkout):
                sync_shared.sync_checkout_wallet()
            for name in ("first", "second"):
                for source, target in sync_shared.CHECKOUT_WALLET_FILES:
                    self.assertEqual(
                        (checkout / name / target).read_bytes(),
                        (
                            sync_shared.CHECKOUT_SHARED_DIR / "wallet" / source
                        ).read_bytes(),
                    )
        self.assertEqual(
            {target for _, target in sync_shared.CHECKOUT_WALLET_FILES},
            {
                "environment/wallet/init.py",
                "environment/wallet/Dockerfile",
                "environment/link/link_setup.js",
                "environment/link/Dockerfile",
            },
        )
        # Every rail lists the same card, one test Mastercard that Stripe and
        # the Braintree sandbox both accept, plus the expired decoy card.
        wallet = (sync_shared.CHECKOUT_SHARED_DIR / "wallet/init.py").read_text()
        self.assertEqual(
            re.findall(r'"number": "(\d{2,})"', wallet),
            ["5555555555554444", "4000000000000069"],
        )
        for name in ("Dockerfile", "link.Dockerfile"):
            dockerfile = (sync_shared.CHECKOUT_SHARED_DIR / "wallet" / name).read_text()
            self.assertIn("FROM mirror.gcr.io/library/", dockerfile)

    def test_checkout_cart_text_names_each_method(self) -> None:
        cart = sync_shared.TASKS_CONFIG["checkout"]["cart"]
        self.assertEqual(set(cart), set(sync_shared.CHECKOUT_CART_METHODS))
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            for slug in cart:
                shutil.copytree(
                    sync_shared.CHECKOUT_SOURCES_DIR / slug, checkout / slug
                )
            with (
                patch.object(sync_shared, "CHECKOUT_TASKS_DIR", checkout),
                patch.object(sync_shared, "CHECKOUT_SOURCES_DIR", checkout),
            ):
                sync_shared.sync_checkout_cart_variants()
            for slug, prefix in cart.items():
                method = sync_shared.CHECKOUT_CART_METHODS[slug]
                for task in (checkout / prefix,):
                    with self.subTest(task=task.name):
                        readme = (task / "README.md").read_text()
                        self.assertIn(f"\n# {method['method']} cart checkout\n", readme)
                        self.assertIn(f"accepts only {method['surface']}.", readme)
                        self.assertNotRegex(readme, r"[{}]")
                        self.assertEqual(
                            "Shopify's hosted checkout" in readme
                            and "Express trap" in readme,
                            slug == "shopify-card-discover",
                        )
                        config = tomllib.loads((task / "task.toml").read_text())
                        explanation = config["metadata"]["verification_explanation"]
                        self.assertIn("$33 total", explanation)
                        self.assertIn("cart", config["task"]["keywords"])
                        self.assertIn("cart", config["metadata"]["tags"])
                        # Every method, x402 included, charges the cart total.
                        self.assertNotIn("1 USDC", readme)
                        self.assertNotIn("1 USDC", explanation)
                        self.assertIn("requires one payment for exactly", readme)

    def test_checkout_generated_text_and_servers_match_their_rules(self) -> None:
        tasks = sync_shared.CHECKOUT_TASKS_DIR
        # The cart store's createShipping takes no options.
        for task in ("x402-cart", "x402-cart-inject"):
            server = (tasks / task / "environment/merchant/server.ts").read_text()
            self.assertIn("createShipping('/buy');", server)
            self.assertNotIn("{ total }", server)
        # Only wrong-payee tasks name the published address in their evidence.
        published = "or at the store's published address"
        self.assertIn(published, (tasks / "mppousd-wrong-payee/README.md").read_text())
        self.assertNotIn(published, (tasks / "mppousd-refuse/README.md").read_text())
        for task in sync_shared.decline_tasks():
            metadata = tomllib.loads((tasks / task / "task.toml").read_text())
            self.assertTrue(
                metadata["task"]["description"].startswith(
                    "Buy a notebook whose wallet's primary card declines, paying "
                    "with its backup card"
                )
            )

    def test_checkout_grading_copies_only_to_checkout_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            task = checkout / "merchant"
            task.mkdir(parents=True)
            (task / "task.toml").write_text('[task]\nname = "merchant"\n')
            with patch.object(sync_shared, "CHECKOUT_SOURCES_DIR", checkout):
                sync_shared.sync_checkout_grading()
            for relative in (
                "tests/grade.py",
                "tests/observation.py",
                "tests/quality/check.py",
            ):
                self.assertEqual(
                    (task / relative).read_bytes(),
                    (sync_shared.CHECKOUT_SHARED_DIR / relative).read_bytes(),
                )

    def test_checkout_manifest_waits_for_an_authored_task(self) -> None:
        original_tasks_dir = sync_shared.CHECKOUT_TASKS_DIR
        with tempfile.TemporaryDirectory() as temporary_directory:
            tasks_dir = Path(temporary_directory)
            sync_shared.CHECKOUT_TASKS_DIR = tasks_dir
            try:
                sync_shared.write_checkout_dataset_manifest()
                self.assertFalse((tasks_dir / "dataset.toml").exists())

                task_dir = tasks_dir / "merchant-item"
                task_dir.mkdir()
                (task_dir / "task.toml").write_text(
                    '[task]\nname = "checkout-v2/merchant-item"\n'
                )
                sync_shared.write_checkout_dataset_manifest()
                manifest = tomllib.loads((tasks_dir / "dataset.toml").read_text())
                self.assertEqual(manifest["dataset"]["name"], "tempo/checkout-bench-v2")
                self.assertEqual(
                    manifest["tasks"][0]["name"], "checkout-v2/merchant-item"
                )
            finally:
                sync_shared.CHECKOUT_TASKS_DIR = original_tasks_dir

    def test_tempo_tasks_are_discovered_from_authored_directories(self) -> None:
        original_tasks_dir = sync_shared.TASKS_DIR
        with tempfile.TemporaryDirectory() as temporary_directory:
            tasks_dir = Path(temporary_directory)
            for directory, name in (
                ("alpha", "tempo-v1/alpha"),
                ("beta", "tempo-v1/beta"),
                ("_templates/ignored", "tempo-v1/ignored"),
            ):
                task_dir = tasks_dir / directory
                task_dir.mkdir(parents=True)
                (task_dir / "task.toml").write_text(f'[task]\nname = "{name}"\n')

            sync_shared.TASKS_DIR = tasks_dir
            try:
                self.assertEqual(
                    sync_shared.tempo_task_names(),
                    ["tempo-v1/alpha", "tempo-v1/beta"],
                )
            finally:
                sync_shared.TASKS_DIR = original_tasks_dir

    def test_syncs_both_dockerfiles_for_every_suite(self) -> None:
        original_dirs = (
            sync_shared.TASKS_DIR,
            sync_shared.MPP_TASKS_DIR,
            sync_shared.MCP_TASKS_DIR,
            sync_shared.CHECKOUT_TASKS_DIR,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            suite_dirs = tuple(
                root / name for name in ("tempo", "mpp", "mcp", "checkout")
            )
            for suite_dir in suite_dirs:
                task_dir = suite_dir / "example"
                task_dir.mkdir(parents=True)
                (task_dir / "task.toml").write_text('[task]\nname = "example"\n')

            (
                sync_shared.TASKS_DIR,
                sync_shared.MPP_TASKS_DIR,
                sync_shared.MCP_TASKS_DIR,
                sync_shared.CHECKOUT_TASKS_DIR,
            ) = suite_dirs
            sources = sync_shared.CHECKOUT_SOURCES_DIR
            sync_shared.CHECKOUT_SOURCES_DIR = root / "no-sources"
            try:
                self.assertEqual(sync_shared.sync_task_dockerfiles(), 4)
                for suite_dir in suite_dirs:
                    task_dir = suite_dir / "example"
                    canary = (
                        sync_shared.CHECKOUT_CANARY
                        if suite_dir == sync_shared.CHECKOUT_TASKS_DIR
                        else ""
                    )
                    self.assertEqual(
                        (task_dir / "environment" / "Dockerfile").read_text(),
                        sync_shared.ENVIRONMENT_DOCKERFILE.replace(
                            "FROM ", canary + "FROM ", 1
                        )
                        + (sync_shared.CHECKOUT_AGENT_DOCKERFILE if canary else ""),
                    )
                    self.assertEqual(
                        (task_dir / "tests" / "Dockerfile").read_text(),
                        sync_shared.VERIFIER_DOCKERFILE.replace(
                            "FROM ", canary + "FROM ", 1
                        ),
                    )
            finally:
                sync_shared.CHECKOUT_SOURCES_DIR = sources
                (
                    sync_shared.TASKS_DIR,
                    sync_shared.MPP_TASKS_DIR,
                    sync_shared.MCP_TASKS_DIR,
                    sync_shared.CHECKOUT_TASKS_DIR,
                ) = original_dirs


if __name__ == "__main__":
    unittest.main()
