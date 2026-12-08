"""Generated merchants import only names their shared store module exports."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "tasks/checkout-bench-v1"
IMPORT = re.compile(r"import\s*\{([^}]*)\}\s*from\s*'\./shipping\.js'")
EXPORT = re.compile(r"^export\s+(?:async\s+)?(?:const|let|function)\s+(\w+)", re.M)


class MerchantImportsTest(unittest.TestCase):
    def test_shipping_imports_resolve(self):
        checked = 0
        for server in sorted(SUITE.glob("*/environment/merchant/server.*")):
            shipping = server.with_name("shipping.js")
            names = {
                name.split(" as ")[0].strip()
                for match in IMPORT.finditer(server.read_text())
                for name in match.group(1).split(",")
                if name.strip()
            }
            if not names:
                continue
            exported = set(EXPORT.findall(shipping.read_text()))
            with self.subTest(task=server.parts[-4]):
                self.assertEqual(set(), names - exported)
            checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
