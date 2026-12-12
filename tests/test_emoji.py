import unittest

import hotaru
from relay.emoji import set_premium, to_entities


class OutgoingEntityTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_premium, None)

    def test_expandable_and_explicitly_unexpanded_quotes(self):
        self.assertEqual(
            to_entities('<blockquote expandable="false">one</blockquote><blockquote expandable>𐍈<b>two</b></blockquote>'),
            (
                'one𐍈two',
                [
                    {'_': 'messageEntityBlockquote', 'offset': 0, 'length': 3},
                    {'_': 'messageEntityBold', 'offset': 5, 'length': 3},
                    {'_': 'messageEntityBlockquote', 'collapsed': True, 'offset': 3, 'length': 5},
                ],
            ),
        )

    def test_empty_quote_does_not_shift_collapsed_flag(self):
        self.assertEqual(
            to_entities('<blockquote expandable></blockquote><blockquote>ordinary</blockquote><blockquote expandable>last</blockquote>'),
            (
                'ordinarylast',
                [
                    {'_': 'messageEntityBlockquote', 'offset': 0, 'length': 8},
                    {'_': 'messageEntityBlockquote', 'collapsed': True, 'offset': 8, 'length': 4},
                ],
            ),
        )

    def test_premium_and_degraded_emoji_preserve_trimmed_quote(self):
        text = '<blockquote expandable><tg-emoji emoji-id="5258503720928288433">ℹ️</tg-emoji> </blockquote>'
        quote = {'_': 'messageEntityBlockquote', 'collapsed': True, 'offset': 0, 'length': 2}
        set_premium(True)
        self.assertEqual(
            to_entities(text),
            ('ℹ️', [{'_': 'messageEntityCustomEmoji', 'document_id': 5258503720928288433, 'offset': 0, 'length': 2}, quote]),
        )
        set_premium(False)
        self.assertEqual(
            to_entities(text),
            ('ℹ️', [{'_': 'messageEntityTextUrl', 'url': 'tg://emoji?id=5258503720928288433', 'offset': 0, 'length': 2}, quote]),
        )
