import unittest

from usage import featured_window, reset_countdown


class QuotaDisplayTests(unittest.TestCase):
    def test_claude_keeps_the_account_weekly_quota(self):
        weekly = ('Weekly', 17, None, None, False)
        fable = ('Fable Weekly', 26, None, None, False)
        self.assertEqual(featured_window(0, [fable, weekly]), weekly)
        self.assertIsNone(featured_window(0, [fable])[1])
        unknown_week = ('Weekly', None, None, None, False)
        self.assertEqual(featured_window(0, [unknown_week, fable]), unknown_week)

    def test_codex_preserves_the_most_used_fresh_window(self):
        weekly = ('Weekly', 63, None, None, False)
        session = ('Session', 87, None, None, False)
        self.assertEqual(featured_window(1, [weekly, session]), session)
        self.assertEqual(featured_window(1, [weekly, (*session[:4], True)]), weekly)

    def test_reset_units_and_unknown_or_expired_windows(self):
        as_of = 1_800_000_000
        for seconds, expected in [
            (2 * 86400 + 24 * 3600 + 23 * 60, 'Resets in 3d 23m'),
            (4 * 3600 + 12 * 60, 'Resets in 4h 12m'),
            (86400, 'Resets in 1d'),
            (1, 'Resets in 1m'),
            (0, 'Awaiting reset update'),
            (-60, 'Awaiting reset update'),
        ]:
            with self.subTest(seconds=seconds):
                self.assertEqual(reset_countdown(as_of + seconds, as_of), expected)
        self.assertEqual(reset_countdown(None, as_of), 'Reset time unknown')
