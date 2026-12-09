"""覆盖图片坐标、多正负样例请求和批量检索的最小回归检查。"""

import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from web_app import main
from web_app.config import settings
from web_app.images import ImageStore
from web_app.model import ModelError, parse_detections


def picture_bytes(size=(200, 120), color="white"):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


class WorkflowTest(unittest.TestCase):
    def test_workflow_and_invalid_inputs(self):
        # 用内存 HTTP 传输替代模型，验证真实 API 串联，避免回归测试依赖显卡。
        requests = []
        async_client = httpx.AsyncClient

        def model_service(request):
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": settings.model}]})
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 2:
                return httpx.Response(503, json={"error": "busy"})
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                "detections": [{"label": "圆形", "bbox": [100, 200, 600, 700], "confidence": 0.9}]
            })}}]})

        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary))
            transport = httpx.MockTransport(model_service)
            with patch.object(main, "settings", config), patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=transport, **kwargs)):
                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/").status_code, 200)
                    self.assertTrue(client.get("/api/health").json()["connected"])
                    self.assertEqual(client.post("/api/images", files={"file": ("bad.png", b"not an image")}).status_code, 400)
                    images = [client.post("/api/images", files={"file": (f"test-{i}.png", picture_bytes())}).json() for i in range(4)]
                    source, source2, target, target2 = images
                    self.assertEqual(client.get(source["url"]).status_code, 200)
                    self.assertEqual(client.get(source["url"] + "/thumbnail").status_code, 200)
                    self.assertEqual(client.get("/api/images/invalid").status_code, 404)
                    request = {
                        "examples": [
                            {"image_id": source["id"], "bbox": [10, 10, 60, 60], "kind": "positive", "label": "圆形"},
                            {"image_id": source2["id"], "bbox": [20, 20, 80, 80], "kind": "positive", "label": "圆形"},
                            {"image_id": source2["id"], "bbox": [80, 10, 110, 40], "kind": "negative", "label": "方形"},
                        ],
                        "image_ids": [target["id"], target2["id"], target["id"]], "min_confidence": 0.25,
                    }
                    response = client.post("/api/search", json=request)
                    self.assertEqual(response.status_code, 200)
                    events = [json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual([event["type"] for event in events], ["start", "result", "error", "done"])
                    self.assertEqual(events[0]["total"], 2)
                    self.assertEqual(events[1]["detections"][0]["bbox"], [20, 24, 120, 84])
                    self.assertIn("503", events[2]["error"])
                    content = requests[0]["messages"][1]["content"]
                    self.assertEqual(sum(item["type"] == "image_url" for item in content), 4)
                    self.assertIn("负样例", content[4]["text"])
                    self.assertEqual(requests[0]["model"], settings.model)
                    invalid = {**request, "examples": [request["examples"][-1]]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 422)
                    invalid = {**request, "examples": [{**request["examples"][0], "bbox": [0, 0, 999, 999]}]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 400)
                    invalid = {**request, "examples": [{**request["examples"][0], "bbox": [20, 20, 10, 30]}]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 422)
                    invalid = {**request, "image_ids": ["f" * 32]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 404)

    def test_coordinate_parser(self):
        payload = {"detections": [
            {"label": "目标", "bbox": [-2, 100, 502, 800], "confidence": 0.9},
            {"label": "目标", "bbox": [0, 100, 500, 800], "confidence": 0.8},
            {"label": "目标", "bbox": [600, 100, 900, 500], "confidence": 0.1},
        ]}
        result = parse_detections("```json\n" + json.dumps(payload) + "\n```", 1200, 600, 0.25, {"目标"})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["bbox"], [0, 60, 603, 480])
        self.assertEqual(parse_detections('{"detections":[]}', 100, 100, 0, {"目标"}), [])
        for raw in ["not json", "[]", '{"detections":[{"label":"目标","bbox":[0,0,NaN,50],"confidence":0.9}]}',
                    '{"detections":[{"label":"其他","bbox":[0,0,50,50],"confidence":0.9}]}',
                    '{"detections":[{"label":"目标","bbox":[50,0,10,50],"confidence":0.9}]}']:
            with self.assertRaises(ModelError):
                parse_detections(raw, 100, 100, 0.25, {"目标"})

    def test_image_orientation_and_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ImageStore(replace(settings, data_dir=Path(temporary)))
            picture = Image.new("RGB", (80, 40), "red")
            exif = picture.getexif()
            exif[274] = 6
            data = io.BytesIO()
            picture.save(data, "JPEG", exif=exif)
            info = store.save(data.getvalue(), "../sample.jpg")
            self.assertEqual((info["width"], info["height"]), (40, 80))
            self.assertEqual(info["name"], "sample.jpg")
            self.assertEqual(store.crop(info["id"], [0, 0, 20, 30]).size, (20, 30))
            with self.assertRaises(ValueError):
                store.crop(info["id"], [0, 0, 80, 80])
            store.config = replace(store.config, max_upload_bytes=10)
            with self.assertRaises(ValueError):
                store.save(picture_bytes(), "large.png")


if __name__ == "__main__":
    unittest.main()
