"""覆盖图片坐标、多正负样例请求和批量检索的最小回归检查。"""

import io
import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from web_app import main
from web_app.config import settings
from web_app.images import ImageStore
from web_app.model import ModelClient, ModelError, REVIEW_PROMPT, parse_detections, parse_reviews
from web_app.schemas import SearchRequest


def picture_bytes(size=(200, 120), color="white"):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


class WorkflowTest(unittest.TestCase):
    def test_model_temperature_persistence_and_validation(self):
        # 旧活动配置/历史默认 0，保存温度不泄密，重启与历史恢复均保留。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary), base_url="http://mock.invalid/v1", model="vision")
            path = Path(temporary) / "model_settings.json"
            path.write_text(json.dumps({"base_url": config.base_url, "model": config.model, "api_key": "private-key",
                                       "history": [{"id": "a" * 32, "base_url": "http://other.invalid/v1", "model": "other", "api_key": "history-key"}]}))
            draft = {"base_url": config.base_url, "model": config.model, "temperature": 0.2}
            with patch.object(main, "settings", config):
                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/api/model-settings").json()["temperature"], 0)
                    self.assertTrue(all(item["temperature"] == 0 for item in client.get("/api/model-settings/history").json()["items"]))
                    for invalid in [-0.1, 2.1, "0.2", True, None, "NaN", "Infinity"]:
                        response = client.put("/api/model-settings", json={**draft, "temperature": invalid})
                        self.assertEqual(response.status_code, 422)
                        self.assertEqual(client.get("/api/model-settings").json()["temperature"], 0)
                    for value in [0, 2, 0.15]:
                        self.assertEqual(client.put("/api/model-settings", json={**draft, "temperature": value}).json()["temperature"], value)
                    self.assertEqual(json.loads(path.read_text())["temperature"], 0.15)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/api/model-settings").json()["temperature"], 0.15)
                    history = client.get("/api/model-settings/history").json()["items"]
                    self.assertEqual(history[0]["temperature"], 0.15)
                    self.assertNotIn("private-key", client.get("/api/model-settings/history").text)
                    # 历史 ID 复用 Key，温度由表单传回；修改后更新同一历史条目。
                    restored = {**draft, "history_id": history[0]["id"], "temperature": history[0]["temperature"]}
                    self.assertEqual(client.put("/api/model-settings", json=restored).json()["temperature"], 0.15)
                    self.assertEqual(main.app.state.model.config.api_key, "private-key")
                    self.assertEqual(len(client.get("/api/model-settings/history").json()["items"]), 2)

    def test_format_validation_retries_once(self):
        # 只重试答案校验失败，第二次继续失败则报错，不能补评分或跳过负例复核。
        async def check():
            model = ModelClient(replace(settings, base_url="http://mock.invalid/v1", temperature=0.2))
            content = [{"type": "text", "text": "原始要求"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,TEST"}}]
            missing = '[{"bbox_2d":[147,213,196,285],"label":"目标"}]'
            valid = '[{"bbox_2d":[147,213,196,285],"label":"目标","confidence":0.9}]'
            parser = lambda raw: parse_detections(raw, 1000, 1000, 0.5, {"目标"})
            try:
                with patch.object(model, "complete", new=AsyncMock(side_effect=[missing, valid])) as call:
                    raw, result = await model.complete_validated("定位", content, False, model.config, parser)
                    self.assertEqual(raw, valid)
                    self.assertEqual(result[0]["bbox"], [147, 213, 196, 285])
                    self.assertEqual(call.await_count, 2)
                    retried = call.await_args_list[1].args
                    self.assertEqual(retried[1][:-1], content)
                    self.assertIn("confidence", retried[1][-1]["text"])
                    self.assertIs(retried[3], model.config)
                    self.assertEqual(retried[3].temperature, 0.2)
                    self.assertEqual(len(content), 2)
                with patch.object(model, "complete", new=AsyncMock(return_value=missing)) as call:
                    with self.assertRaises(ModelError) as raised:
                        await model.complete_validated("定位", content, False, model.config, parser)
                    self.assertEqual(call.await_count, 2)
                    self.assertEqual(raised.exception.raw_response, missing)
                with patch.object(model, "complete", new=AsyncMock(side_effect=ModelError("HTTP 429"))) as call:
                    with self.assertRaisesRegex(ModelError, "HTTP 429"):
                        await model.complete_validated("定位", content, False, model.config, parser)
                    self.assertEqual(call.await_count, 1)
                review = json.dumps({"reviews": [{"candidate_id": "C1", "decision": "keep", "matched_negative_ids": ["N1"], "reason": "匹配负例"}]})
                with patch.object(model, "complete", new=AsyncMock(side_effect=['{"reviews":[]}', review])) as call:
                    _, result = await model.complete_validated(REVIEW_PROMPT, content, False, model.config, lambda raw: parse_reviews(raw, 1, 1))
                    self.assertEqual(call.await_count, 2)
                    self.assertEqual(result[0]["decision"], "reject")
            finally:
                await model.client.aclose()
        asyncio.run(check())

    def test_dashscope_thinking_parameters_and_vision_model(self):
        # 云端与本地共享 complete，但思考参数协议不同；定位和复核都必须遵循。
        calls = []
        async_client = httpx.AsyncClient
        def service(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})

        async def check():
            config = replace(settings, base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", model="qwen3-vl-plus", temperature=0.3)
            model = ModelClient(config)
            try:
                for base_url in [config.base_url, "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"]:
                    for thinking in (False, True):
                        for prompt in ("定位", REVIEW_PROMPT):
                            await model.complete(prompt, [{"type": "image_url"}], thinking, replace(config, base_url=base_url))
                            body = calls[-1]
                            self.assertIs(body["enable_thinking"], thinking)
                            self.assertEqual(body["temperature"], 0.3)
                            self.assertNotIn("chat_template_kwargs", body)
                            self.assertNotIn("reasoning_format", body)
                            self.assertEqual(body["max_tokens"], 16384 if thinking else 8192)
                            if thinking:
                                self.assertNotIn("response_format", body)
                            else:
                                self.assertEqual(body["response_format"], {"type": "json_object"})
                before = len(calls)
                with self.assertRaisesRegex(ModelError, "文本模型.*qwen3-vl-plus"):
                    await model.complete("定位", [{"type": "image_url"}], config=replace(config, model="qwen-plus"))
                self.assertEqual(len(calls), before)
                # 地址相似不代表官方 DashScope，不向其他服务误发云端专有参数。
                await model.complete("定位", [], config=replace(config, base_url="https://dashscope.aliyuncs.com.example.org/v1"))
                self.assertNotIn("enable_thinking", calls[-1])
                self.assertEqual(calls[-1]["chat_template_kwargs"], {"enable_thinking": False, "reasoning_effort": "off"})
            finally:
                await model.client.aclose()

        with patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(service), **kwargs)):
            asyncio.run(check())

    def test_model_connection_history(self):
        # 旧连接升级、历史复用与保存原子性；返回给前端的数据始终不包含任何 Key。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary), base_url="http://old.invalid/v1", model="old", api_key="old-secret")
            path = Path(temporary) / "model_settings.json"
            path.write_text(json.dumps({"base_url": config.base_url, "model": config.model, "api_key": config.api_key}))
            calls = []
            async_client = httpx.AsyncClient
            def service(request):
                calls.append(request)
                return httpx.Response(200, json={"data": [{"id": "old"}]})

            with patch.object(main, "settings", config), patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(service), **kwargs)):
                with TestClient(main.app) as client:
                    endpoint = "/api/model-settings/history"
                    original = client.get(endpoint).json()["items"][0]
                    self.assertEqual(original["base_url"], config.base_url)
                    second = {"base_url": "http://second.invalid/v1", "model": "second", "api_key": "second-secret"}
                    self.assertEqual(client.put("/api/model-settings", json=second).status_code, 200)
                    self.assertEqual(len(client.get(endpoint).json()["items"]), 2)
                    selected = {"base_url": original["base_url"], "model": original["model"], "history_id": original["id"]}
                    self.assertEqual(client.post("/api/model-settings/models", json=selected).status_code, 200)
                    self.assertEqual(calls[-1].headers["authorization"], "Bearer old-secret")
                    self.assertEqual(client.get("/api/model-settings").json()["model"], "second")
                    # 错误 ID 与 URL 不匹配均拒绝，不会向其他服务发送历史密钥。
                    for invalid in [{**selected, "history_id": "f" * 32}, {**selected, "base_url": second["base_url"]}]:
                        self.assertEqual(client.post("/api/model-settings/models", json=invalid).status_code, 400)
                        self.assertEqual(client.put("/api/model-settings", json=invalid).status_code, 400)
                    self.assertEqual(len(calls), 1)
                    before = path.read_bytes()
                    with patch.object(main, "save_model_settings", side_effect=OSError("模拟写入失败")):
                        self.assertEqual(client.put("/api/model-settings", json=selected).status_code, 500)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual(client.get("/api/model-settings").json()["model"], "second")
                    response = client.put("/api/model-settings", json=selected)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(main.app.state.model.config.api_key, "old-secret")
                    self.assertEqual(client.get(endpoint).json()["items"][0]["id"], original["id"])
                    self.assertEqual(len(client.get(endpoint).json()["items"]), 2)
                    # 相同连接更新 Key，不创建重复项；显式清除同时更新该条历史。
                    client.put("/api/model-settings", json={**selected, "api_key": "updated-secret"})
                    client.put("/api/model-settings", json={**selected, "api_key": ""})
                    self.assertFalse(client.get(endpoint).json()["items"][0]["has_api_key"])
                    for secret in ("old-secret", "second-secret", "updated-secret"):
                        self.assertNotIn(secret, client.get(endpoint).text)
                        self.assertNotIn(secret, response.text)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                with TestClient(main.app) as client:
                    records = client.get("/api/model-settings/history").json()["items"]
                    self.assertEqual(len(records), 2)
                    record = next(item for item in records if item["model"] == "second")
                    response = client.put("/api/model-settings", json={"base_url": record["base_url"], "model": record["model"], "history_id": record["id"]})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(main.app.state.model.config.api_key, "second-secret")

    def test_model_image_limit_error(self):
        # 图片限额是公开协议值；即使与短密钥相同，也应显示可执行的修复提示。
        async_client = httpx.AsyncClient
        def service(request):
            return httpx.Response(400, json={"error": {"message": "At most 1 image(s) may be provided in one prompt. (parameter=image)"}})

        async def check():
            model = ModelClient(replace(settings, base_url="http://model.invalid/v1", api_key="1"))
            try:
                with self.assertRaises(ModelError) as raised:
                    await model.complete("test", [{"type": "image_url"}] * 2)
                message = str(raised.exception)
                self.assertIn("HTTP 400", message)
                self.assertIn("最多允许 1 张", message)
                self.assertIn("本次发送 2 张", message)
                self.assertIn('--limit-mm-per-prompt \'{"image":32}\'', message)
                self.assertNotIn("[REDACTED]", message)
            finally:
                await model.client.aclose()

        with patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(service), **kwargs)):
            asyncio.run(check())

    def test_project_file_logging(self):
        # 独立进程检查真实日志配置，避免改动测试进程的全局日志处理器。
        with tempfile.TemporaryDirectory() as temporary:
            log_dir = Path(temporary) / "web_app" / "logs"
            log_dir.mkdir(parents=True)
            config_path = Path(main.__file__).parent / "logging.json"
            subprocess.run([sys.executable, "-c", """
import json, logging.config, sys
from pathlib import Path
logging.config.dictConfig(json.loads(Path(sys.argv[1]).read_text()))
for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access', 'web_app.main'):
    logging.getLogger(name).error('中文日志检查 %s', name)
logging.shutdown()
""", str(config_path)], cwd=temporary, capture_output=True, text=True, check=True)
            lines = (log_dir / "app.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            self.assertTrue(all("中文日志检查" in line for line in lines))

    def test_model_settings_save_discovery_and_key_privacy(self):
        # 内存服务验证草稿探测、认证、原子保存、重启恢复及错误响应不回显密钥。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary), base_url="http://initial.invalid/v1", model="initial-model", api_key="initial-secret")
            calls = []
            async_client = httpx.AsyncClient
            def service(request):
                calls.append(request)
                if request.url.host == "unauthorized.invalid":
                    return httpx.Response(401, json={"error": "upstream-secret-must-not-leak"})
                if request.url.host == "malformed.invalid":
                    return httpx.Response(200, json={"data": [{"id": 12}]})
                return httpx.Response(200, json={"data": [{"id": "vision-a"}, {"id": "vision-b"}, {"id": "vision-a"}]})
            with patch.object(main, "settings", config), patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(service), **kwargs)):
                with TestClient(main.app) as client:
                    public = client.get("/api/model-settings")
                    self.assertEqual(public.json(), {"base_url": config.base_url, "model": config.model, "temperature": 0, "has_api_key": True})
                    self.assertNotIn("initial-secret", public.text)
                    draft = {"base_url": "http://discovery.invalid/v1/", "api_key": "draft-secret"}
                    response = client.post("/api/model-settings/models", json=draft)
                    self.assertEqual(response.json(), {"models": ["vision-a", "vision-b"]})
                    self.assertEqual(calls[-1].url.path, "/v1/models")
                    self.assertEqual(calls[-1].headers["authorization"], "Bearer draft-secret")
                    self.assertEqual(client.get("/api/model-settings").json(), public.json())
                    # 同 URL 空白输入保留密钥，更换 URL 的探测不能带出旧密钥。
                    client.post("/api/model-settings/models", json={"base_url": config.base_url})
                    self.assertEqual(calls[-1].headers["authorization"], "Bearer initial-secret")
                    client.post("/api/model-settings/models", json={"base_url": "http://other.invalid/v1"})
                    self.assertNotIn("authorization", calls[-1].headers)
                    for host in ("unauthorized", "malformed"):
                        response = client.post("/api/model-settings/models", json={"base_url": f"http://{host}.invalid/v1"})
                        self.assertEqual(response.status_code, 502)
                        self.assertNotIn("upstream-secret", response.text)
                    saved = {"base_url": "http://saved.invalid/v1///", "model": "manual-model", "api_key": "saved-secret"}
                    response = client.put("/api/model-settings", json=saved)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["base_url"], "http://saved.invalid/v1")
                    self.assertNotIn("saved-secret", response.text)
                    path = Path(temporary) / "model_settings.json"
                    self.assertEqual(json.loads(path.read_text())["api_key"], "saved-secret")
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertNotIn("saved-secret", repr(main.app.state.model.config))
                    active = client.get("/api/model-settings").json()
                    for url in ["file:///tmp/data", "ftp://host/v1", "http://name:secret@host/v1", "http://host/v1?key=secret", "http://host/#x", "http://host:99999/v1", "http://host:0/v1", "http://bad host/v1"]:
                        response = client.put("/api/model-settings", json={**saved, "base_url": url})
                        self.assertEqual(response.status_code, 422)
                        self.assertNotIn("saved-secret", response.text)
                        self.assertNotIn("name:secret", response.text)
                    for key in ["secret\r\nInjected: value", "秘钥", "x" * 4097, 123]:
                        response = client.put("/api/model-settings", json={**saved, "api_key": key})
                        self.assertEqual(response.status_code, 422)
                        self.assertNotIn("Injected", response.text)
                    self.assertEqual(client.put("/api/model-settings", json={**saved, "model": " "}).status_code, 400)
                    with patch.object(main, "save_model_settings", side_effect=OSError("模拟写入失败")):
                        self.assertEqual(client.put("/api/model-settings", json={**saved, "model": "failed-save"}).status_code, 500)
                    self.assertEqual(client.get("/api/model-settings").json(), active)
                    self.assertEqual(json.loads(path.read_text())["model"], "manual-model")
                # 新应用生命周期重新读取磁盘配置，覆盖原环境默认值。
                with TestClient(main.app) as client:
                    self.assertEqual(client.get("/api/model-settings").json(), active)
                    self.assertEqual(main.app.state.model.config.api_key, "saved-secret")
                    same_url = {"base_url": active["base_url"], "model": "another-manual"}
                    self.assertTrue(client.put("/api/model-settings", json=same_url).json()["has_api_key"])
                    self.assertEqual(main.app.state.model.config.api_key, "saved-secret")
                    self.assertFalse(client.put("/api/model-settings", json={**same_url, "api_key": ""}).json()["has_api_key"])
                    client.put("/api/model-settings", json={**same_url, "api_key": "new-secret"})
                    self.assertFalse(client.put("/api/model-settings", json={**same_url, "base_url": "http://changed.invalid/v1"}).json()["has_api_key"])

    def test_search_uses_one_connection_snapshot(self):
        # 首轮返回时模拟另一页面更新配置，当前两张图及其复核仍全部使用旧连接。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary), base_url="http://old.invalid/v1", model="old-model", api_key="old-key", temperature=0.2)
            calls = []
            async_client = httpx.AsyncClient
            def service(request):
                calls.append(request)
                body = json.loads(request.content)
                if len(calls) == 1:
                    main.app.state.model.config = replace(config, base_url="http://new.invalid/v1", model="new-model", api_key="new-key", temperature=0.8)
                payload = {"reviews": [{"candidate_id": "C1", "decision": "keep", "matched_negative_ids": [], "reason": "结构匹配"}]} if body["messages"][0]["content"] == REVIEW_PROMPT else {"detections": [{"label": "目标", "bbox": [0, 0, 500, 500], "confidence": 0.9}]}
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})
            with patch.object(main, "settings", config), patch("web_app.model.httpx.AsyncClient", side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(service), **kwargs)):
                with TestClient(main.app) as client:
                    images = [client.post("/api/images", files={"file": (f"{i}.png", picture_bytes())}).json() for i in range(3)]
                    source, *targets = images
                    request = {"examples": [{"image_id": source["id"], "kind": kind, "bbox": [0, 0, 20, 20]} for kind in ("positive", "negative")], "image_ids": [item["id"] for item in targets]}
                    response = client.post("/api/search", json=request)
                    events = [json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual([event["type"] for event in events], ["start", "result", "result", "done"])
                    self.assertEqual(events[0]["model_connection"], {"base_url": config.base_url, "model": config.model, "temperature": 0.2})
                    self.assertNotIn("old-key", response.text)
                    self.assertEqual(len(calls), 4)
                    for call in calls:
                        self.assertEqual(call.url.host, "old.invalid")
                        self.assertEqual(call.headers["authorization"], "Bearer old-key")
                        self.assertEqual(json.loads(call.content)["model"], "old-model")
                        self.assertEqual(json.loads(call.content)["temperature"], 0.2)
                    client.post("/api/search", json={**request, "image_ids": [targets[0]["id"]]})
                    self.assertEqual(len(calls), 6)
                    for call in calls[4:]:
                        self.assertEqual(call.url.host, "new.invalid")
                        self.assertEqual(call.headers["authorization"], "Bearer new-key")
                        self.assertEqual(json.loads(call.content)["model"], "new-model")
                        self.assertEqual(json.loads(call.content)["temperature"], 0.8)

    def test_instruction_history(self):
        # 验证旧历史文件升级、文本去重与持久化，不丢失已有图片记录。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary))
            store = ImageStore(config)
            image = store.save(picture_bytes(), "source.png", "source")
            with patch.object(main, "settings", config), TestClient(main.app) as client:
                self.assertEqual(client.get("/api/instructions").json(), {"items": []})
                for text in ["", "  \n ", "x" * 2001]:
                    self.assertEqual(client.post("/api/instructions", json={"text": text}).status_code, 422)
                self.assertEqual(client.post("/api/instructions", json={"text": 123}).status_code, 422)
                text = '只找有螺栓的部件\n排除裸孔 <script>alert(1)</script>'
                first = client.post("/api/instructions", json={"text": "  " + text + "  "}).json()
                self.assertEqual(first["text"], text)
                self.assertEqual(client.post("/api/instructions", json={"text": text}).json(), first)
                second = client.post("/api/instructions", json={"text": "只找安全帽"}).json()
                self.assertEqual(client.get("/api/instructions").json()["items"], [second, first])
                store.remember("source", image["id"], [])
                self.assertEqual(ImageStore(config).instruction_history(), [second, first])
                self.assertEqual(len(client.get("/api/history/source").json()["items"]), 1)
                self.assertEqual(client.delete("/api/instructions/invalid").status_code, 422)
                self.assertEqual(client.delete("/api/instructions/" + first["id"]).status_code, 204)
                self.assertEqual(client.delete("/api/instructions/" + first["id"]).status_code, 204)
                self.assertEqual(ImageStore(config).instruction_history(), [second])

    def test_history_limits_annotations_and_reuse(self):
        # 历史索引跨服务实例持久化，限额失败不能留下新图或覆盖已有标注。
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary))
            with patch.object(main, "settings", config), TestClient(main.app) as client:
                self.assertEqual(client.get("/api/history/source").json(), {"scene_id": "default", "limit": 30, "items": []})
                self.assertEqual(client.get("/api/history/unknown").status_code, 422)
                self.assertEqual(client.post("/api/images?role=bad", files={"file": ("a.png", picture_bytes())}).status_code, 422)
                sources = [client.post("/api/images?role=source", files={"file": (f"s{i}.png", picture_bytes())}).json()
                           for i in range(30)]
                target = client.post("/api/images?role=target", files={"file": ("t.png", picture_bytes())}).json()
                source = sources[0]
                endpoint = f"/api/history/source/{source['id']}"
                example = {"image_id": source["id"], "kind": "negative", "label": "排除", "bbox": [10, 20, 80, 90]}
                self.assertEqual(client.put(endpoint, json={"examples": [example]}).status_code, 200)
                history = client.get("/api/history/source").json()
                self.assertEqual(len(history["items"]), 30)
                self.assertEqual(next(item for item in history["items"] if item["id"] == source["id"])["examples"], [example])
                self.assertEqual(client.put(endpoint, json={"examples": [{**example, "image_id": target["id"]}]}).status_code, 400)
                self.assertEqual(client.put(endpoint, json={"examples": [{**example, "bbox": [0, 0, 999, 999]}]}).status_code, 400)
                self.assertEqual(client.put(endpoint, json={"examples": [{**example, "bbox": [0, 0, 2, 2]}]}).status_code, 422)
                self.assertEqual(client.put(endpoint, json={"examples": [example] * 25}).status_code, 422)
                self.assertEqual(client.put("/api/history/source/" + "f" * 32, json={"examples": []}).status_code, 404)
                before = set((Path(temporary) / "images").iterdir())
                full = client.post("/api/images?role=source", files={"file": ("full.png", picture_bytes())})
                self.assertEqual(full.status_code, 400)
                self.assertIn("已满", full.json()["detail"])
                self.assertEqual(set((Path(temporary) / "images").iterdir()), before)
                self.assertEqual(client.delete(f"/api/history/source/{sources[-1]['id']}").status_code, 204)
                self.assertEqual(client.get(sources[-1]["url"]).status_code, 200)
                self.assertEqual(client.post("/api/images?role=source", files={"file": ("replacement.png", picture_bytes())}).status_code, 200)
                # 修改正负角色、框尺寸以及删除全部标注，均可覆盖保存。
                changed = {**example, "kind": "positive", "bbox": [5, 6, 100, 110]}
                self.assertEqual(client.put(endpoint, json={"examples": [changed]}).status_code, 200)
                saved = ImageStore(config).list_history("source")["items"]
                self.assertEqual(next(item for item in saved if item["id"] == source["id"])["examples"], [changed])
                self.assertEqual(client.put(endpoint, json={"examples": []}).status_code, 200)
                self.assertEqual(client.delete("/api/history/source/invalid").status_code, 422)
                self.assertEqual(len(SearchRequest(examples=[changed], image_ids=[target["id"]] * 31).image_ids), 1)

            # 目标图取消数量限制，超过旧上限仍全部保存，不挤占样例名额。
            with ThreadPoolExecutor(max_workers=6) as pool:
                uploaded = list(pool.map(lambda index: ImageStore(config).save(picture_bytes((8, 8)), f"target-{index}.png", "target"), range(35)))
            self.assertEqual(len(uploaded), 35)
            self.assertEqual(len(ImageStore(config).list_history("target")["items"]), 36)
            self.assertEqual(len(ImageStore(config).list_history("source")["items"]), 30)

    def test_scene_migration_isolation_and_unlimited_search(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary))
            store = ImageStore(config)
            source = store.save(picture_bytes(), "old-source.png")
            target = store.save(picture_bytes(), "old-target.png")
            example = {"image_id": source["id"], "kind": "positive", "label": "目标", "bbox": [0, 0, 20, 20]}
            legacy = {"source": [{"image_id": source["id"], "examples": [example]}],
                      "target": [{"image_id": target["id"], "examples": []}],
                      "instructions": [{"id": "a" * 32, "text": "保留旧补充要求"}]}
            index_path = Path(temporary) / "history.json"
            index_path.write_text(json.dumps(legacy), encoding="utf-8")
            with patch.object(main, "settings", config), TestClient(main.app) as client:
                scenes = client.get("/api/scenes").json()["items"]
                self.assertEqual(scenes, [{"id": "default", "name": "默认场景", "source_count": 1, "target_count": 1}])
                self.assertEqual(client.get("/api/history/source").json()["items"][0]["examples"], [example])
                self.assertEqual(client.get("/api/instructions").json()["items"], legacy["instructions"])
                self.assertNotIn("source", json.loads(index_path.read_text()))
                for name in [" ", "..", "a/b", "a\\b", "a\nb", "x" * 81]:
                    self.assertEqual(client.post("/api/scenes", json={"name": name}).status_code, 422)
                scene = client.post("/api/scenes", json={"name": "  车间 A  "}).json()
                self.assertEqual(scene["name"], "车间 A")
                self.assertEqual(client.post("/api/scenes", json={"name": "车间 A"}).status_code, 400)
                scene_id = scene["id"]
                query = f"?scene_id={scene_id}"
                self.assertEqual(client.get("/api/history/source" + query).json()["items"], [])
                self.assertIsNone(client.get("/api/history/target" + query).json()["limit"])
                self.assertEqual(client.get("/api/history/source?scene_id=../bad").status_code, 422)
                missing_query = "?scene_id=" + "f" * 32
                self.assertEqual(client.get("/api/history/source" + missing_query).status_code, 404)
                before = set(store.root.iterdir())
                self.assertEqual(client.post("/api/images?role=source&scene_id=" + "f" * 32,
                                             files={"file": ("missing.png", picture_bytes())}).status_code, 404)
                self.assertEqual(set(store.root.iterdir()), before)
                # 同一张原图在不同场景可有独立标注，修改/移除不会影响原场景。
                changed = {**example, "kind": "negative"}
                endpoint = f"/api/history/source/{source['id']}"
                self.assertEqual(client.put(endpoint + query, json={"examples": [changed]}).status_code, 200)
                self.assertEqual(client.get("/api/history/source" + query).json()["items"][0]["examples"], [changed])
                self.assertEqual(client.get("/api/history/source").json()["items"][0]["examples"], [example])
                self.assertEqual(client.delete(endpoint + query).status_code, 204)
                self.assertEqual(client.get("/api/history/source" + query).json()["items"], [])
                self.assertEqual(len(client.get("/api/history/source").json()["items"]), 1)
                self.assertEqual(client.put(endpoint + missing_query, json={"examples": []}).status_code, 404)
                self.assertEqual(client.delete(endpoint + missing_query).status_code, 404)
                # 并发上传对每个场景独立执行 30 张样例限制。
                def upload_source(index):
                    try:
                        return ImageStore(config).save(picture_bytes((8, 8)), f"s-{index}.png", "source", scene_id)
                    except ValueError:
                        return None
                with ThreadPoolExecutor(max_workers=6) as pool:
                    uploads = list(pool.map(upload_source, range(34)))
                self.assertEqual(sum(item is not None for item in uploads), 30)
                self.assertEqual(len(ImageStore(config).list_history("source", scene_id)["items"]), 30)
                self.assertEqual(len(ImageStore(config).list_history("source")["items"]), 1)
                targets = [client.post(f"/api/images?role=target&scene_id={scene_id}",
                                       files={"file": (f"target-{i}.png", picture_bytes((8, 8)))}).json() for i in range(35)]
                self.assertEqual(len(client.get("/api/history/target" + query).json()["items"]), 35)
                self.assertEqual(len(client.get("/api/history/target").json()["items"]), 1)
                async def detect(request, store, image_id, examples, config=None):
                    return {"image": store.info(image_id), "detections": [], "raw_response": "{}", "negative_review": None}
                with patch.object(main.app.state.model, "detect", new=AsyncMock(side_effect=detect)) as mock:
                    response = client.post("/api/search", json={"examples": [example], "image_ids": [item["id"] for item in targets]})
                self.assertEqual(response.status_code, 200)
                events = [json.loads(line) for line in response.text.splitlines()]
                self.assertEqual(events[0]["type"], "start")
                self.assertEqual(events[0]["total"], 35)
                self.assertEqual(events[-1], {"type": "done", "total": 35})
                self.assertEqual(sum(item["type"] == "result" for item in events), 35)
                self.assertEqual(mock.await_count, 35)
                self.assertEqual(len(ImageStore(config).list_scenes()), 2)
                self.assertEqual(ImageStore(config).instruction_history(), legacy["instructions"])

    def test_workflow_and_invalid_inputs(self):
        # 用内存 HTTP 传输替代模型，验证真实 API 串联，避免回归测试依赖显卡。
        requests = []
        detection_calls = 0
        async_client = httpx.AsyncClient

        def model_service(request):
            nonlocal detection_calls
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": settings.model}]})
            body = json.loads(request.content)
            requests.append(body)
            final_instruction = body["messages"][1]["content"][-1].get("text", "")
            if any("模拟字段缺失" in item.get("text", "") for item in body["messages"][1]["content"]):
                return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps({"detections": [{"label": "目标", "bbox": [0, 0, 100, 100]}],
                                           "note": "test-private-key\n data:image/jpeg;base64,PRIVATE_IMAGE"}),
                    "reasoning_content": "PRIVATE_REASONING"}}]})
            if "模拟思考截断" in final_instruction or "模拟空最终答案" in final_instruction:
                return httpx.Response(200, json={"choices": [{
                    "finish_reason": "length" if "模拟思考截断" in final_instruction else "stop",
                    "message": {"content": "", "reasoning_content": "只有思考，没有完整的最终 JSON"},
                }]})
            if body["messages"][0]["content"] == REVIEW_PROMPT:
                # 故意返回 keep 与负例匹配矛盾的判定，验证后端仍执行负例优先。
                same_name = any("负样例 N1" in item.get("text", "") and '"目标"' in item["text"]
                                for item in body["messages"][1]["content"])
                review = {"reviews": [{"candidate_id": "C1", "decision": "keep",
                                        "matched_negative_ids": ["N1"] if same_name else [],
                                        "reason": "候选与参考样例的结构对比"}]}
                return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                    "reasoning_content": "复核思考不应进入最终坐标解析", "content": json.dumps(review)}}]})
            detection_calls += 1
            if detection_calls == 2:
                return httpx.Response(503, json={"error": {"message": "busy: test-private-key\n data:image/jpeg;base64,PRIVATE_IMAGE " + "x" * 1200}})
            label = "目标" if '"目标"' in body["messages"][1]["content"][0]["text"] else "圆形"
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                "detections": [{"label": label, "bbox": [100, 200, 600, 700], "confidence": 0.9}]
            }), "reasoning_content": "逐区搜索的思考不应进入最终坐标解析"}}]})

        with tempfile.TemporaryDirectory() as temporary:
            config = replace(settings, data_dir=Path(temporary), api_key="test-private-key")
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
                    with self.assertLogs("web_app.main", level="ERROR") as logged:
                        response = client.post("/api/search", json=request)
                    self.assertEqual(response.status_code, 200)
                    events = [json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual([event["type"] for event in events], ["start", "result", "error", "done"])
                    self.assertEqual(events[0]["total"], 2)
                    self.assertEqual(events[1]["detections"][0]["bbox"], [20, 24, 120, 84])
                    self.assertEqual(events[1]["negative_review"]["candidate_count"], 1)
                    self.assertEqual(events[1]["negative_review"]["rejected_count"], 0)
                    self.assertEqual(sum(item["type"] == "image_url" for item in requests[1]["messages"][1]["content"]), 4)
                    self.assertIn("503", events[2]["error"])
                    self.assertIn("busy", events[2]["error"])
                    self.assertLess(len(events[2]["error"]), 1100)
                    self.assertIn(target2["id"], logged.output[0])
                    self.assertIn("HTTP 503", logged.output[0])
                    for output in [response.text, *logged.output]:
                        self.assertNotIn("test-private-key", output)
                        self.assertNotIn("PRIVATE_IMAGE", output)
                    content = requests[0]["messages"][1]["content"]
                    self.assertEqual(sum(item["type"] == "image_url" for item in content), 4)
                    self.assertIn("负样例", content[4]["text"])
                    self.assertIn("备注名称（不是检索类别）", content[4]["text"])
                    self.assertIn("正负外观冲突时负例优先", content[-1]["text"])
                    self.assertEqual(requests[0]["model"], settings.model)
                    # 未传模式时首轮和复核默认关闭思考，只解析 content 中的最终 JSON。
                    for body in requests:
                        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False, "reasoning_effort": "off"})
                        self.assertEqual(body["reasoning_format"], "deepseek")
                        self.assertEqual(body["max_tokens"], 8192)
                    self.assertIn("九宫格", requests[0]["messages"][0]["content"])
                    self.assertIn("反向复查遗漏", content[-1]["text"])
                    invalid = {**request, "examples": [request["examples"][-1]]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 422)
                    invalid = {**request, "examples": [{**request["examples"][0], "bbox": [0, 0, 999, 999]}]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 400)
                    invalid = {**request, "examples": [{**request["examples"][0], "bbox": [20, 20, 10, 30]}]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 422)
                    invalid = {**request, "image_ids": ["f" * 32]}
                    self.assertEqual(client.post("/api/search", json=invalid).status_code, 404)

                    # 模拟先框负例、后框正例且均名为“目标”，检查分组和裁剪顺序不丢图。
                    requests.clear()
                    mixed = {**request, "image_ids": [target["id"]], "examples": [
                        {**request["examples"][2], "label": "目标"},
                        {**request["examples"][0], "label": "目标"},
                    ]}
                    mixed_response = client.post("/api/search", json=mixed)
                    self.assertEqual(mixed_response.status_code, 200)
                    mixed_events = [json.loads(line) for line in mixed_response.text.splitlines()]
                    self.assertEqual(mixed_events[1]["detections"], [])
                    self.assertEqual(mixed_events[1]["negative_review"]["rejected_count"], 1)
                    mixed_content = requests[0]["messages"][1]["content"]
                    self.assertIn("正样例 P1", mixed_content[0]["text"])
                    self.assertIn("负样例 N1", mixed_content[2]["text"])
                    self.assertIn("共 1 个正例、1 个负例", mixed_content[-3]["text"])
                    self.assertEqual(mixed_content[1]["image_url"]["url"], content[1]["image_url"]["url"])
                    self.assertEqual(mixed_content[3]["image_url"]["url"], content[5]["image_url"]["url"])
                    self.assertEqual(requests[0]["temperature"], 0)

                    # 快速模式在定位和负例复核中均关闭思考，并保留完整复核流程。
                    requests.clear()
                    fast_response = client.post("/api/search", json={**mixed, "deep_thinking": False})
                    fast_events = [json.loads(line) for line in fast_response.text.splitlines()]
                    self.assertEqual(fast_events[1]["type"], "result")
                    self.assertEqual(fast_events[1]["negative_review"]["candidate_count"], 1)
                    self.assertEqual(len(requests), 2)
                    for body in requests:
                        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False, "reasoning_effort": "off"})
                        self.assertEqual(body["max_tokens"], 8192)
                    self.assertEqual(client.post("/api/search", json={**mixed, "deep_thinking": "false"}).status_code, 422)

                    # 用户仍可显式开启深度思考，定位和复核必须一起启用。
                    requests.clear()
                    deep_response = client.post("/api/search", json={**mixed, "deep_thinking": True})
                    deep_events = [json.loads(line) for line in deep_response.text.splitlines()]
                    self.assertEqual(deep_events[1]["type"], "result")
                    self.assertEqual(len(requests), 2)
                    for body in requests:
                        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True, "reasoning_effort": "xhigh"})
                        self.assertEqual(body["max_tokens"], 16384)

                    # 思考耗尽预算或只有思考没有答案时，必须报错，不能当成没有目标。
                    for instruction, error_text in [("模拟思考截断", "长度上限"), ("模拟空最终答案", "空内容")]:
                        response = client.post("/api/search", json={**mixed, "instruction": instruction})
                        error_events = [json.loads(line) for line in response.text.splitlines()]
                        self.assertEqual(error_events[1]["type"], "error")
                        self.assertIn(error_text, error_events[1]["error"])
                    # HTTP 200 但字段缺失时，精确报错并保留脱敏最终答案，不能补造评分。
                    with self.assertLogs("web_app.main", level="ERROR") as logged:
                        response = client.post("/api/search", json={**mixed, "instruction": "模拟字段缺失"})
                    failed = [json.loads(line) for line in response.text.splitlines()][1]
                    self.assertEqual(failed["type"], "error")
                    self.assertIn("confidence", failed["error"])
                    self.assertIn("detections", failed["raw_response"])
                    self.assertIn("模型最终答案摘要", logged.output[1])
                    for output in [response.text, *logged.output]:
                        for private in ("test-private-key", "PRIVATE_IMAGE", "PRIVATE_REASONING"):
                            self.assertNotIn(private, output)

    def test_negative_review_validation(self):
        # 只有完整覆盖且明确通过的候选才可以保留，解析失败必须报错。
        review = {"candidate_id": "C1", "decision": "keep", "matched_negative_ids": ["N1"], "reason": "同一结构"}
        result = parse_reviews(json.dumps({"reviews": [review]}), 1, 1)
        self.assertEqual(result[0]["decision"], "reject")
        self.assertEqual(parse_reviews(json.dumps([review]), 1, 1), result)
        with self.assertRaises(ModelError):
            parse_reviews("[]", 1, 1)
        for payload in [{"reviews": []}, {"reviews": [review, review]},
                        {"reviews": [{**review, "candidate_id": "C2"}]},
                        {"reviews": [{**review, "matched_negative_ids": ["N2"]}]},
                        {"reviews": [{**review, "decision": "maybe"}]}]:
            with self.assertRaises(ModelError):
                parse_reviews(json.dumps(payload), 1, 1)

    def test_coordinate_parser(self):
        payload = {"detections": [
            {"label": "目标", "bbox": [-2, 100, 502, 800], "confidence": 0.9},
            {"label": "目标", "bbox": [0, 100, 500, 800], "confidence": 0.8},
            {"label": "目标", "bbox": [600, 100, 900, 500], "confidence": 0.1},
        ]}
        result = parse_detections("```json\n" + json.dumps(payload) + "\n```", 1200, 600, 0.25, {"目标"})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["bbox"], [0, 60, 603, 480])
        # 云端可能省略 detections 外壳；数组经过同样的坐标映射、筛选和去重。
        self.assertEqual(parse_detections(json.dumps(payload["detections"]), 1200, 600, 0.25, {"目标"}), result)
        cloud_raw = '[{"bbox":[248,320,457,610],"label":"圆形","confidence":1}]'
        self.assertEqual(parse_detections(cloud_raw, 400, 300, 0.25, {"圆形"})[0]["bbox"], [99, 96, 183, 183])
        # 使用真实失败日志的字段与坐标，确认别名不会改变归一化比例或评分校验。
        alias_raw = '[{"bbox_2d":[147,213,196,285],"label":"目标","confidence":0.9},{"bbox_2d":[809,222,838,256],"label":"目标","confidence":0.9}]'
        alias_result = parse_detections(alias_raw, 1000, 1000, 0.5, {"目标"})
        self.assertEqual([x["bbox"] for x in alias_result], [[147,213,196,285], [809,222,838,256]])
        for item in [
            {"bbox_2d":[345,506,371,542],"label":"目标"},
            {"bbox":None,"bbox_2d":[345,506,371,542],"label":"目标","confidence":0.9},
            {"bbox":[0,0,10,10],"bbox_2d":[345,506,371,542],"label":"目标","confidence":0.9},
            {"bbox_2d":[345,506,371],"label":"目标","confidence":0.9},
        ]:
            with self.assertRaises(ModelError):
                parse_detections(json.dumps([item]), 1000, 1000, 0.5, {"目标"})
        self.assertEqual(parse_detections("[]", 100, 100, 0, {"目标"}), [])
        self.assertEqual(parse_detections('{"detections":[]}', 100, 100, 0, {"目标"}), [])
        for field, value, error in [("bbox", "0,0,50,50", "bbox"), ("confidence", "0.9", "confidence"),
                                    ("confidence", None, "confidence"), ("confidence", 90, "confidence"),
                                    ("label", "圆形", "label")]:
            item = {"label": "目标", "bbox": [0, 0, 50, 50], "confidence": 0.9, field: value}
            with self.assertRaisesRegex(ModelError, error):
                parse_detections(json.dumps([item]), 100, 100, 0.25, {"目标"})
        for raw in ["not json", '{}', '[{"label":"目标","bbox":[0,0,50,50]}]', '[{"label":"其他","bbox":[0,0,50,50],"confidence":0.9}]',
                    '{"detections":[{"label":"目标","bbox":[0,0,NaN,50],"confidence":0.9}]}',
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
