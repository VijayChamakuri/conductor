import unittest

from app import add


class PassToPass(unittest.TestCase):
    def test_returns_int(self) -> None:
        self.assertIsInstance(add(2, 2), int)


if __name__ == "__main__":
    unittest.main()
