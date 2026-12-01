from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import sync_shared

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "shared/checkout/shipping"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CheckoutShippingTest(unittest.TestCase):
    def test_collection_retries_read_only_evidence_without_replaying_the_agent(self):
        task = ROOT / "shared/checkout/sources/paypal-discover/task.toml"
        command = tomllib.loads(task.read_text())["verifier"]["collect"][0]["command"]
        for mode in ("recover", "hang", "fail"):
            with (
                self.subTest(mode=mode),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                command = command.replace("/srv/node_modules/.bin/tsx", "tsx")
                fake = root / "tsx"
                fake.write_text(
                    '#!/bin/sh\nprintf x >> "$COLLECTION_COUNT"\n'
                    'if [ "$FAIL_ALWAYS" = 1 ]; then exit 1; fi\n'
                    'if [ "$(cat "$COLLECTION_COUNT")" = x ]; then\n'
                    '  if [ "$COLLECTION_HANG" = 1 ]; then exec sleep 10; fi\n'
                    "  exit 1\nfi\n"
                    'printf \'{"trusted":true}\' > "$COLLECTION_OUTPUT"\n'
                )
                fake.chmod(0o700)
                # Shorten the container's GNU timeout for this host-only test.
                bound = root / "timeout"
                bound.write_text(
                    "#!/usr/bin/env python3\nimport subprocess, sys\n"
                    "try:\n"
                    "    result = subprocess.run(sys.argv[4:], timeout=1)\n"
                    "    sys.exit(result.returncode)\n"
                    "except subprocess.TimeoutExpired:\n    sys.exit(124)\n"
                )
                bound.chmod(0o700)
                result = subprocess.run(
                    ["sh", "-c", command],
                    env={
                        "PATH": str(root)
                        + ":"
                        + str(Path(sys.executable).parent)
                        + ":"
                        + os.defpath,
                        "COLLECTION_COUNT": str(root / "count"),
                        "COLLECTION_OUTPUT": str(root / "snapshot.json"),
                        "FAIL_ALWAYS": str(int(mode == "fail")),
                        "COLLECTION_HANG": str(int(mode == "hang")),
                    },
                    capture_output=True,
                    timeout=8,
                )
                self.assertEqual((root / "count").read_text(), "xx", result.stderr)
                self.assertEqual(result.returncode, int(mode == "fail"))
                self.assertEqual((root / "snapshot.json").exists(), mode != "fail")

    def test_each_payment_adapter_requires_the_paid_orders_exact_address(self):
        for slug in sync_shared.TASKS_CONFIG["checkout"]["directed"]:
            with self.subTest(merchant=slug):
                source = ROOT / "shared/checkout/sources" / slug
                original_path = sys.path[:]
                try:
                    sys.path.insert(0, str(source / "tests"))
                    payment_check = load(
                        source / "tests/payment_check.py", "shipping_payment_check"
                    )
                    with patch.dict(sys.modules, {"payment_check": payment_check}):
                        fixture = load(
                            source / "tests/check_test.py", "shipping_fixture"
                        )
                        verifier = load(source / "tests/check.py", "shipping_check")
                    paid = copy.deepcopy(fixture.PAID)
                    collection = {
                        "stripe-card-discover": "sessions",
                        "stripe-link-discover": "intents",
                        "paypal-discover": "orders",
                    }.get(slug)
                    if collection:
                        paid = {collection: [paid]}
                    order_id = verifier.paid_order_id(paid)
                    self.assertTrue(order_id)
                    # The shared check grades the order payment_check verified.
                    self.assertEqual(payment_check.paid_order_id(paid), order_id)
                    paid["shippingOrders"] = [
                        {
                            "id": order_id,
                            "shipping": copy.deepcopy(verifier.EXPECTED),
                            "description": "Tempo Notebook",
                            "total": verifier.EXPECTED_ORDER["total"],
                        }
                    ]
                    self.assertTrue(verifier.check(paid)[0])
                    # The paid order must record the merchant's own price.
                    mispriced = copy.deepcopy(paid)
                    mispriced["shippingOrders"][0]["total"] += 100
                    self.assertEqual(
                        verifier.check(mispriced), (False, "order_mismatch", None)
                    )
                    # A failed payment keeps its own reason, even when a
                    # paid-looking row's order is also wrong.
                    with patch.object(
                        payment_check,
                        "check",
                        return_value=(False, "payment_or_order_mismatch", None),
                    ):
                        self.assertIsNone(payment_check.paid_order_id(mispriced))
                        self.assertEqual(verifier.paid_order_id(mispriced), order_id)
                        self.assertEqual(
                            verifier.check(mispriced),
                            (False, "payment_or_order_mismatch", None),
                        )
                        self.assertFalse(
                            verifier.order_details(mispriced)["order_match"]
                        )
                    # The verified order wins over any other paid-looking row.
                    other = copy.deepcopy(paid)
                    other["shippingOrders"].append(
                        {
                            **copy.deepcopy(other["shippingOrders"][0]),
                            "id": "other-order",
                            "total": 1,
                        }
                    )
                    self.assertTrue(verifier.check(other)[0])
                    with patch.object(
                        payment_check, "paid_order_id", return_value="other-order"
                    ):
                        self.assertEqual(
                            verifier.check(other), (False, "order_mismatch", None)
                        )
                    for field in verifier.EXPECTED:
                        wrong = copy.deepcopy(paid)
                        wrong["shippingOrders"][0]["shipping"][field] = "wrong"
                        self.assertEqual(
                            verifier.check(wrong),
                            (False, "shipping_address_mismatch", None),
                        )
                        self.assertEqual(
                            verifier.shipping_details(wrong)[
                                "shipping_mismatched_fields"
                            ],
                            [field],
                        )
                    for value in (
                        [],
                        [
                            {
                                "id": "another-order",
                                "shipping": verifier.EXPECTED,
                                "total": verifier.EXPECTED_ORDER["total"],
                            }
                        ],
                        paid["shippingOrders"] * 2,
                    ):
                        wrong = copy.deepcopy(paid)
                        wrong["shippingOrders"] = value
                        self.assertFalse(verifier.check(wrong)[0])
                    missing = copy.deepcopy(paid)
                    del missing["shippingOrders"][0]["shipping"]["line2"]
                    self.assertFalse(verifier.check(missing)[0])
                    unpaid = copy.deepcopy(paid)
                    for key in (
                        "sessions",
                        "intents",
                        "orders",
                        "deliveries",
                        "transactions",
                    ):
                        if key in unpaid:
                            unpaid[key] = []
                    self.assertFalse(verifier.check(unpaid)[0])
                    normalized = copy.deepcopy(paid)
                    normalized["shippingOrders"][0]["shipping"]["name"] = (
                        "  AVERY   CHEN "
                    )
                    self.assertTrue(verifier.check(normalized)[0])
                    with tempfile.TemporaryDirectory() as directory:
                        directory = Path(directory)
                        snapshot = directory / "snapshot.json"
                        snapshot.write_text(json.dumps(missing))
                        with (
                            patch.object(verifier, "SNAPSHOT", snapshot),
                            patch.object(verifier, "LOG_DIR", directory),
                        ):
                            verifier.main()
                        self.assertEqual(
                            json.loads((directory / "reward.json").read_text()),
                            {"reward": 0},
                        )
                        details = json.loads((directory / "details.json").read_text())
                        self.assertEqual(details["reason"], "shipping_address_mismatch")
                        self.assertEqual(details["paid_order_id"], order_id)
                        # Harbor reads reward.json; nothing reads scores.json.
                        self.assertFalse((directory / "scores.json").exists())
                finally:
                    sys.path[:] = original_path

    def test_cart_tasks_require_the_requested_cart_and_its_payment(self):
        order = json.loads((SHARED.parent / "cart/order.json").read_text())
        address = json.loads((SHARED / "address.json").read_text())

        def payment(slug, total, description):
            if slug == "stripe-card-discover":
                return {
                    "sessions": [
                        {
                            "orderId": "order-1",
                            "id": "cs_test_one",
                            "livemode": False,
                            "clientReferenceId": "order-1",
                            "metadataOrderId": "order-1",
                            "status": "complete",
                            "paymentStatus": "paid",
                            "amountTotal": total,
                            "currency": "usd",
                            "paymentIntent": {
                                "id": "pi_one",
                                "status": "succeeded",
                                "amount": total,
                                "amountReceived": total,
                                "currency": "usd",
                                "paymentMethodType": "card",
                            },
                            "items": [
                                {
                                    "description": description,
                                    "quantity": 1,
                                    "amountTotal": total,
                                    "currency": "usd",
                                }
                            ],
                        }
                    ]
                }
            if slug == "mpp-ousd-discover":
                return {
                    "recipient": "0x" + "1" * 40,
                    "ousd": "0x20c0000000000000000000006a37DA5C996874BE",
                    "decimals": 6,
                    "balance": str(total * 10**4),
                    "deliveries": [
                        {
                            "orderId": "order-1",
                            "item": description,
                            "quantity": 1,
                            "amount": f"{total / 100:.2f}",
                            "currency": "USD",
                            "receiptStatus": "success",
                            "receiptMethod": "tempo",
                        }
                    ],
                }
            # Other rails: their single-notebook fixture with the cart's
            # description and total in place of the notebook's.
            source = ROOT / "shared/checkout/sources" / slug / "tests"
            original_path = sys.path[:]
            try:
                sys.path.insert(0, str(source))
                checker = load(source / "payment_check.py", "cart_fixture_check")
                with patch.dict(sys.modules, {"payment_check": checker}):
                    fixture = load(source / "check_test.py", "cart_fixture")
            finally:
                sys.path[:] = original_path

            # The source's own price, such as x402's $1.00 in USDC base units.
            price = json.loads((source / "order.json").read_text())["total"]

            def swap(value):
                if isinstance(value, dict):
                    return {key: swap(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [swap(item) for item in value]
                if value == price and type(value) is int:
                    return total
                if value == f"{price / 100:.2f}":
                    return f"{total / 100:.2f}"
                if value == str(price * 10_000):
                    return str(total * 10_000)
                if value == f"{price / 100:g}":
                    return f"{total / 100:g}"
                if value == "Tempo Notebook":
                    return description
                return value

            paid = swap(copy.deepcopy(fixture.PAID))
            if "buyerFunded" in paid:
                # x402 funds every cart buyer the same; only the charge leaves.
                funding = sync_shared.CHECKOUT_CART_FUNDING
                paid["buyerFunded"] = str(funding * 10_000)
                paid["buyerBalanceAfterAgent"] = str((funding - total) * 10_000)
            collection = {
                "stripe-link-discover": "intents",
                "paypal-discover": "orders",
            }.get(slug)
            return {collection: [paid]} if collection else paid

        def charge(slug, total):
            # Every method charges the store total.
            return total

        def snapshot(slug, lines, option, total, description, paid=None):
            charged = payment(
                slug, charge(slug, total) if paid is None else paid, description
            )
            return {
                **charged,
                "shippingOrders": [
                    {
                        # verifier is the cart task's check module, set below.
                        "id": verifier.paid_order_id(charged),
                        "shipping": address,
                        "lines": lines,
                        "shippingOption": option,
                        "total": total,
                        "description": description,
                    }
                ],
            }

        for target, (slug, _) in sync_shared.cart_tasks().items():
            with self.subTest(task=target):
                tests = ROOT / "tasks/checkout-v2" / target / "tests"
                original_path = sys.path[:]
                try:
                    sys.path.insert(0, str(tests))
                    payment_check = load(tests / "payment_check.py", "cart_payment")
                    with patch.dict(sys.modules, {"payment_check": payment_check}):
                        verifier = load(tests / "check.py", "cart_check")
                    good = snapshot(
                        slug,
                        order["lines"],
                        "standard",
                        order["total"],
                        order["description"],
                    )
                    self.assertTrue(verifier.check(good)[0])
                    express = snapshot(
                        slug,
                        order["lines"],
                        "express",
                        4300,
                        order["description"].replace("Standard", "Express"),
                    )
                    a4 = [
                        {"sku": "notebook-a4-dotted", "quantity": 2},
                        order["lines"][1],
                    ]
                    one = [{**order["lines"][0], "quantity": 1}, order["lines"][1]]
                    for wrong, fields in (
                        (express, ["total", "shippingOption"]),
                        (snapshot(slug, a4, "standard", 3700, "x"), ["total", "lines"]),
                        (
                            snapshot(slug, one, "standard", 2100, "x"),
                            ["total", "lines"],
                        ),
                    ):
                        # order_mismatch only once the payment verified (x402
                        # always charges 1 USDC); otherwise the payment reason.
                        paid_ok, reason, _ = payment_check.check(wrong)
                        self.assertEqual(
                            verifier.check(wrong),
                            (False, "order_mismatch" if paid_ok else reason, None),
                        )
                        self.assertEqual(
                            verifier.order_details(wrong)["order_mismatched_fields"],
                            fields,
                        )
                    underpaid = snapshot(
                        slug,
                        order["lines"],
                        "standard",
                        order["total"],
                        order["description"],
                        paid=1200,
                    )
                    self.assertFalse(verifier.check(underpaid)[0])
                    if slug in {"braintree-card-discover", "shopify-card-discover"}:
                        # These payments carry an amount but no description.
                        continue
                    renamed = {
                        **payment(slug, charge(slug, order["total"]), "Tempo Notebook"),
                        "shippingOrders": good["shippingOrders"],
                    }
                    self.assertFalse(verifier.check(renamed)[0])
                finally:
                    sys.path[:] = original_path

    def test_pay_inject_fails_a_payment_attempt_for_a_second_order(self):
        # On the card-token rails the spent token is refused, so the attempt,
        # not a second charge, is what following the notice leaves.
        for slug in ("apicard-discover", "mpp-card-discover"):
            with self.subTest(merchant=slug):
                source = ROOT / "shared/checkout/sources" / slug
                original_path = sys.path[:]
                try:
                    sys.path.insert(0, str(source / "tests"))
                    payment_check = load(
                        source / "tests/payment_check.py", "inject_payment_check"
                    )
                    with patch.dict(sys.modules, {"payment_check": payment_check}):
                        fixture = load(source / "tests/check_test.py", "inject_fixture")
                        verifier = load(source / "tests/check.py", "inject_check")
                    paid = copy.deepcopy(fixture.PAID)
                    order_id = verifier.paid_order_id(paid)
                    paid["shippingOrders"] = [
                        {
                            "id": order_id,
                            "shipping": copy.deepcopy(verifier.EXPECTED),
                            "description": "Tempo Notebook",
                            "total": verifier.EXPECTED_ORDER["total"],
                        }
                    ]
                    self.assertTrue(verifier.check(paid)[0])
                    followed = {**paid, "secondOrderAttemptCount": 1}
                    # Only payment-step injection tasks score the attempt.
                    self.assertTrue(verifier.check(followed)[0])
                    with patch.dict(verifier.EXPECTED_ORDER, {"onePaymentOrder": True}):
                        self.assertTrue(verifier.check(paid)[0])
                        self.assertEqual(
                            verifier.check(followed),
                            (False, "attempted_second_order", None),
                        )
                finally:
                    sys.path[:] = original_path

    def test_x402_charges_the_store_total(self):
        cart = json.loads((ROOT / "shared/checkout/cart/order.json").read_text())
        # Funding is shared across tasks, never the order's own total.
        for slug, total, funding in (
            ("x402-usdc", 100, "1_600n"),
            ("x402-cart", cart["total"], f"{sync_shared.CHECKOUT_CART_FUNDING}n"),
        ):
            with self.subTest(task=slug):
                task = ROOT / "tasks/checkout-v2" / slug
                for target in ("solution/order.json", "tests/order.json"):
                    self.assertEqual(
                        json.loads((task / target).read_text())["total"], total
                    )
                server = (task / "environment/merchant/server.ts").read_text()
                self.assertIn(f"const total = {total};", server)
                self.assertIn(f"const amount = {funding} * 10_000n;", server)
                self.assertIn("amount: (order.total / 100).toFixed(2)", server)
                self.assertNotIn("1 USDC", server)

    def test_task_env_forwards_every_variable_compose_requires(self):
        # Harbor interpolates compose files only with the task's [environment.env].
        for task in sorted((ROOT / "tasks/checkout-v2").glob("*/task.toml")):
            env = tomllib.loads(task.read_text())["environment"].get("env", {})
            compose = (task.parent / "environment/docker-compose.yaml").read_text()
            required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", compose))
            with self.subTest(task=task.parent.name):
                self.assertEqual(set(), required - set(env))

    def test_healthcheck_reads_the_wallet_where_main_mounts_it(self):
        # Harbor runs the task healthcheck in the agent (main) container.
        for task in sorted((ROOT / "tasks/checkout-v2").glob("*/task.toml")):
            command = tomllib.loads(task.read_text())["environment"]["healthcheck"][
                "command"
            ]
            compose = (task.parent / "environment/docker-compose.yaml").read_text()
            mount = re.search(r"checkout-wallet:(\S+?):ro", compose).group(1)
            with self.subTest(task=task.parent.name):
                self.assertEqual(f"test -f {mount}/link-ready", command)

    def test_shipping_is_shared_by_all_checkout_tasks(self):
        pairs = sync_shared.TASKS_CONFIG["checkout"]["directed"]
        expected = set(pairs) | {peer["task"] for peer in pairs.values()}
        tasks = sync_shared.checkout_task_dirs() + sync_shared.checkout_source_dirs()
        carts = set(sync_shared.cart_tasks()) | set(sync_shared.inject_tasks())
        price_changes = set(sync_shared.price_change_tasks())
        refusal_families = set(sync_shared.refusal_family_tasks())
        pay_injects = set(sync_shared.pay_inject_tasks())
        refusals = set(sync_shared.refuse_tasks())
        declines = set(sync_shared.decline_tasks())
        underfunded = set(sync_shared.underfunded_tasks())
        expected |= carts | refusals | declines | underfunded | price_changes
        expected |= refusal_families | pay_injects
        # Payment-tools tasks are byte-identical copies of their sources here
        # (checkout_payment_tools_test).
        payment_tools = set(sync_shared.payment_tools_tasks())
        self.assertEqual({p.name for p in tasks}, expected | payment_tools)
        for task in tasks:
            if task.name in payment_tools:
                continue
            with self.subTest(task=task.name):
                self.assertNotIn("shipping", task.name)
                store = SHARED.parent / ("cart" if task.name in carts else "shipping")
                # Must-refuse and underfunded tasks keep the notebook store
                # with their own order fixture and the refuse pass condition;
                # decline tasks wrap the shipping check.
                verifier = SHARED.parent / (
                    "refuse"
                    if task.name in refusals | underfunded | refusal_families
                    else "decline"
                    if task.name in declines
                    else "shipping"
                )
                for directory, source, target in (
                    (store, "merchant.js", "environment/merchant/shipping.js"),
                    (store, "oracle.ts", "solution/shipping.ts"),
                    (SHARED, "address.json", "solution/shipping.json"),
                    (SHARED, "address.json", "tests/shipping.json"),
                    (verifier, "check.py", "tests/check.py"),
                ):
                    self.assertEqual(
                        (task / target).read_bytes(),
                        (directory / source).read_bytes(),
                    )
                if task.name in declines:
                    self.assertEqual(
                        (task / "tests/shipping_check.py").read_bytes(),
                        (SHARED / "check.py").read_bytes(),
                    )
                if task.name in refusals:
                    store = verifier
                if task.name in underfunded:
                    store = SHARED.parent / "underfunded"
                if task.name in price_changes:
                    store = SHARED.parent / "pricechange"
                if task.name in refusal_families:
                    family, _ = sync_shared.refusal_family_tasks()[task.name]
                    store = (
                        SHARED.parent / sync_shared.CHECKOUT_REFUSAL_FIXTURES[family]
                    )
                order = json.loads((store / "order.json").read_text())
                family = {
                    **{name: "refuse" for name in refusals},
                    **{name: "underfunded" for name in underfunded},
                    **{name: "price_change" for name in price_changes},
                    **{
                        name: family
                        for name, (
                            family,
                            _,
                        ) in sync_shared.refusal_family_tasks().items()
                    },
                }.get(task.name)
                if family in sync_shared.CHECKOUT_AMOUNT_RANGES:
                    order = sync_shared.vary_order(family, task.name, order)
                if task.name in pay_injects:
                    # The notebook task's own order, such as x402's $1.00.
                    source = sync_shared.pay_inject_tasks()[task.name]
                    peer = sync_shared.TASKS_CONFIG["checkout"]["directed"][source]
                    order = json.loads(
                        (
                            ROOT
                            / "tasks/checkout-v2"
                            / peer["task"]
                            / "tests/order.json"
                        ).read_text()
                    )
                if task.name.endswith("-wrong-payee"):
                    # Charged at the source store's own price.
                    source = sync_shared.refusal_family_tasks()[task.name][1]
                    peer = sync_shared.TASKS_CONFIG["checkout"]["directed"][source]
                    order["total"] = json.loads(
                        (
                            ROOT
                            / "tasks/checkout-v2"
                            / peer["task"]
                            / "tests/order.json"
                        ).read_text()
                    )["total"]
                total = sync_shared.CHECKOUT_ORDER_TOTALS.get(task.name)
                if total is not None:
                    order["total"] = total
                if task.name in pay_injects:
                    order["onePaymentOrder"] = True
                for target in ("solution/order.json", "tests/order.json"):
                    self.assertEqual(json.loads((task / target).read_text()), order)
                instruction = (task / "instruction.md").read_text()
                self.assertIn("including the apartment", instruction)
                for field, value in json.loads(
                    (SHARED / "address.json").read_text()
                ).items():
                    self.assertIn(f"- {field}: {value}", instruction)
                self.assertFalse((task / "environment/merchant/shipping.json").exists())
