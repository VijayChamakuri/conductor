import unittest

from reverse import reverse


class ReverseTests(unittest.TestCase):
    def test_ab(self):
        self.assertEqual(reverse("ab"), "ba")
