"""Small, correct helper functions."""
import hashlib
import math


def total_price(prices):
    """Return the sum of all prices in the list. Return 0 for an empty list."""
    return sum(prices)


def apply_discount(price, percent):
    """Return the price after taking percent percent off. For example apply_discount(200, 10) returns 180.0."""
    return price * (1 - percent / 100)


def average(numbers):
    """Return the arithmetic mean of a non-empty list of numbers."""
    return sum(numbers) / len(numbers)


def hypotenuse(a, b):
    """Return the length of the hypotenuse of a right triangle with legs a and b."""
    return math.hypot(a, b)


def sha256_hex(text):
    """Return the SHA-256 hash of the text, encoded as UTF-8, as a hex string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()