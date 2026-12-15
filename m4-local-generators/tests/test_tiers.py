"""Memory tiers: tier choice from RAM, per-tier defaults, overrides, and the base -> turbo / megapixel rules.

    .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from localgen import config


class TierTests(unittest.TestCase):
    def setUp(self):
        # Ignore this machine's config.json and any LOCALGEN_* in the environment.
        self.file = {}
        patches = [mock.patch.object(config, "_file_config", lambda: dict(self.file)),
                   mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                                if not k.startswith("LOCALGEN_")}, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def ram(self, gb):
        os.environ["LOCALGEN_MEMORY_RAM_GB"] = str(gb)

    def test_auto_tier_from_ram(self):
        for gb, tier in [(16, "small"), (32, "small"), (36, "small"), (48, "medium"), (64, "medium"),
                         (96, "large"), (128, "large"), (192, "large")]:
            self.ram(gb)
            self.assertEqual(config.tier(), tier, gb)

    def test_budget_is_ram_minus_reserve(self):
        for gb, budget in [(32, 24), (64, 52), (128, 104)]:
            self.ram(gb)
            self.assertEqual(config.get("memory_budget_gb"), budget)

    def test_explicit_budget_wins(self):
        self.ram(32)
        self.file["memory_budget_gb"] = 20
        self.assertEqual(config.get("memory_budget_gb"), 20)

    def test_small_tier_defaults(self):
        self.ram(32)
        self.assertEqual(config.get("exclusive_engines"), "director,qwen-image")
        self.assertFalse(config.get("image_dequantize"))
        self.assertFalse(config.get("image_text_encoder_resident"))
        self.assertEqual(config.get("image_quant"), "Q4_K_M")
        self.assertEqual(config.get("director_quant"), "UD-IQ3_XXS")
        self.assertEqual(config.get("director_ctx"), 16384)

    def test_large_tier_is_plain_defaults(self):
        self.ram(128)
        self.assertEqual(config.get("exclusive_engines"), "")
        self.assertTrue(config.get("image_dequantize"))
        self.assertEqual(config.get("image_quant"), "")
        self.assertEqual(config.get("director_quant"), "UD-Q4_K_XL")

    def test_config_file_beats_tier(self):
        self.ram(32)
        self.file["image_force_turbo"] = False
        self.file["image_quant"] = "Q8_0"
        self.assertFalse(config.get("image_force_turbo"))
        self.assertEqual(config.get("image_quant"), "Q8_0")

    def test_forced_tier(self):
        self.ram(128)
        self.file["memory_tier"] = "small"
        self.assertEqual(config.tier(), "small")
        self.assertTrue(config.get("image_force_turbo"))

    def test_base_becomes_turbo_on_small(self):
        self.ram(32)
        model, note = config.resolve_image_model("base")
        self.assertEqual(model, "turbo")
        self.assertIn("turbo", note)
        self.assertEqual(config.resolve_image_model("turbo"), ("turbo", None))
        self.ram(128)
        self.assertEqual(config.resolve_image_model("base"), ("base", None))

    def test_megapixels(self):
        self.ram(32)
        self.assertEqual(config.resolve_megapixels(None), (0.6, None))
        mp, note = config.resolve_megapixels(1.5)
        self.assertEqual(mp, 0.75)
        self.assertIn("capped", note)
        self.ram(128)
        self.assertEqual(config.resolve_megapixels(None), (1.0, None))
        self.assertEqual(config.resolve_megapixels(1.5), (1.5, None))


class QuantPickTests(unittest.TestCase):
    def test_best_quant_across_snapshots(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d) / "models--o--r-GGUF" / "snapshots"
            old, new = snaps / "aaa", snaps / "bbb"
            old.mkdir(parents=True)
            (old / "m-Q8_0.gguf").write_bytes(b"")
            new.mkdir()
            (new / "m-Q4_K_M.gguf").write_bytes(b"")
            os.utime(old, (1, 1))  # older snapshot holds the better quant
            with mock.patch.object(config, "HUB", Path(d)):
                self.assertTrue(config.best_quant_file("o/r-GGUF", "m-*.gguf").endswith("m-Q8_0.gguf"))
                self.assertTrue(config.hub_file("o/r-GGUF", "m-Q4_K_M.gguf").endswith("m-Q4_K_M.gguf"))


if __name__ == "__main__":
    unittest.main()
