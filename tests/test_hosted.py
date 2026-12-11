import json
import os
import shutil
import ssl
import sys
import tempfile
import threading
import time
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch

import numpy as np
import uvicorn
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from server import create_app
from server.hosted import ClaimError, HostedStore, PublicQueue, QueueError
from server.models import ReviewState
from server.workspace import Workspace


def png_bytes(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class HostedAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.input_dir = self.root / "images"
        self.work_dir = self.root / "work"
        self.dataset_dir = self.root / "dataset"
        self.pending_dir = self.root / "pending"
        self.input_dir.mkdir()
        self.work_dir.mkdir()
        source = Image.new("RGB", (32, 24), "white")
        source.save(self.input_dir / "sample.jpg")
        item_dir = self.work_dir / "sample"
        item_dir.mkdir()
        source.save(item_dir / "source.png")
        alpha = np.zeros((24, 32, 4), dtype=np.uint8)
        alpha[4:20, 6:26, :3] = 100
        alpha[4:20, 6:26, 3] = 255
        Image.fromarray(alpha).save(item_dir / "rembg.png")
        self.catalog = self.root / "products.json"
        self.catalog.write_text(
            json.dumps(
                [
                    {
                        "id": 1,
                        "n": "Sample",
                        "vn": "Vendor",
                        "pt": "Type",
                        "pic": "images/sample.jpg",
                        "sp": "Dragon",
                        "tags": ["knot"],
                        "feat": {"sc": True},
                        "sz": {
                            "wl": "Knot",
                            "s": [
                                {
                                    "sl": "One size",
                                    "ShortLabel": "OS",
                                    "len": 6,
                                }
                            ],
                        },
                    }
                ]
            )
        )
        self.store = HostedStore(self.root / "state.sqlite3")
        self.app = create_app(
            self.input_dir,
            self.work_dir,
            self.catalog,
            dataset_dir=self.dataset_dir,
            hosted_store=self.store,
            pending_dir=self.pending_dir,
            secure_cookies=False,
        )

    def tearDown(self) -> None:
        self.app.state.comparison.close()
        self.temp.cleanup()

    def login(self, name: str, reviewer: bool = False) -> TestClient:
        token = self.store.create_invite(name, reviewer)
        client = TestClient(self.app)
        landing = client.get(f"/invite/{token}")
        self.assertIn("Accept invitation", landing.text)
        self.assertIn("CC0 1.0 Universal", landing.text)
        self.assertIn("Only submit material you have the right", landing.text)
        response = client.post(f"/invite/{token}", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(client.post(f"/invite/{token}").status_code, 400)
        return client

    def public_proof(self, client: TestClient) -> str:
        fake_rembg = types.ModuleType("rembg")
        fake_rembg.new_session = lambda model, sess_opts: object()
        fake_rembg.remove = lambda data, session: data
        ticket = client.post("/api/public/queue").json()["ticket"]
        client.post("/api/public/queue/status", json={"ticket": ticket})
        image = png_bytes(Image.new("RGBA", (12, 10), (100, 50, 20, 255)))
        with patch.dict(sys.modules, {"rembg": fake_rembg}):
            response = client.post(
                "/api/public/rembg",
                data={"ticket": ticket},
                files={"image": ("private.png", image, "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        return response.headers["x-archive-token"]

    def test_comparison_batches_publications_and_refreshes_catalog_changes(self) -> None:
        client = TestClient(self.app)
        workspace = self.app.state.workspace
        outline = self.root / "outline.svg"
        outline.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<line id="main-length" x1="0" y1="1" x2="0" y2="0"/>'
            '</svg>'
        )
        with patch.object(
            workspace, "catalog_records", wraps=workspace.catalog_records
        ) as records:
            workspace.publish("sample", ReviewState(rating="good"), outline)
            workspace.publish(
                "sample", ReviewState(rating="bad_perspective"), outline
            )
            self.assertEqual(records.call_count, 0)
            self.assertEqual(client.get("/api/comparison/products").json()["products"], [])
            snapshot = self.app.state.comparison
            snapshot.delay = 0.01
            snapshot.schedule()
            snapshot.start()
            with snapshot.condition:
                self.assertTrue(snapshot.condition.wait_for(lambda: snapshot.deadline is None, timeout=2))
            response = client.get("/api/comparison/products")
            self.assertEqual(response.json()["products"][0]["rating"], "bad_perspective")
            self.assertEqual(
                client.get(
                    "/api/comparison/products",
                    headers={"If-None-Match": response.headers["etag"]},
                ).status_code,
                304,
            )
            self.assertEqual(records.call_count, 1)

            catalog = json.loads(self.catalog.read_text())
            catalog[0]["n"] = "Renamed Sample"
            upgraded = self.root / "products_v8.json"
            upgraded.write_text(json.dumps(catalog))
            workspace.load_catalog(upgraded)
            workspace.dataset_changed()
            with snapshot.condition:
                self.assertTrue(snapshot.condition.wait_for(lambda: snapshot.deadline is None, timeout=2))
            self.assertEqual(
                client.get("/api/comparison/products").json()["products"][0]["n"],
                "Renamed Sample",
            )
            workspace.unpublish("sample")
            with snapshot.condition:
                self.assertTrue(snapshot.condition.wait_for(lambda: snapshot.deadline is None, timeout=2))
            self.assertEqual(client.get("/api/comparison/products").json()["products"], [])
            self.assertEqual(records.call_count, 3)

    def test_unavailable_catalog_image_keeps_claim_for_manual_replacement(self) -> None:
        (self.input_dir / "sample.jpg").unlink()
        shutil.rmtree(self.work_dir / "sample")
        workspace = self.app.state.workspace
        workspace.image_base_url = "https://images.example/"
        alice = self.login("Alice")
        certificate_error = ssl.SSLCertVerificationError(
            ssl.SSL_ERROR_SSL, "certificate has expired"
        )

        with patch(
            "server.workspace.urlopen", side_effect=URLError(certificate_error)
        ):
            prepared = alice.post("/api/items/sample/prepare")

        self.assertEqual(prepared.status_code, 200, prepared.text)
        self.assertTrue(prepared.json()["source_unavailable"])
        self.assertTrue(prepared.json()["certificate_error"])
        self.assertIsNotNone(prepared.json()["claim_expires_at"])
        self.assertEqual(self.store.claims()["sample"]["name"], "Alice")

        fake_rembg = types.ModuleType("rembg")
        fake_rembg.new_session = lambda model, sess_opts: object()
        fake_rembg.remove = lambda data, session: data
        with patch.dict(sys.modules, {"rembg": fake_rembg}):
            alternative = alice.post(
                "/api/items/sample/alternative",
                files={
                    "image": (
                        "manual.png",
                        png_bytes(Image.new("RGBA", (12, 10), "white")),
                        "image/png",
                    )
                },
            )
        self.assertEqual(alternative.status_code, 200, alternative.text)
        self.assertTrue(alternative.json()["item"]["has_alternative"])

    def test_invites_claims_submission_and_approval(self) -> None:
        anonymous = TestClient(self.app)
        landing = anonymous.get("/")
        self.assertIn("Create an outline from a photo", landing.text)
        self.assertLess(
            landing.text.index("Have questions"),
            landing.text.index('id="upload-form"'),
        )
        self.assertEqual(landing.headers["cache-control"], "no-store")
        self.assertEqual(anonymous.get("/static/public.css").status_code, 200)
        self.assertEqual(anonymous.get("/static/public.js").status_code, 200)
        self.assertEqual(anonymous.get("/static/metadata.css").status_code, 200)
        self.assertEqual(anonymous.get("/static/metadata.js").status_code, 200)
        options = anonymous.get("/api/public/metadata-options").json()
        self.assertEqual(options["product_types"], ["Type"])
        self.assertEqual(options["features"], ["sc"])
        self.assertEqual(options["tags"], ["knot"])
        self.assertEqual(
            options["size_labels"],
            [{"label": "One size", "short_label": "OS"}],
        )
        self.assertEqual(
            anonymous.get("/editor", follow_redirects=False).status_code, 303
        )
        self.assertEqual(
            anonymous.get("/stats", follow_redirects=False).status_code, 303
        )
        self.assertEqual(anonymous.get("/api/items").status_code, 401)
        self.assertEqual(anonymous.get("/compare").status_code, 200)
        for asset in ("nav.css", "nav.js", "select.css", "compare-share.js"):
            self.assertEqual(anonymous.get(f"/static/{asset}").status_code, 200)
        comparison = anonymous.get("/api/comparison/products")
        self.assertEqual(comparison.status_code, 200)
        self.assertEqual(
            comparison.headers["cache-control"],
            "public, no-cache",
        )
        self.assertEqual(
            anonymous.get(
                "/api/comparison/outlines/missing.svg?v=1"
            ).status_code,
            404,
        )
        self.assertEqual(anonymous.post("/api/comparison/reload").status_code, 401)
        self.assertEqual(
            anonymous.post("/api/community/anything/metadata", json={}).status_code,
            401,
        )

        alice = self.login("Alice")
        bob = self.login("Bob")
        moderator = self.login("Moderator", reviewer=True)
        self.assertEqual(alice.get("/api/session").json()["user"]["name"], "Alice")
        self.assertIn("canvas", alice.get("/editor").text)
        self.assertEqual(alice.get("/review").status_code, 404)
        self.assertEqual(alice.get("/moderate").status_code, 403)
        self.assertEqual(moderator.get("/moderate").status_code, 200)
        self.assertEqual(alice.get("/stats").status_code, 200)
        self.assertEqual(alice.get("/compare").status_code, 200)
        self.assertEqual(alice.post("/api/comparison/reload").status_code, 403)
        self.assertEqual(moderator.post("/api/comparison/reload").status_code, 204)

        item = alice.get("/api/items").json()["items"][0]
        self.assertEqual(item["workflow_status"], "never_worked")
        self.assertIsNone(item["last_opened_at"])
        selected = alice.post("/api/prefetch", json={"item_ids": ["sample"]})
        self.assertEqual(selected.json(), {"selected": 1})
        prepared = alice.post("/api/items/sample/prepare")
        self.assertEqual(prepared.status_code, 200, prepared.text)
        self.assertIsNotNone(prepared.json()["claim_expires_at"])
        self.assertIsNotNone(
            alice.get("/api/items").json()["items"][0]["last_opened_at"]
        )
        self.assertEqual(alice.get("/api/items/sample/file/source").status_code, 200)
        self.assertEqual(bob.get("/api/items/sample/file/source").status_code, 409)
        conflict = bob.post("/api/items/sample/prepare")
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertIn("Alice", conflict.json()["detail"])
        self.assertEqual(bob.post("/api/items/sample/claim").status_code, 409)
        self.assertEqual(self.store.claims()["sample"]["name"], "Alice")
        self.assertEqual(
            alice.post("/api/items/sample/claim").status_code,
            200,
        )

        state = {
            "status": "done",
            "rating": "good",
            "alpha_threshold": 128,
            "main_length": {"start": [8, 18], "end": [22, 5]},
        }
        download_metadata = {
            "submission_version": 1,
            "catalog_id": 1,
            "vendor": "Vendor",
            "product_type": "Type",
            "name": "Sample",
            "species": "Dragon",
            "quality": "good",
            "source": "catalog",
            "tags": ["knot"],
            "features": ["sc"],
            "sizes": [
                {
                    "label": "One size",
                    "short_label": "OS",
                    "length": 6,
                    "widest_label": "Knot",
                    "unit": "in",
                }
            ],
        }
        downloaded = alice.post(
            "/api/items/sample/save",
            data={
                "state_json": json.dumps(state),
                "download_only": "true",
                "metadata_json": json.dumps(download_metadata),
            },
        )
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        with zipfile.ZipFile(BytesIO(downloaded.content)) as archive:
            self.assertEqual(set(archive.namelist()), {"metadata.json", "outline.svg"})
            archived_metadata = json.loads(archive.read("metadata.json"))
        self.assertEqual(archived_metadata["tags"], ["knot"])
        self.assertEqual(archived_metadata["sizes"][0]["widest_label"], "Knot")
        self.assertIn("sample", self.store.claims())
        submitted = alice.post(
            "/api/items/sample/save",
            data={"state_json": json.dumps(state)},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertTrue(submitted.json()["pending_review"])
        self.assertTrue((self.work_dir / "sample/source.png").is_file())
        self.assertTrue((self.work_dir / "sample/rembg.png").is_file())
        self.assertFalse((self.work_dir / "sample/metadata.json").exists())
        self.assertTrue((self.pending_dir / "sample/metadata.json").exists())
        self.assertTrue((self.pending_dir / "sample/outline.svg").exists())
        self.assertEqual(
            alice.get("/api/submissions/sample/outline.svg").status_code, 403
        )
        self.assertEqual(
            moderator.get("/api/submissions/sample/outline.svg").status_code, 200
        )
        self.assertFalse(
            (self.dataset_dir / "vendor/type/sample/metadata.json").exists()
        )
        self.assertEqual(bob.post("/api/items/sample/prepare").status_code, 409)
        summary = alice.get("/api/stats").json()["summary"]
        self.assertEqual(
            (
                summary["never_worked"],
                summary["pending_review"],
                summary["in_catalog"],
            ),
            (0, 1, 0),
        )

        pending = moderator.get("/api/moderation/submissions")
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertEqual(pending.json()["submissions"][0]["contributor"], "Alice")
        outline_url = pending.json()["submissions"][0]["outline_url"]
        preview = moderator.get(outline_url)
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_root = ET.fromstring(preview.content)
        preview_line = next(
            element
            for element in preview_root.iter()
            if element.get("id") == "main-length"
        )
        self.assertEqual(preview_line.get("display"), "inline")
        self.assertTrue(
            any(
                element.get("id") == "main-length-tip"
                for element in preview_root.iter()
            )
        )
        stored_line = next(
            element
            for element in ET.parse(self.pending_dir / "sample/outline.svg")
            .getroot()
            .iter()
            if element.get("id") == "main-length"
        )
        self.assertEqual(stored_line.get("display"), "none")
        snapshot = self.app.state.comparison
        snapshot.delay = 0.01
        snapshot.start()
        previous_comparison = moderator.get("/api/comparison/products")
        self.assertEqual(previous_comparison.json()["products"], [])
        approved = moderator.post(
            "/api/moderation/submissions/sample/approve?rating=bad_perspective"
        )
        self.assertEqual(approved.status_code, 204, approved.text)
        with snapshot.condition:
            self.assertTrue(snapshot.condition.wait_for(lambda: snapshot.deadline is None, timeout=2))
        comparison = moderator.get(
            "/api/comparison/products",
            headers={"If-None-Match": previous_comparison.headers["etag"]},
        )
        self.assertEqual(comparison.status_code, 200)
        product = comparison.json()["products"][0]
        self.assertEqual(product["n"], "Sample")
        self.assertEqual(product["rating"], "bad_perspective")
        self.assertEqual(moderator.get(product["svg_url"]).status_code, 200)
        record = json.loads(
            (self.dataset_dir / "vendor/type/sample/metadata.json").read_text()
        )
        self.assertEqual(
            set(record), {"schema_version", "catalog_id", "quality", "source"}
        )
        self.assertEqual(record["quality"], "bad_perspective")
        self.assertTrue((self.dataset_dir / "vendor/type/sample/outline.svg").exists())
        self.assertFalse((self.pending_dir / "sample").exists())
        item = alice.get("/api/items").json()["items"][0]
        self.assertEqual(item["workflow_status"], "in_catalog")
        self.assertIn("show_length=true", item["svg_url"])
        catalog_preview = ET.fromstring(alice.get(item["svg_url"]).content)
        catalog_line = next(
            element
            for element in catalog_preview.iter()
            if element.get("id") == "main-length"
        )
        self.assertEqual(catalog_line.get("display"), "inline")
        self.assertEqual(catalog_line.get("stroke"), "#0440db")
        published_line = next(
            element
            for element in ET.parse(self.dataset_dir / "vendor/type/sample/outline.svg")
            .getroot()
            .iter()
            if element.get("id") == "main-length"
        )
        self.assertEqual(published_line.get("display"), "none")
        summary = alice.get("/api/stats").json()["summary"]
        self.assertEqual(
            (
                summary["never_worked"],
                summary["pending_review"],
                summary["in_catalog"],
            ),
            (0, 0, 1),
        )

        cached_rembg = (self.work_dir / "sample/rembg.png").read_bytes()
        with patch.object(
            self.app.state.workspace,
            "remove_background",
            side_effect=AssertionError("re-review should reuse the cached mask"),
        ):
            rereview = alice.post("/api/items/sample/rereview")
            self.assertEqual(rereview.status_code, 200, rereview.text)
            reopened = alice.post("/api/items/sample/prepare")
            self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            (self.work_dir / "sample/.revision-original/rembg.png").read_bytes(), cached_rembg
        )
        released = alice.post("/api/items/sample/release")
        self.assertEqual(released.status_code, 204, released.text)
        self.assertTrue((self.work_dir / "sample/source.png").is_file())
        self.assertTrue((self.work_dir / "sample/rembg.png").is_file())
        self.assertFalse((self.work_dir / "sample/metadata.json").exists())

    def test_moderator_can_override_catalog_rating_to_unusable(self) -> None:
        alice = self.login("Alice")
        moderator = self.login("Moderator", reviewer=True)
        self.assertEqual(alice.post("/api/items/sample/prepare").status_code, 200)
        submitted = alice.post(
            "/api/items/sample/save",
            data={
                "state_json": json.dumps(
                    {
                        "status": "done",
                        "rating": "good",
                        "alpha_threshold": 128,
                        "main_length": {"start": [8, 18], "end": [22, 5]},
                    }
                )
            },
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertTrue((self.pending_dir / "sample/outline.svg").is_file())

        invalid = moderator.post(
            "/api/moderation/submissions/sample/approve?rating=unknown"
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        approved = moderator.post(
            "/api/moderation/submissions/sample/approve?rating=unusable"
        )
        self.assertEqual(approved.status_code, 204, approved.text)
        record_dir = self.dataset_dir / "vendor/type/sample"
        self.assertEqual(
            json.loads((record_dir / "metadata.json").read_text())["quality"],
            "unusable",
        )
        self.assertFalse((record_dir / "outline.svg").exists())

    def test_abandoned_alternative_upload_is_deleted(self) -> None:
        alice = self.login("Alice")
        self.assertEqual(alice.post("/api/items/sample/prepare").status_code, 200)
        alternative = png_bytes(Image.new("RGB", (20, 16), "black"))
        masked = png_bytes(Image.new("RGBA", (20, 16), (0, 0, 0, 255)))
        with patch.object(
            self.app.state.workspace, "remove_background", return_value=masked
        ):
            uploaded = alice.post(
                "/api/items/sample/alternative",
                files={"image": ("alternative.png", alternative, "image/png")},
            )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        self.assertTrue((self.work_dir / "sample/alternative.png").is_file())
        self.assertEqual(alice.post("/api/items/sample/release").status_code, 204)
        self.assertFalse((self.work_dir / "sample").exists())

    def test_hosted_prefetch_is_fair_and_lru_protects_claims(self) -> None:
        root = self.root / "multi"
        input_dir = root / "images"
        work_dir = root / "work"
        dataset_dir = root / "dataset"
        pending_dir = root / "pending"
        input_dir.mkdir(parents=True)
        catalog_path = root / "products.json"
        catalog_path.write_text(
            json.dumps(
                [
                    {
                        "id": index,
                        "n": f"Item {index}",
                        "vn": "Vendor",
                        "pt": "Type",
                        "pic": f"images/item-{index}.png",
                    }
                    for index in range(6)
                ]
            )
        )
        for index in range(6):
            path = input_dir / f"item-{index}.png"
            Image.new("RGB", (8, 8), "white").save(path)
            os.utime(path, ns=(index + 1, index + 1))

        store = HostedStore(root / "state.sqlite3")
        workspace = Workspace(
            input_dir,
            work_dir,
            catalog_path,
            "https://images.example/",
            dataset_dir,
            store,
            pending_dir,
        )
        _, alice = store.redeem_invite(store.create_invite("Alice"))
        _, bob = store.redeem_invite(store.create_invite("Bob"))
        workspace.select_prefetch(alice.id, ["item-0", "item-1", "item-2"])
        workspace.select_prefetch(bob.id, ["item-3", "item-4", "item-5"])
        store.acquire_claim("item-1", bob)
        store.put_submission(
            "item-4",
            alice,
            "catalog",
            ReviewState(status="done", rating="unusable").model_dump_json(),
        )
        self.assertEqual(
            workspace._prefetch_window(),
            ["item-0", "item-3", "item-2", "item-5"],
        )

        workspace.select_prefetch(alice.id, [])
        workspace.select_prefetch(bob.id, [])
        with patch("server.workspace.PREFETCH_CACHE_LIMIT", 2):
            workspace._prune_catalog_cache()
        remaining = {
            item_id
            for item_id, path in workspace.catalog_sources.items()
            if path.exists()
        }
        self.assertEqual(remaining, {"item-1", "item-5"})

    def test_signed_in_independent_product_can_be_moderated(self) -> None:
        guest = TestClient(self.app)
        alice = self.login("Alice")
        moderator = self.login("Moderator", reviewer=True)
        mask = np.zeros((24, 32, 4), dtype=np.uint8)
        mask[4:20, 6:26] = 255
        image = png_bytes(Image.new("RGB", (32, 24), "white"))
        metadata = {
            "submission_version": 1,
            "vendor": "Example Maker",
            "product_type": "Type",
            "name": "Independent Product",
            "product_url": None,
            "species": "Dragon",
            "quality": "good",
            "source": "contributor_photo",
            "tags": ["knot"],
            "features": ["sc"],
            "sizes": [],
            "notes": None,
        }
        request = {
            "data": {"metadata_json": json.dumps(metadata)},
            "files": {
                "mask": ("mask.png", png_bytes(Image.fromarray(mask)), "image/png"),
                "source": ("source.png", image, "image/png"),
            },
        }
        self.assertEqual(guest.post("/api/public/submit", **request).status_code, 401)
        submitted = alice.post("/api/public/submit", **request)
        self.assertEqual(submitted.status_code, 200, submitted.text)
        item_id = submitted.json()["item_id"]
        self.assertEqual(self.store.submission(item_id)["kind"], "independent")
        self.assertTrue((self.pending_dir / item_id / "alternative.png").is_file())

        listing = moderator.get("/api/moderation/submissions").json()["submissions"]
        independent = next(item for item in listing if item["item_id"] == item_id)
        self.assertEqual(independent["kind"], "independent")
        self.assertEqual(independent["products"][0]["name"], "Independent Product")
        unsupported = moderator.post(
            f"/api/moderation/submissions/{item_id}/approve?rating=unusable"
        )
        self.assertEqual(unsupported.status_code, 400, unsupported.text)
        approved = moderator.post(
            f"/api/moderation/submissions/{item_id}/approve?rating=bad_perspective"
        )
        self.assertEqual(approved.status_code, 204, approved.text)
        record_path = (
            self.dataset_dir / "example-maker/type/independent-product/metadata.json"
        )
        record = json.loads(record_path.read_text())
        self.assertEqual(record["quality"], "bad_perspective")
        self.assertIsNone(record["catalog_id"])
        self.assertEqual(record["record_id"], f"community:{item_id}")
        self.assertEqual(record["species"], "Dragon")
        self.assertEqual(record["features"], ["sc"])
        self.assertTrue(record_path.with_name("outline.svg").is_file())

        record_id = record["record_id"]
        listed = next(
            item
            for item in alice.get("/api/items").json()["items"]
            if item["id"] == record_id
        )
        self.assertTrue(listed["independent"])
        original_outline = record_path.with_name("outline.svg").read_bytes()
        updated_metadata = {
            **metadata,
            "catalog_id": None,
            "name": "Renamed Product",
        }
        update = alice.post(
            f"/api/community/{record_id}/metadata", json=updated_metadata
        )
        self.assertEqual(update.status_code, 200, update.text)
        update_id = update.json()["item_id"]
        pending_update = next(
            item
            for item in moderator.get("/api/moderation/submissions").json()[
                "submissions"
            ]
            if item["item_id"] == update_id
        )
        self.assertEqual(pending_update["kind"], "independent_update")
        self.assertIsNone(pending_update["source_url"])
        approved = moderator.post(f"/api/moderation/submissions/{update_id}/approve")
        self.assertEqual(approved.status_code, 204, approved.text)
        renamed_path = (
            self.dataset_dir / "example-maker/type/renamed-product/metadata.json"
        )
        self.assertEqual(json.loads(renamed_path.read_text())["record_id"], record_id)
        self.assertEqual(
            renamed_path.with_name("outline.svg").read_bytes(), original_outline
        )
        self.assertFalse(record_path.exists())

    def test_public_queue_processes_without_persistent_job_state(self) -> None:
        fake_rembg = types.ModuleType("rembg")
        fake_rembg.new_session = lambda model, sess_opts: object()
        fake_rembg.remove = lambda data, session: data
        client = TestClient(self.app)
        queued = client.post("/api/public/queue")
        self.assertEqual(queued.status_code, 200, queued.text)
        ticket = queued.json()["ticket"]
        ready = client.post("/api/public/queue/status", json={"ticket": ticket})
        self.assertEqual(ready.json()["status"], "ready")
        image = png_bytes(Image.new("RGBA", (12, 10), (100, 50, 20, 255)))
        with patch.dict(sys.modules, {"rembg": fake_rembg}):
            response = client.post(
                "/api/public/rembg",
                data={"ticket": ticket},
                files={"image": ("private.png", image, "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        with Image.open(BytesIO(response.content)) as returned, Image.open(
            BytesIO(image)
        ) as uploaded:
            self.assertEqual(returned.tobytes(), uploaded.tobytes())
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertTrue(response.headers["x-archive-token"])
        expired = client.post("/api/public/queue/status", json={"ticket": ticket})
        self.assertEqual(expired.status_code, 404)
        self.assertEqual(list(self.root.rglob("private.png")), [])

    def test_public_processing_downscales_large_photos(self) -> None:
        from server.background_removal import MAX_PHOTO_SIDE

        fake_rembg = types.ModuleType("rembg")
        fake_rembg.new_session = lambda model, sess_opts: object()
        fake_rembg.remove = lambda data, session: data
        client = TestClient(self.app)
        ticket = client.post("/api/public/queue").json()["ticket"]
        client.post("/api/public/queue/status", json={"ticket": ticket})
        upload = BytesIO()
        Image.new("RGB", (MAX_PHOTO_SIDE, MAX_PHOTO_SIDE * 2)).save(upload, "JPEG")
        with patch.dict(sys.modules, {"rembg": fake_rembg}):
            response = client.post(
                "/api/public/rembg",
                data={"ticket": ticket},
                files={"image": ("large.jpg", upload.getvalue(), "image/jpeg")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        with Image.open(BytesIO(response.content)) as returned:
            self.assertEqual(returned.size, (MAX_PHOTO_SIDE // 2, MAX_PHOTO_SIDE))

    def test_public_archive_rejects_masks_larger_than_processed_photos(self) -> None:
        from server.background_removal import MAX_PHOTO_SIDE

        client = TestClient(self.app)
        mask = Image.new("RGBA", (MAX_PHOTO_SIDE + 1, 8), (0, 0, 0, 255))
        response = client.post(
            "/api/public/archive",
            data={"proof": self.public_proof(client), "metadata_json": "{}"},
            files={"mask": ("mask.png", png_bytes(mask), "image/png")},
        )
        self.assertEqual(response.status_code, 413, response.text)

    def test_public_archive_contains_guest_metadata_and_aligned_svg(self) -> None:
        mask = np.zeros((24, 32, 4), dtype=np.uint8)
        mask[4:20, 6:26] = 255
        metadata = {
            "submission_version": 1,
            "vendor": "Example Maker",
            "product_type": "Type",
            "name": "Example Product",
            "product_url": "https://example.com/product",
            "species": "Dragon",
            "quality": "good",
            "source": "contributor_photo",
            "tags": ["knot"],
            "features": ["sc"],
            "sizes": [
                {
                    "label": "One size",
                    "short_label": "OS",
                    "price": 50,
                    "length": 15,
                    "circumference": 10,
                    "widest_circumference": 12,
                    "widest_label": "Knot",
                    "unit": "cm",
                }
            ],
            "notes": "Guest submission",
        }
        client = TestClient(self.app)
        first_proof = self.public_proof(client)
        missing_line = client.post(
            "/api/public/archive",
            data={"proof": first_proof, "metadata_json": json.dumps(metadata)},
            files={"mask": ("mask.png", png_bytes(Image.fromarray(mask)), "image/png")},
        )
        self.assertEqual(missing_line.status_code, 400, missing_line.text)
        self.assertIn("usable-length line", missing_line.json()["detail"])

        proof = self.public_proof(client)
        response = client.post(
            "/api/public/archive",
            data={
                "proof": proof,
                "metadata_json": json.dumps(metadata),
                "main_length_json": json.dumps({"start": [8, 18], "end": [22, 5]}),
            },
            files={"mask": ("mask.png", png_bytes(Image.fromarray(mask)), "image/png")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            self.assertEqual(set(archive.namelist()), {"metadata.json", "outline.svg"})
            archived_metadata = json.loads(archive.read("metadata.json"))
            svg = ET.fromstring(archive.read("outline.svg"))
        self.assertEqual(archived_metadata["vendor"], "Example Maker")
        self.assertEqual(archived_metadata["sizes"][0]["unit"], "in")
        self.assertAlmostEqual(
            archived_metadata["sizes"][0]["length"], metadata["sizes"][0]["length"] / 2.54
        )
        self.assertEqual(archived_metadata["features"], ["sc"])
        self.assertIsNotNone(
            next(
                (element for element in svg.iter() if element.get("id") == "outline"),
                None,
            )
        )
        self.assertIsNotNone(
            next(
                (
                    element
                    for element in svg.iter()
                    if element.get("id") == "main-length"
                ),
                None,
            )
        )
        reused = client.post(
            "/api/public/archive",
            data={"proof": proof, "metadata_json": json.dumps(metadata)},
            files={"mask": ("mask.png", png_bytes(Image.fromarray(mask)), "image/png")},
        )
        self.assertEqual(reused.status_code, 403)
        # Two photos processed, one archive downloaded; failed downloads don't count.
        (counts,) = self.store.usage().values()
        self.assertEqual(counts, {"guest_processed": 2, "guest_downloaded": 1})

    def test_usage_counts_only_anonymous_daily_totals(self) -> None:
        from server.cli import print_usage

        guest = TestClient(self.app)
        for body in (
            {"event": "home_opened"},
            {"event": "home_compare_clicked"},
            {"event": "photo_submitted"},
            {"event": "compare_opened"},
            {"event": "outlines_added", "count": 3},
            {"event": "outlines_added"},
        ):
            self.assertEqual(guest.post("/api/public/usage", json=body).status_code, 204)
        for body in (
            {"event": "guest_processed"},  # counted by the server, not reported
            {"event": "unknown"},
            {"event": "outlines_added", "count": 0},
            {"event": "outlines_added", "count": 501},
        ):
            self.assertEqual(guest.post("/api/public/usage", json=body).status_code, 422)
        contributor = self.login("alice")
        contributor.post("/api/public/usage", json={"event": "compare_opened"})
        guest.post(
            "/api/public/usage", json={"event": "home_opened"}, headers={"X-Smoke-Check": "1"}
        )

        usage = self.store.usage()
        self.assertEqual(
            list(usage.values()),
            [
                {
                    "home_opened": 1,
                    "home_compare_clicked": 1,
                    "photo_submitted": 1,
                    "compare_opened": 1,
                    "outlines_added": 4,
                }
            ],
        )
        with self.store.connect() as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(usage)")]
        self.assertEqual(columns, ["day", "event", "count"])
        with patch("builtins.print") as printed:
            print_usage(usage, 30)
        lines = [call.args[0] for call in printed.call_args_list]
        self.assertTrue(lines[0].startswith("UTC day"))
        self.assertTrue(lines[-1].startswith("Total"))
        self.assertTrue(lines[-1].rstrip().endswith("4"))

    def test_security_boundaries_reject_host_bypass_and_unsafe_items(self) -> None:
        anonymous = TestClient(self.app)
        bypass = anonymous.get(
            "/api/items", headers={"host": "example.com/?public=/api/public/"}
        )
        self.assertNotEqual(bypass.status_code, 200)
        permissive_host_app = create_app(
            self.input_dir,
            self.work_dir,
            self.catalog,
            dataset_dir=self.dataset_dir,
            hosted_store=self.store,
            pending_dir=self.pending_dir,
            secure_cookies=False,
            trusted_hosts=["*"],
        )
        raw_path_check = TestClient(permissive_host_app).get(
            "/api/items", headers={"host": "example.com/?public=/api/public/"}
        )
        self.assertEqual(raw_path_check.status_code, 401)

        alice = self.login("Alice")
        unknown = alice.post("/api/items/not-a-real-item/prepare")
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.store.claims(), {})
        encoded_traversal = alice.post("/api/items/%2e%2e/prepare")
        self.assertNotEqual(encoded_traversal.status_code, 200)
        with self.assertRaises(HTTPException):
            self.app.state.workspace.paths("..")
        self.app.state.workspace.discard_work("..")
        self.assertTrue(self.store.path.is_file())
        self.assertTrue((self.work_dir / "sample/source.png").is_file())

        self.assertEqual(alice.post("/api/items/sample/prepare").status_code, 200)
        with patch("server.routes.reviews.MAX_IMAGE_PIXELS", 100):
            oversized = alice.post(
                "/api/items/sample/alternative",
                files={
                    "image": (
                        "large.png",
                        png_bytes(Image.new("RGB", (32, 24), "white")),
                        "image/png",
                    )
                },
            )
        self.assertEqual(oversized.status_code, 413)

        landing = anonymous.get("/")
        self.assertEqual(landing.headers["referrer-policy"], "no-referrer")
        self.assertEqual(landing.headers["x-frame-options"], "DENY")

    def test_sessions_can_be_revoked_by_name(self) -> None:
        alice = self.login("Alice")
        self.assertIsNotNone(alice.get("/api/session").json()["user"])
        self.assertEqual(self.store.revoke_sessions("Alice"), 1)
        self.assertIsNone(alice.get("/api/session").json()["user"])

    @contextmanager
    def live_server(self):
        server = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="critical")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    def test_smoke_check_exercises_a_live_deployment(self) -> None:
        from admin import smoke_check

        TestClient(self.app).get("/api/comparison/products")
        fake_rembg = types.ModuleType("rembg")
        fake_rembg.new_session = lambda model, sess_opts: object()
        fake_rembg.remove = lambda data, session: data
        with patch.dict(sys.modules, {"rembg": fake_rembg}), self.live_server() as url:
            results = smoke_check.run(url)
            self.assertIn("background removal", results[-1])
            self.assertTrue(all(line.startswith("ok  ") for line in results))
            self.assertEqual(self.store.usage(), {})

            def crash(data, session):
                raise MemoryError("model does not fit")

            fake_rembg.remove = crash
            with self.assertRaisesRegex(smoke_check.SmokeError, "/api/public/rembg"):
                smoke_check.run(url)

    def test_device_link_signs_in_the_same_account_once(self) -> None:
        laptop = self.login("Alice")
        self.assertEqual(TestClient(self.app).post("/api/device-links").status_code, 401)
        self.assertEqual(TestClient(self.app).get("/static/account.js").status_code, 200)
        link = laptop.post("/api/device-links").json()
        self.assertTrue(link["url"].startswith("http://testserver/invite/"))
        self.assertTrue(link["qr"].startswith("data:image/svg+xml"))
        self.assertEqual(link["expires_in"], 600)

        phone = TestClient(self.app, headers={
            "user-agent": "Mozilla/5.0 (Linux; Android 15) Chrome/140.0 Mobile Safari/537.36"
        })
        landing = phone.get(link["url"])
        self.assertIn("Sign in on this device as <strong>Alice</strong>", landing.text)
        self.assertNotIn("CC0", landing.text)
        response = phone.post(link["url"], follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(phone.get("/api/session").json()["user"]["name"], "Alice")
        self.assertEqual(phone.post(link["url"]).status_code, 400)
        self.assertIn("invalid, expired, or already used", phone.get(link["url"]).text)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM users").fetchone()[0], 1)

        sessions = phone.get("/api/sessions").json()["sessions"]
        self.assertEqual(len(sessions), 2)
        current = next(session for session in sessions if session["current"])
        other = next(session for session in sessions if not session["current"])
        self.assertEqual(current["label"], "Chrome on Android")
        self.assertIsNotNone(current["created_at"])

        first = laptop.post("/api/device-links").json()["url"]
        second = laptop.post("/api/device-links").json()["url"]
        self.assertEqual(TestClient(self.app).post(first).status_code, 400)
        self.assertEqual(TestClient(self.app).post(second).status_code, 200)

        bob = self.login("Bob")
        self.assertEqual(bob.delete(f"/api/sessions/{other['id']}").status_code, 404)
        self.assertEqual(phone.delete(f"/api/sessions/{other['id']}").status_code, 204)
        self.assertIsNone(laptop.get("/api/session").json()["user"])
        self.assertEqual(phone.get("/api/session").json()["user"]["name"], "Alice")

    def test_redeeming_a_link_replaces_the_previous_session(self) -> None:
        client = self.login("Alice")
        self.login("Bob")
        bob_link = self.store.create_login_link("Bob")
        client.post(f"/invite/{bob_link}")
        self.assertEqual(client.get("/api/session").json()["user"]["name"], "Bob")
        with self.store.connect() as db:
            alice_sessions = db.execute(
                "SELECT count(*) FROM sessions JOIN users ON users.id = user_id "
                "WHERE name = 'Alice'"
            ).fetchone()[0]
        self.assertEqual(alice_sessions, 0)

    def test_sessions_slide_forward_at_most_daily(self) -> None:
        client = self.login("Alice")
        token = client.cookies.get("silicone_shadows_session")
        with self.store.connect() as db:
            created = db.execute("SELECT expires_at FROM sessions").fetchone()[0]

        response = client.get("/api/session")
        self.assertNotIn("set-cookie", response.headers)

        later = time.time() + 60 * 24 * 60 * 60
        with patch("server.hosted.time.time", return_value=later):
            response = client.get("/api/session")
        self.assertIn("silicone_shadows_session=", response.headers["set-cookie"])
        self.assertIn("Max-Age=7776000", response.headers["set-cookie"])
        self.assertEqual(client.cookies.get("silicone_shadows_session"), token)
        with self.store.connect() as db:
            renewed, seen = db.execute(
                "SELECT expires_at, last_seen_at FROM sessions"
            ).fetchone()
        self.assertGreater(renewed, created + 59 * 24 * 60 * 60)
        self.assertAlmostEqual(seen, later)

        with patch("server.hosted.time.time", return_value=later + 91 * 24 * 60 * 60):
            self.assertIsNone(client.get("/api/session").json()["user"])

    def test_logout_releases_claims_only_after_the_last_device(self) -> None:
        laptop = self.login("Alice")
        phone = TestClient(self.app)
        phone.post(laptop.post("/api/device-links").json()["url"])
        self.assertEqual(laptop.post("/api/items/sample/prepare").status_code, 200)

        self.assertEqual(phone.post("/api/logout").status_code, 204)
        self.assertIsNone(phone.get("/api/session").json()["user"])
        self.assertEqual(laptop.get("/api/session").json()["user"]["name"], "Alice")
        self.assertIn("sample", self.store.claims())

        self.assertEqual(laptop.post("/api/logout").status_code, 204)
        self.assertEqual(self.store.claims(), {})

    def test_invites_refuse_existing_names_and_login_links_need_one_account(self) -> None:
        self.login("Alice")
        with self.assertRaisesRegex(ValueError, "create a login link"):
            self.store.create_invite("Alice")
        self.store.create_invite("Bob")
        with self.assertRaisesRegex(ValueError, "pending invite"):
            self.store.create_invite("Bob")
        with self.assertRaisesRegex(ValueError, "no account"):
            self.store.create_login_link("Carol")
        link = self.store.create_login_link("Alice")
        self.assertTrue(self.store.invite(link).existing_user)
        with patch("server.hosted.time.time", return_value=time.time() + 601):
            self.assertIsNone(self.store.invite(link))
            self.assertIsNone(self.store.redeem_invite(link))

    def test_merge_users_folds_duplicates_into_the_oldest_account(self) -> None:
        contributor = self.login("Alice")
        with self.store.connect() as db:
            reviewer_id = db.execute(
                "INSERT INTO users(name, reviewer, created_at) VALUES ('Alice', 1, 0)"
            ).lastrowid
        reviewer_link = self.store.create_device_link(reviewer_id)
        reviewer = TestClient(self.app)
        reviewer.post(f"/invite/{reviewer_link}")
        self.assertEqual(reviewer.post("/api/items/sample/prepare").status_code, 200)
        with self.assertRaisesRegex(ValueError, "merge them first"):
            self.store.create_login_link("Alice")

        self.assertEqual(self.store.merge_users("Alice"), 1)
        self.assertEqual(self.store.merge_users("Alice"), 0)
        with self.store.connect() as db:
            users = db.execute("SELECT id, reviewer FROM users").fetchall()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["reviewer"], 1)
        self.assertEqual(self.store.claims()["sample"]["user_id"], users[0]["id"])
        for client in (contributor, reviewer):
            self.assertTrue(client.get("/api/session").json()["user"]["reviewer"])
        self.assertEqual(len(reviewer.get("/api/sessions").json()["sessions"]), 2)

    def test_device_labels_summarize_user_agents(self) -> None:
        from server.routes.pages import device_label

        cases = {
            "Mozilla/5.0 (X11; Linux x86_64; rv:145.0) Gecko/20100101 Firefox/145.0":
                "Firefox on Linux",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1":
                "Safari on iPhone",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like "
            "Gecko) Chrome/141.0 Safari/537.36 Edg/141.0":
                "Edge on Windows",
            "": "Unknown device",
        }
        for agent, label in cases.items():
            self.assertEqual(device_label(agent), label)

    def test_claim_conflict_can_resume_or_release_existing_product(self) -> None:
        shutil.copy(self.input_dir / "sample.jpg", self.input_dir / "other.jpg")
        shutil.copytree(self.work_dir / "sample", self.work_dir / "other")
        alice = self.login("Alice")
        bob = self.login("Bob")
        self.assertEqual(alice.post("/api/items/sample/prepare").status_code, 200)
        draft = self.work_dir / "sample" / "edits.png"
        Image.new("RGBA", (32, 24), (255, 0, 0, 255)).save(draft)

        conflict = alice.post("/api/items/other/prepare")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(
            conflict.json()["detail"]["message"],
            "Release the current product before opening another.",
        )
        self.assertEqual(conflict.json()["detail"]["current_item_id"], "sample")
        self.assertTrue(draft.exists())
        self.assertEqual(alice.post("/api/items/sample/prepare").status_code, 200)
        self.assertTrue(draft.exists())

        self.assertEqual(bob.post("/api/items/sample/release").status_code, 204)
        self.assertTrue(draft.exists())
        self.assertEqual(self.store.claims()["sample"]["name"], "Alice")
        self.assertEqual(alice.post("/api/items/sample/release").status_code, 204)
        self.assertFalse(draft.exists())
        self.assertEqual(alice.post("/api/items/other/prepare").status_code, 200)
        self.assertEqual(set(self.store.claims()), {"other"})

    def test_claim_has_idle_and_absolute_expiration(self) -> None:
        with patch("server.hosted.time.time", return_value=1000):
            token = self.store.create_invite("Alice")
            _, user = self.store.redeem_invite(token)
            self.store.acquire_claim("sample", user)
        with patch("server.hosted.time.time", return_value=1179):
            self.store.heartbeat("sample", user)
        with patch("server.hosted.time.time", return_value=1360):
            with self.assertRaises(ClaimError):
                self.store.heartbeat("sample", user)

        with patch("server.hosted.time.time", return_value=2000):
            self.store.acquire_claim("sample", user)
        for now in (2170, 2340, 2510, 2680, 2850):
            with patch("server.hosted.time.time", return_value=now):
                self.store.heartbeat("sample", user)
        with patch("server.hosted.time.time", return_value=2900):
            with self.assertRaises(ClaimError):
                self.store.heartbeat("sample", user)

        with patch("server.hosted.time.time", return_value=3000):
            self.store.acquire_claim("sample", user)
        with patch("server.hosted.time.time", return_value=3181):
            self.assertEqual(self.store.claims(), {})
        with patch("server.hosted.time.time", return_value=3182):
            discarded, _ = self.store.acquire_claim("sample", user)
            self.assertEqual(discarded, ["sample"])

    def test_item_activity_tracks_new_claims_without_user_identity(self) -> None:
        _, user = self.store.redeem_invite(self.store.create_invite("Alice"))
        with patch("server.hosted.time.time", return_value=1000):
            self.store.acquire_claim("sample", user)
        self.assertEqual(self.store.item_activity(), {"sample": 1000})

        with patch("server.hosted.time.time", return_value=1100):
            self.store.heartbeat("sample", user)
        self.assertEqual(self.store.item_activity(), {"sample": 1000})

        self.store.release_claims(user, "sample")
        with patch("server.hosted.time.time", return_value=1200):
            self.store.acquire_claim("sample", user)
        self.assertEqual(self.store.item_activity(), {"sample": 1200})
        with self.store.connect() as db:
            self.assertEqual(
                [row["name"] for row in db.execute("PRAGMA table_info(item_activity)")],
                ["item_id", "last_opened_at"],
            )

    def test_public_queue_rate_limit_is_in_memory(self) -> None:
        queue = PublicQueue()
        for _ in range(5):
            ticket = queue.create("192.0.2.10")["ticket"]
            queue.finish(ticket)
        with self.assertRaises(QueueError) as raised:
            queue.create("192.0.2.10")
        self.assertEqual(raised.exception.status_code, 429)
        self.assertNotEqual(
            queue.address_key("192.0.2.10"),
            queue.address_key("192.0.2.11"),
        )

    def test_processing_ticket_does_not_expire_at_heartbeat_timeout(self) -> None:
        queue = PublicQueue()
        with patch("server.hosted.time.time", return_value=1000):
            first = queue.create("192.0.2.10")["ticket"]
            queue.status(first, "192.0.2.10")
            queue.begin(first, "192.0.2.10")
        with patch("server.hosted.time.time", return_value=1031):
            second = queue.create("192.0.2.11")["ticket"]
            self.assertEqual(queue.status(second, "192.0.2.11")["status"], "queued")


if __name__ == "__main__":
    unittest.main()
