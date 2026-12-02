import unittest
from unittest.mock import patch, mock_open

from build_feed import notes_assets, preserve_richer_notes, public_detail_notes, validate_archive_assets, XIAOYUZHOU_ID
import json


class NotesTests(unittest.TestCase):
    def test_longer_plain_notes_cannot_remove_archived_assets(self):
        rich = '<p>Notes</p><a href="https://example.org/article">Read</a><img src="https://example.org/img">'
        target = dict(description=rich, content=rich)
        self.assertFalse(preserve_richer_notes(target, dict(description="Notes Read plus extra", content="Notes Read plus extra")))
        self.assertEqual(target["content"], rich)

    def test_can_add_link_to_slightly_shorter_notes(self):
        plain = "Same notes and original article."
        rich = 'Same notes and <a href="https://example.org/article">original article</a>'
        target = dict(description=plain, content=plain)
        self.assertTrue(preserve_richer_notes(target, dict(description=rich, content=rich)))
        self.assertIn(("a", "https://example.org/article"), notes_assets(target["description"]))

    def test_public_detail_uses_shownotes_instead_of_longer_description(self):
        eid = '012345678901234567890123'
        rich = '<a href="https://example.org/article">Article</a>'
        episode = dict(eid=eid, pid=XIAOYUZHOU_ID, show='ignored', shownotes=rich,
                       description='Plain description ' * 20)
        payload = json.dumps(dict(props=dict(pageProps=dict(episode=episode))))
        page = f'<script id="__NEXT_DATA__">{payload}</script>'.encode()
        with patch('urllib.request.urlopen', mock_open(read_data=page)):
            self.assertEqual(public_detail_notes(dict(url=f'https://example.org/{eid}'))['content'], rich)

    def test_publish_check_rejects_missing_link(self):
        rich = '<a href="https://example.org/article">Read</a>'
        old = dict(url='guid', description=rich, content=rich)
        new = dict(url='guid', description='Read', content=rich)
        with self.assertRaisesRegex(ValueError, 'Archived links'):
            validate_archive_assets([old], [new])


if __name__ == '__main__':
    unittest.main()
