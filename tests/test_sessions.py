import unittest

from sam_terminal.domain import Campaign
from sam_terminal.sessions import (
    cookie_name,
    new_token,
    read_cookie,
    session_cookie,
    token_hash,
)


class SessionTests(unittest.TestCase):
    def test_tokens_are_unique_and_only_hash_is_stable(self):
        a, b = new_token(), new_token()
        self.assertNotEqual(a, b)
        self.assertGreaterEqual(len(a), 32)
        self.assertEqual(token_hash(a), token_hash(a))
        self.assertNotEqual(token_hash(a), token_hash(b))

    def test_campaign_cookies_do_not_overlap(self):
        pilot = session_cookie(Campaign.PILOT, "secret")
        self.assertIn("HttpOnly", pilot)
        self.assertIn("Secure", pilot)
        self.assertIn("SameSite=Lax", pilot)
        self.assertEqual(read_cookie(pilot.split(";", 1)[0], Campaign.PILOT), "secret")
        self.assertIsNone(read_cookie(pilot.split(";", 1)[0], Campaign.MAIN))
        self.assertNotEqual(cookie_name(Campaign.PILOT), cookie_name(Campaign.MAIN))
