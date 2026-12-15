"""The director's system prompt: reference-image guidance only when references are attached (small directors copied
its example scene into unrelated briefs)."""

import unittest

from localgen.image import prompts as P


class PromptSystemTests(unittest.TestCase):
    def test_no_reference_guidance_without_references(self):
        s = P.prompt_system(False)
        self.assertNotIn("Reference images:", s)
        self.assertNotIn("knight", s)
        self.assertEqual(s, P.PROMPT_SYSTEM)

    def test_reference_guidance_with_references(self):
        s = P.prompt_system(True)
        self.assertIn("Reference images:", s)
        self.assertIn("name references as image 1", s)
        self.assertEqual(s, P.PROMPT_SYSTEM_REFS)

    def test_core_rules_in_both(self):
        for s in (P.PROMPT_SYSTEM, P.PROMPT_SYSTEM_REFS):
            for rule in (P.FULL_BLEED, P.ALPHA_PREFIX, P.TILE_FILL, "Output: a JSON object"):
                self.assertIn(rule, s)
            self.assertNotIn("{", s.replace('{"', ""))  # nothing left unformatted


if __name__ == "__main__":
    unittest.main()
