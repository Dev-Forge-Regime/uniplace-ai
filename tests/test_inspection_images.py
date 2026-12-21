import asyncio
import json
import unittest
from base64 import b64decode, b64encode
from io import BytesIO
from itertools import count
from threading import Event
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.api.v1 import routes_ai_rest
from app.config.settings import settings
from app.main import app
from app.services.inspection import damage_analyzer, image_diff


def make_photo(*, changed=False, size=(64, 48), image_format="PNG"):
    image = Image.new("RGB", size, (50, 50, 50))
    if changed:
        ImageDraw.Draw(image).rectangle((15, 12, 44, 36), fill=(200, 200, 200))
    data = BytesIO()
    image.save(data, format=image_format)
    return b64encode(data.getvalue()).decode("ascii")


class InspectionImageTest(unittest.TestCase):
    path = "/api/v1/ai/inspections/image-compare"

    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.photo = make_photo()
        self.changed_photo = make_photo(changed=True)

    def compare(self, after, before=None):
        return self.client.post(self.path, json={
            "before_image_b64": before, "after_image_b64": after, "space_type": "room", "space_id": 71,
        })

    def provider(self, handler, alternate=""):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.enterContext(patch.object(damage_analyzer.httpx, "AsyncClient", return_value=client))
        self.enterContext(patch.multiple(
            settings, gemini_api_key="fixture-primary", gemini_api_key_2=alternate, gemini_api_key_3="",
        ))

    def test_first_photos_and_unchanged_photos_skip_the_model(self):
        with patch.object(damage_analyzer, "analyze_damage") as analyze:
            for image_format in ("JPEG", "PNG", "GIF", "WEBP"):
                with self.subTest(image_format=image_format):
                    response = self.compare(make_photo(image_format=image_format))
                    self.assertEqual(response.status_code, 200, response.text)
                    first = response.json()
                    self.assertTrue(first["is_first_inspection"])
                    self.assertIsNone(first["diff_image_b64"])
            response = self.compare(self.photo, self.photo)
            self.assertEqual(response.status_code, 200, response.text)
            unchanged = response.json()
            self.assertFalse(unchanged["is_first_inspection"])
            self.assertFalse(unchanged["has_significant_change"])
            self.assertEqual(unchanged["change_percent"], 0)
            self.assertEqual(unchanged["detected_issues"], [])
            self.assertIsNotNone(unchanged["diff_image_b64"])
            analyze.assert_not_called()

    def test_rejects_bad_current_and_baseline_photos_without_echoing_input(self):
        sentinel = "invalid-sensitive-image"
        truncated = b64encode(b64decode(self.photo)[:-18]).decode("ascii")
        for after, before, code in (
            (sentinel, None, "INSPECTION_AFTER_INVALID"),
            (truncated, None, "INSPECTION_AFTER_INVALID"),
            (self.photo, truncated, "INSPECTION_BEFORE_INVALID"),
            (self.photo, "", "INSPECTION_BEFORE_INVALID"),
        ):
            with self.subTest(code=code):
                response = self.compare(after, before)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["detail"]["code"], code)
                self.assertNotIn(sentinel, response.text)
                self.assertNotIn(truncated, response.text)
        invalid_request = self.client.post(self.path, json={"after_image_b64": sentinel})
        self.assertEqual(invalid_request.status_code, 400)
        self.assertEqual(invalid_request.json()["detail"]["code"], "INSPECTION_REQUEST_INVALID")
        self.assertNotIn(sentinel, invalid_request.text)

    def test_rejects_another_comparison_at_capacity_and_recovers_when_slots_free(self):
        with routes_ai_rest._inspection_slots, routes_ai_rest._inspection_slots:
            busy = self.compare(self.photo)
            self.assertEqual(busy.status_code, 503)
            self.assertEqual(busy.json()["detail"]["code"], "INSPECTION_ANALYSIS_UNAVAILABLE")
        unsupported = self.compare(make_photo(image_format="BMP"))
        self.assertEqual(unsupported.status_code, 400)
        self.assertEqual(self.compare(self.photo).status_code, 200)

    def test_rejects_a_body_before_parsing_past_the_combined_limit(self):
        with patch.object(image_diff, "MAX_ENCODED_IMAGE_BYTES", 64):
            response = self.client.post(self.path, content=iter([b"x" * 2048] * 3))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["detail"]["code"], "INSPECTION_REQUEST_TOO_LARGE")

    def test_enforces_byte_and_pixel_limits_for_both_photos(self):
        # Two payload lengths share an encoded length after Base64 padding.
        with (
            patch.object(image_diff, "MAX_IMAGE_BYTES", 4),
            patch.object(image_diff, "MAX_ENCODED_IMAGE_BYTES", 8),
        ):
            response = self.compare(b64encode(b"12345").decode("ascii"))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["detail"]["code"], "INSPECTION_AFTER_TOO_LARGE")

        with patch.object(image_diff, "MAX_IMAGE_PIXELS", 64 * 48):
            self.assertEqual(self.compare(self.photo).status_code, 200)
            oversized = make_photo(size=(65, 48))
            response = self.compare(oversized)
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.json()["detail"]["code"], "INSPECTION_AFTER_TOO_LARGE")
            response = self.compare(self.photo, oversized)
            self.assertEqual(response.status_code, 413)
            self.assertEqual(response.json()["detail"]["code"], "INSPECTION_BEFORE_TOO_LARGE")

    def test_keeps_change_and_ticket_fields_after_rate_limit_on_one_key(self):
        attempts = []

        async def provider(request):
            attempts.append(request.headers["x-goog-api-key"])
            self.assertIsNone(request.url.params.get("key"))
            if len(attempts) == 1:
                return httpx.Response(429, headers={"Retry-After": "365"}, json={})
            text = json.dumps({
                "detected_issues": [{"issue_type": "wall_crack", "severity": "low", "description": "벽면 변화"}],
                "ai_summary": "변화 확인",
            })
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})

        self.provider(provider, alternate="fixture-alternate")
        with (
            patch.object(damage_analyzer, "_request_index", count()),
            self.assertLogs("app.core.request_trace") as logs,
        ):
            response = self.compare(self.changed_photo, self.photo)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertTrue(result["has_significant_change"])
        self.assertGreater(result["change_percent"], 1)
        self.assertEqual(result["detected_issues"][0]["issue_type"], "wall_crack")
        self.assertEqual(result["ai_summary"], "변화 확인")
        self.assertEqual(attempts, ["fixture-primary", "fixture-alternate"])
        self.assertIn("model_calls=2", logs.output[-1])

    def test_missing_model_config_returns_unavailable_for_changed_photos(self):
        with patch.multiple(settings, gemini_api_key="", gemini_api_key_2="", gemini_api_key_3=""):
            response = self.compare(self.changed_photo, self.photo)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "INSPECTION_ANALYSIS_UNAVAILABLE")

    def test_provider_failure_or_malformed_success_returns_unavailable(self):
        async def provider(request):
            return httpx.Response(status, text="synthetic sensitive provider body")

        for status in (429, 500, 200):
            with self.subTest(status=status), patch.object(damage_analyzer, "gemini_api_keys",
                                                            return_value=("fixture-key",)):
                client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
                with patch.object(damage_analyzer.httpx, "AsyncClient", return_value=client):
                    response = self.compare(self.changed_photo, self.photo)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["detail"]["code"], "INSPECTION_ANALYSIS_UNAVAILABLE")
                self.assertNotIn("synthetic sensitive provider body", response.text)

    def test_model_deadline_cancels_a_slow_response(self):
        cancelled = False

        async def provider(request):
            nonlocal cancelled
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                cancelled = True
                raise
            return httpx.Response(200, json={})

        self.provider(provider)
        with patch.object(damage_analyzer, "MODEL_TIMEOUT_SECONDS", 0.10):
            response = self.compare(self.changed_photo, self.photo)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "INSPECTION_ANALYSIS_UNAVAILABLE")
        self.assertTrue(cancelled)


