"""Small, correct helper functions."""
import hashlib
import json
import math
import re


def total_price(prices):
    """Return the sum of all prices in the list. Return 0 for an empty list."""
    return sum(prices)


def apply_discount(price, percent):
    """Return the price after taking `percent` percent off. For example apply_discount(200, 10) returns 180.0."""
    return price * (1 - percent / 100)


def average(numbers):
    """Return the arithmetic mean of a non-empty list of numbers."""
    return sum(numbers) / len(numbers)


def largest(numbers):
    """Return the largest number in a non-empty list."""
    return max(numbers)


def hypotenuse(a, b):
    """Return the length of the hypotenuse of a right triangle with legs a and b."""
    return math.hypot(a, b)


def slugify(text):
    """Return the text in lower case with runs of non-alphanumeric characters replaced by single hyphens."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def sha256_hex(text):
    """Return the SHA-256 hash of the text, encoded as UTF-8, as a hex string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_json(text):
    """Parse a JSON string and return the resulting Python value."""
    return json.loads(text)