"""Suggested photos are exposed only as validated, listed files of editable items."""

import json
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from server import photo_candidates
from tests import test_editor_document as editor_tests


class PhotoCandidatesTest(unittest.TestCase):
    setUp = editor_tests.EditorDocumentTest.setUp
    save = editor_tests.EditorDocumentTest.save
    published = editor_tests.EditorDocumentTest.published
    hosted_client = editor_tests.EditorDocumentTest.hosted_client
    commit = editor_tests.EditorDocumentTest.commit
    photo = editor_tests.EditorDocumentTest.photo

    def upload(self, picks=None, item="sample", **extra):
        folder = self.root / "photo-candidates" / item
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("pick-1.jpg", "pick-2.png", "image-1.webp", "unlisted.jpg"):
            (folder / name).write_bytes(name.encode())
        (folder / "picks.json").write_text(
            json.dumps(
                {
                    "item_id": item,
                    "link": "https://example.com/sample",
                    "picks": picks
                    or [
                        {"rank": 2, "file": "pick-2.png", "url": "https://cdn/2"},
                        {"rank": 1, "file": "pick-1.jpg", "url": "https://cdn/1"},
                    ],
                    "generated_at": "2026-12-11T01:04:46",
                }
                | extra
            )
        )
        return folder

    def candidates(self, client=None):
        response = (client or self.client).post("/api/editor/items/sample/open")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def asset(self, descriptor, name, client=None):
        return (client or self.client).get(
            "/api/editor/items/sample/asset/candidate",
            params={"baseline": descriptor["baseline"], "file": name},
        )

    def test_items_without_candidates_are_unchanged(self):
        descriptor = self.candidates()
        self.assertIsNone(descriptor["photo_candidates"])
        self.assertEqual(self.asset(descriptor, "pick-1.jpg").status_code, 404)

    def test_open_lists_ranked_picks_and_outlines_with_fetchable_files(self):
        self.upload(outlines=[{"sizes": ["Small"], "file": "image-1.webp"}])
        descriptor = self.candidates()
        candidates = descriptor["photo_candidates"]
        self.assertFalse(descriptor["revision"])
        self.assertEqual(
            [p["file"] for p in candidates["picks"]], ["pick-1.jpg", "pick-2.png"]
        )
        self.assertEqual(candidates["picks"][0]["source_url"], "https://cdn/1")
        self.assertEqual(candidates["outlines"][0]["sizes"], ["Small"])
        self.assertEqual(candidates["link"], "https://example.com/sample")
        url = urlsplit(candidates["outlines"][0]["url"])
        self.assertEqual(parse_qs(url.query)["file"], ["image-1.webp"])
        response = self.client.get(candidates["outlines"][0]["url"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"image-1.webp")
        self.assertEqual(self.asset(descriptor, "pick-2.png").content, b"pick-2.png")

    def test_only_listed_plain_file_names_are_served(self):
        folder = self.upload()
        (self.root / "photo-candidates/secret.jpg").write_bytes(b"secret")
        descriptor = self.candidates()
        for name in (
            "unlisted.jpg",
            "picks.json",
            "../secret.jpg",
            "..%2Fsecret.jpg",
            "/etc/passwd",
            "",
        ):
            self.assertEqual(self.asset(descriptor, name).status_code, 404, name)
        response = self.client.get(
            "/api/editor/items/sample/asset/candidate",
            params={"baseline": "0" * 64, "file": "pick-1.jpg"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertTrue((folder / "unlisted.jpg").is_file())

    def test_malformed_uploads_count_as_no_candidates(self):
        for picks, extra in [
            ([{"rank": 1, "file": "../sample.jpg"}], {}),
            ([{"rank": 1, "file": "pick-1.jpg/"}], {}),
            ([{"rank": 1, "file": "picks.json"}], {}),
            ([{"rank": 1, "file": "missing.jpg"}], {}),
            (None, {"item_id": "other"}),
            (None, {"outlines": [{"sizes": ["Small"], "file": "../x.png"}]}),
            (None, {"outlines": [{"sizes": [], "file": "pick-1.jpg"}]}),
        ]:
            with self.subTest(picks=picks, extra=extra):
                self.upload(picks, **extra)
                with self.assertLogs("server.photo_candidates", "WARNING"):
                    self.assertIsNone(self.candidates()["photo_candidates"])
        (self.root / "photo-candidates/sample/picks.json").write_text("{")
        with self.assertLogs("server.photo_candidates", "WARNING"):
            self.assertIsNone(self.candidates()["photo_candidates"])

    def test_item_ids_must_be_one_path_part(self):
        workspace = SimpleNamespace(work_dir=self.work)
        for item in ("", ".", "..", "a/b", "../sample"):
            self.assertIsNone(photo_candidates.directory(workspace, item), item)
        self.assertEqual(
            photo_candidates.directory(workspace, "a--b"),
            self.root / "photo-candidates/a--b",
        )
        self.assertEqual(
            self.client.post("/api/editor/items/missing/open").status_code, 404
        )

    def test_saved_items_still_list_candidates_for_the_editor_to_offer(self):
        self.published()
        self.upload()
        descriptor = self.candidates()
        self.assertTrue(descriptor["revision"])
        self.assertEqual(len(descriptor["photo_candidates"]["picks"]), 2)

    def test_hosted_access_follows_editor_claims_and_moderation(self):
        self.published()
        self.upload()
        alice = self.hosted_client("Alice")
        descriptor = self.candidates(alice)
        self.assertEqual(self.asset(descriptor, "pick-1.jpg", alice).status_code, 200)
        bob = self.hosted_client("Bob")
        self.assertEqual(bob.post("/api/editor/items/sample/open").status_code, 409)
        document = {k: descriptor[k] for k in ("baseline", "outlines")}
        response = self.commit(document, self.photo(document), client=alice)
        self.assertEqual(response.status_code, 200, response.text)
        # A pending submission is only editable, and its candidates visible, to reviewers.
        self.assertEqual(alice.post("/api/editor/items/sample/open").status_code, 403)
        moderator = self.hosted_client("Moderator", True)
        pending = self.candidates(moderator)
        self.assertTrue(pending["pending_review"])
        self.assertEqual(self.asset(pending, "pick-1.jpg", alice).status_code, 403)
        self.assertEqual(self.asset(pending, "pick-1.jpg", moderator).status_code, 200)
        alice.cookies.clear()
        self.assertEqual(self.asset(pending, "pick-1.jpg", alice).status_code, 401)


if __name__ == "__main__":
    unittest.main()