class InspectionDisconnectTest(unittest.IsolatedAsyncioTestCase):
    path = InspectionImageTest.path

    def open_request(self, *, first=False, more_body=False):
        messages = asyncio.Queue()
        outgoing = []
        photo = make_photo()
        messages.put_nowait({
            "type": "http.request",
            "body": json.dumps({
                "before_image_b64": None if first else photo,
                "after_image_b64": make_photo(changed=True),
                "space_type": "room",
                "space_id": 71,
            }).encode(),
            "more_body": more_body,
        })

        async def send(message):
            outgoing.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "root_path": "",
            "path": self.path, "raw_path": self.path.encode(), "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "server": ("testserver", 80), "client": ("127.0.0.1", 12_345),
        }
        task = asyncio.create_task(app(scope, messages.get, send))
        self.addAsyncCleanup(self.close_request, task)
        return task, messages, outgoing

    async def close_request(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def assert_free_slots(self):
        slots = routes_ai_rest._inspection_slots
        count = 0
        try:
            for _ in range(2):
                self.assertTrue(slots.acquire(blocking=False))
                count += 1
        finally:
            for _ in range(count):
                slots.release()

    async def test_disconnect_during_or_just_after_upload_skips_analysis(self):
        for more_body in (True, False):
            with (
                self.subTest(more_body=more_body),
                patch.object(routes_ai_rest, "_read_inspection_photo") as decode,
                patch.object(damage_analyzer, "analyze_damage") as analyze,
            ):
                task, incoming, outgoing = self.open_request(more_body=more_body)
                incoming.put_nowait({"type": "http.disconnect"})
                await asyncio.wait_for(task, 2)
                self.assertEqual(outgoing[0]["status"], 204)
                decode.assert_not_called()
                analyze.assert_not_called()
                self.assert_free_slots()

    async def test_disconnect_during_image_comparison_keeps_slot_until_cpu_work_finishes(self):
        started = asyncio.Event()
        finish_comparison = Event()
        loop = asyncio.get_running_loop()
        compare = image_diff.compare_images

        def compare_in_thread(*args):
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(finish_comparison.wait(3))
            return compare(*args)

        with (
            patch.object(image_diff, "compare_images", compare_in_thread),
            patch.object(damage_analyzer, "analyze_damage") as analyze,
        ):
            task, incoming, outgoing = self.open_request()
            try:
                await asyncio.wait_for(started.wait(), 2)
                incoming.put_nowait({"type": "http.disconnect"})
                await asyncio.sleep(0)
                slots = routes_ai_rest._inspection_slots
                self.assertTrue(slots.acquire(blocking=False))
                extra = slots.acquire(blocking=False)
                try:
                    self.assertFalse(extra)
                finally:
                    if extra:
                        slots.release()
                    slots.release()
            finally:
                finish_comparison.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual(outgoing[0]["status"], 204)
            analyze.assert_not_called()
            self.assert_free_slots()

    async def test_disconnect_cancels_model_await_without_interrupting_another_request(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def provider(request):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        with (
            patch.object(damage_analyzer.httpx, "AsyncClient", return_value=client),
            patch.object(damage_analyzer, "gemini_api_keys", return_value=("fixture-primary", "fixture-alternate")),
        ):
            task, incoming, outgoing = self.open_request()
            await asyncio.wait_for(started.wait(), 2)
            other_task, _, other_outgoing = self.open_request(first=True)
            incoming.put_nowait({"type": "http.disconnect"})
            await asyncio.wait_for(task, 2)
            await asyncio.wait_for(other_task, 2)
            self.assertEqual(outgoing[0]["status"], 204)
            self.assertTrue(cancelled.is_set())
            self.assertTrue(client.is_closed)
            self.assertEqual(other_outgoing[0]["status"], 200)
            self.assertTrue(json.loads(other_outgoing[1]["body"])["is_first_inspection"])
            self.assert_free_slots()

    async def test_disconnect_at_rate_limit_does_not_send_an_alternate_model_request(self):
        attempts = []

        async def provider(request):
            attempts.append(request.headers["x-goog-api-key"])
            incoming.put_nowait({"type": "http.disconnect"})
            return httpx.Response(429)

        client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        with (
            patch.object(damage_analyzer.httpx, "AsyncClient", return_value=client),
            patch.object(damage_analyzer, "gemini_api_keys", return_value=("fixture-primary", "fixture-alternate")),
            patch.object(damage_analyzer, "_request_index", count()),
        ):
            task, incoming, outgoing = self.open_request()
            await asyncio.wait_for(task, 2)
            self.assertEqual(attempts, ["fixture-primary"])
            self.assertEqual(outgoing[0]["status"], 204)
            self.assert_free_slots()
