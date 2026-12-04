import unittest

from slice import first_n


class SliceTests(unittest.TestCase):
    def test_two(self):
        self.assertEqual(first_n([1, 2, 3], 2), [1, 2])
