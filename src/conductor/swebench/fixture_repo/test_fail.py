import unittest

from app import add


class FailToPass(unittest.TestCase):
    def test_add(self) -> None:
        self.assertEqual(add(1, 1), 2)


if __name__ == "__main__":
    unittest.main()
