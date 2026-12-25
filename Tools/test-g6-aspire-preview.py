"""Verify exact G-6 Aspire preview exceptions without qualifying a runtime."""

import unittest

from g6_current import hosting_preview_exclusions


class AspirePreviewTests(unittest.TestCase):
    def test_patch_admits_only_the_matching_keycloak_preview(self):
        self.assertEqual(
            {("Aspire.Hosting.Keycloak", "17.0.1-preview.1.26602.2")},
            hosting_preview_exclusions("17.0.1"),
        )
        self.assertEqual(
            {("Aspire.Hosting.Keycloak", "17.0.2-preview.1.26615.6")},
            hosting_preview_exclusions("17.0.2"),
        )

    def test_original_tuple_keeps_its_original_exception(self):
        self.assertEqual(
            {("Aspire.Hosting.Keycloak", "17.0.0-preview.1.26567.5")},
            hosting_preview_exclusions("17.0.0"),
        )

    def test_unreviewed_patches_have_no_exception(self):
        self.assertEqual(set(), hosting_preview_exclusions("17.0.3"))


if __name__ == "__main__":
    unittest.main()
