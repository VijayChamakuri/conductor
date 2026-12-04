import unittest

from add import add


class AddTests(unittest.TestCase):
    def test_two_and_three(self):
        self.assertEqual(add(2, 3), 5)
