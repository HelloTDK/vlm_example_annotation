"""可选浏览器回归：独立临时服务和存储，不连接真实模型；需要另行安装 Playwright。"""

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]


def check(page, base_url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base_url)
    expect(page.locator("#deep-thinking")).not_to_be_checked()
    # 模型列表使用内存响应，保存走真实临时后端；不访问外部模型或 GPU。
    drafts = []
    def models(route):
        drafts.append(route.request.post_data_json)
        route.fulfill(json={"models": ["vision-a", "vision-b"]})
    page.route("**/api/model-settings/models", models)
    page.locator("#model-settings-open").click()
    expect(page.locator("#model-settings-dialog")).to_be_visible()
    expect(page.locator("#connection-temperature")).to_have_value("0")
    page.locator("#connection-url").fill("http://127.0.0.1:9/v1///")
    page.locator("#connection-key").fill("browser-test-secret")
    page.locator("#connection-fetch-models").click()
    expect(page.locator("#connection-model-list")).to_be_visible()
    page.locator("#connection-model-list").select_option("vision-b")
    expect(page.locator("#connection-model")).to_have_value("vision-b")
    assert drafts[-1]["api_key"] == "browser-test-secret"
    page.locator("#connection-model").fill("manual-vision-model")
    page.locator("#connection-temperature").fill("0.2")
    page.locator("#model-settings-save").click()
    expect(page.locator("#model-settings-dialog")).to_be_hidden()
    page.reload()
    page.locator("#model-settings-open").click()
    expect(page.locator("#connection-url")).to_have_value("http://127.0.0.1:9/v1")
    expect(page.locator("#connection-model")).to_have_value("manual-vision-model")
    expect(page.locator("#connection-temperature")).to_have_value("0.2")
    expect(page.locator("#connection-key")).to_have_value("")
    expect(page.locator("#connection-key-status")).to_contain_text("已保存 API Key")
    assert "browser-test-secret" not in page.content()
    # 先切换至另一服务，再从历史选回原连接；Key 不返回页面，保存后后端自动复用。
    page.locator("#connection-url").fill("http://127.0.0.1:9/other/v1")
    page.locator("#connection-key").fill("other-browser-secret")
    page.locator("#connection-model").fill("other-model")
    page.locator("#connection-temperature").fill("1")
    page.locator("#model-settings-save").click()
    expect(page.locator("#model-settings-dialog")).to_be_hidden()
    page.reload()
    page.locator("#model-settings-open").click()
    records = page.request.get(base_url + "/api/model-settings/history").json()["items"]
    original = next(item for item in records if item["model"] == "manual-vision-model")
    page.locator("#connection-history").select_option(original["id"])
    expect(page.locator("#connection-url")).to_have_value("http://127.0.0.1:9/v1")
    expect(page.locator("#connection-model")).to_have_value("manual-vision-model")
    expect(page.locator("#connection-temperature")).to_have_value("0.2")
    expect(page.locator("#connection-key")).to_have_value("")
    assert page.request.get(base_url + "/api/model-settings").json()["model"] == "other-model"
    page.locator("#connection-fetch-models").click()
    expect(page.locator("#connection-fetch-models")).to_be_enabled()
    assert drafts[-1]["history_id"] == original["id"] and drafts[-1]["api_key"] is None
    assert drafts[-1]["temperature"] == 0.2
    assert "browser-test-secret" not in page.content()
    assert "other-browser-secret" not in page.content()
    page.locator("#model-settings-save").click()
    expect(page.locator("#model-settings-dialog")).to_be_hidden()
    assert page.request.get(base_url + "/api/model-settings").json()["has_api_key"]
    page.locator("#model-settings-open").click()
    page.locator("#connection-clear-key").check()
    page.locator("#model-settings-save").click()
    expect(page.locator("#model-settings-dialog")).to_be_hidden()
    assert not page.request.get(base_url + "/api/model-settings").json()["has_api_key"]
    # 获取列表失败仍允许手工配置，关闭未保存草稿也不会改变连接。
    page.unroute("**/api/model-settings/models")
    page.route("**/api/model-settings/models", lambda route: route.fulfill(status=502, json={"detail": "模拟列表读取失败"}))
    page.locator("#model-settings-open").click()
    page.locator("#connection-fetch-models").click()
    expect(page.locator("#model-settings-message")).to_contain_text("模拟列表读取失败")
    page.locator("#connection-model").fill("manual-fallback-model")
    page.locator("#model-settings-save").click()
    expect(page.locator("#model-settings-dialog")).to_be_hidden()
    assert page.request.get(base_url + "/api/model-settings").json()["model"] == "manual-fallback-model"
    page.locator("#model-settings-open").click()
    page.locator("#connection-key").fill("unsaved-secret")
    page.locator("#connection-temperature").fill("0.7")
    page.locator("#model-settings-close").click()
    expect(page.locator("#connection-key")).to_have_value("")
    assert page.request.get(base_url + "/api/model-settings").json()["temperature"] == 0.2
    page.unroute("**/api/model-settings/models")
    instruction = '只找有安装部件的孔位\n排除裸孔 <b>保持文本</b>'
    page.locator("#instruction").fill(instruction)
    page.locator("#instruction-save").click()
    expect(page.locator("#instruction-save")).to_be_enabled()
    page.locator("#instruction-save").click()
    expect(page.locator("#instruction-save")).to_be_enabled()
    page.reload()
    page.locator("#instruction-history").click()
    expect(page.locator(".instruction-entry")).to_have_count(1)
    expect(page.locator(".instruction-entry")).to_have_text(instruction)
    assert page.locator(".instruction-entry b").count() == 0
    page.locator(".instruction-entry").click()
    expect(page.locator("#instruction")).to_have_value(instruction)
    # 用目录卡片新建并进入场景，验证两组图片均归属选中的场景。
    scene_name = "车间 A <b>文字"
    page.locator("#scene-open").click()
    expect(page.locator(".scene-folder")).to_have_count(1)
    page.locator("#scene-new-name").fill(scene_name)
    page.locator("#scene-create-button").click()
    expect(page.locator(".scene-folder")).to_have_count(2)
    assert page.locator(".scene-folder b").count() == 0
    page.get_by_role("button", name=f"选择场景 {scene_name}", exact=True).click()
    expect(page.locator("#scene-name")).to_have_text(scene_name)
    image = Image.new("RGB", (800, 500), "white")
    ImageDraw.Draw(image).rectangle((100, 100, 300, 250), fill="green")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    upload = {"name": "样例.png", "mimeType": "image/png", "buffer": buffer.getvalue()}
    page.locator("#source-upload").set_input_files(upload)
    expect(page.locator(".source-item")).to_have_count(1)
    expect(page.locator("#source-upload")).to_be_enabled()
    page.wait_for_function("state.pictureId === state.activeSource && !state.loading")

    def drag(start, end, cancel=False):
        # 使用实际显示尺寸换算原图坐标，覆盖网页缩放后的指针路径。
        canvas = page.locator("#image-canvas")
        canvas.scroll_into_view_if_needed()
        area = canvas.bounding_box()
        width, height = canvas.evaluate("node => [node.width, node.height]")
        point = lambda xy: (area["x"] + xy[0] * area["width"] / width,
                            area["y"] + xy[1] * area["height"] / height)
        page.mouse.move(*point(start))
        page.mouse.down()
        page.mouse.move(*point(end), steps=6)
        if cancel:
            page.keyboard.press("Escape")
        page.mouse.up()

    def boxes():
        return page.evaluate("examplePayload()")

    def saved():
        page.wait_for_function("pendingSaves === 0 && unsavedExamples.size === 0")

    def near(actual, expected):
        assert all(abs(a - b) <= 1 for a, b in zip(actual, expected)), (actual, expected)

    drag((100, 100), (300, 250))
    expect(page.locator(".example-card")).to_have_count(1)
    expect(page.locator("#annotation-editor")).to_be_visible()
    near(boxes()[0]["bbox"], [100, 100, 300, 250])
    page.locator("#selection-negative").click()
    assert boxes()[0]["kind"] == "negative"
    page.locator("#image-canvas").focus()
    page.keyboard.press("1")
    assert boxes()[0]["kind"] == "positive"
    drag((300, 250), (360, 300))
    near(boxes()[0]["bbox"], [100, 100, 360, 300])
    drag((220, 200), (270, 220))
    near(boxes()[0]["bbox"], [150, 120, 410, 320])
    before = boxes()
    drag((410, 320), (480, 380), cancel=True)
    assert boxes() == before, "Esc 应撤销尚未提交的缩放"
    # 控制点跨过另一边时夹紧到最小宽度，避免倒置框。
    drag((410, 220), (100, 220))
    assert boxes()[0]["bbox"][2] - boxes()[0]["bbox"][0] == 4
    drag((152, 320), (152, 120))
    assert boxes()[0]["bbox"][3] - boxes()[0]["bbox"][1] == 4
    drag((154, 124), (410, 320))
    near(boxes()[0]["bbox"], [150, 120, 410, 320])
    drag((600, 100), (700, 200))
    expect(page.locator(".example-card")).to_have_count(2)
    page.locator("#category").focus()
    page.keyboard.press("Delete")
    assert len(boxes()) == 2, "输入框中的 Delete 不应删除标注"
    page.locator("#image-canvas").focus()
    page.keyboard.press("Delete")
    expect(page.locator(".example-card")).to_have_count(1)
    saved()
    retained = boxes()

    # 刷新后通过历史多选恢复，既恢复图片，也恢复角色和调整后的原图框。
    page.reload()
    page.locator("#scene-open").click()
    page.get_by_role("button", name=f"选择场景 {scene_name}", exact=True).click()
    page.locator("#instruction-history").click()
    page.locator(".instruction-entry").click()
    page.locator("#source-history").click()
    expect(page.locator("#history-dialog")).to_be_visible()
    expect(page.locator(".history-item")).to_have_count(1)
    page.locator(".history-item input").check()
    page.locator("#history-add").click()
    page.wait_for_function("state.pictureId === state.activeSource && !state.loading")
    assert boxes() == retained
    page.locator(".example-info").click()
    expect(page.locator("#annotation-editor")).to_be_visible()
    page.locator("#selection-negative").click()
    assert boxes()[0]["kind"] == "negative"
    page.locator("#selection-positive").click()
    saved()

    page.locator("#target-upload").set_input_files({**upload, "name": "目标.png"})
    expect(page.locator(".target-card")).to_have_count(1)
    expect(page.locator("#target-upload")).to_be_enabled()
    page.locator(".target-remove").click()
    page.locator("#target-history").click()
    page.locator(".history-item input").check()
    page.locator("#history-add").click()
    expect(page.locator(".target-card")).to_have_count(1)

    # 模拟最终模型结果，只验证实际提交的是编辑后的样例，避免占用 GPU。
    submitted = []
    def search(route):
        request = route.request.post_data_json
        submitted.append(request)
        info = page.request.get(base_url + "/api/history/target?scene_id=" + page.evaluate("state.scene.id")).json()["items"][0]
        info.pop("examples")
        events = [{"type": "start", "total": 1},
                  {"type": "result", "image": info, "detections": [{"label": "目标", "bbox": [10, 20, 100, 120], "confidence": 0.9}],
                   "raw_response": "{}", "negative_review": None, "completed": 1, "total": 1, "elapsed": 0.01},
                  {"type": "done", "total": 1}]
        route.fulfill(content_type="application/x-ndjson", body="\n".join(json.dumps(event) for event in events) + "\n")
    page.route("**/api/search", search)
    page.locator("#search-button").click()
    expect(page.locator(".detection-row")).to_have_count(1)
    expect(page.locator("#cancel-button")).to_be_hidden()
    assert submitted[0]["deep_thinking"] is False
    assert submitted[0]["examples"] == retained
    assert submitted[0]["instruction"] == instruction
    with page.expect_download() as download:
        page.locator("#export-json").click()
    payload = json.loads(Path(download.value.path()).read_text())
    assert payload["request"]["examples"] == retained
    assert payload["request"]["instruction"] == instruction
    assert payload["scene"]["name"] == scene_name
    assert "browser-test-secret" not in json.dumps(payload)
    assert "unsaved-secret" not in json.dumps(payload)

    page.locator("#sample-view").click()
    page.locator(".example-info").click()
    page.locator("#selection-negative").click()
    assert page.evaluate("state.results.size") == 0, "编辑样例应清空旧结果"
    saved()
    # 保存失败时保留当前标注，恢复网络后可用同一份快照重试。
    page.route("**/api/history/source/*", lambda route: route.fulfill(status=503, json={"detail": "模拟保存失败"}) if route.request.method == "PUT" else route.continue_())
    page.locator("#selection-positive").click()
    expect(page.locator("#annotation-save-status")).to_have_text("标注保存失败 · 点击重试")
    assert boxes()[0]["kind"] == "positive"
    page.locator("#scene-open").click()
    page.get_by_role("button", name="选择场景 默认场景", exact=True).click()
    expect(page.locator("#scene-message")).to_contain_text("未保存标注")
    expect(page.locator("#scene-name")).to_have_text(scene_name)
    page.locator("#scene-close").click()
    page.unroute("**/api/history/source/*")
    page.locator("#annotation-save-status").click()
    saved()

    for width in (850, 390):
        page.set_viewport_size({"width": width, "height": 1000})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{width}px 横向溢出"
        page.locator("#target-history").click()
        expect(page.locator("#history-dialog")).to_be_visible()
        page.locator("#history-close").click()
        page.locator("#instruction-history").click()
        expect(page.locator(".instruction-entry")).to_have_text(instruction)
        page.locator("#history-close").click()
        page.locator("#scene-open").click()
        expect(page.locator("#scene-dialog")).to_be_visible()
        assert page.locator("#scene-dialog").evaluate("node => node.scrollWidth <= node.clientWidth")
        page.locator("#scene-close").click()
        page.locator("#model-settings-open").click()
        expect(page.locator("#model-settings-dialog")).to_be_visible()
        assert page.locator("#model-settings-dialog").evaluate("node => node.scrollWidth <= node.clientWidth")
        page.locator("#model-settings-close").click()
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.locator("#source-history").click()
    page.locator(".history-remove").click()
    expect(page.locator(".history-item")).to_have_count(0)
    page.locator("#history-close").click()
    expect(page.locator(".source-item")).to_have_count(1)
    assert page.request.get(base_url + "/api/images/" + retained[0]["image_id"]).ok
    page.locator("#instruction-history").click()
    page.locator(".history-remove").click()
    expect(page.locator(".instruction-entry")).to_have_count(0)
    expect(page.locator("#history-list")).to_contain_text("暂无历史要求")
    page.locator("#history-close").click()
    expect(page.locator("#instruction")).to_have_value(instruction)
    # 另一个目录可以独立保存 31 张待检索图；当前工作区和历史恢复均无 30 张限制。
    page.locator("#scene-open").click()
    page.locator("#scene-new-name").fill("场景 B")
    page.locator("#scene-create-button").click()
    expect(page.locator(".scene-folder")).to_have_count(3)
    page.get_by_role("button", name="选择场景 场景 B", exact=True).click()
    expect(page.locator(".source-item")).to_have_count(0)
    expect(page.locator(".target-card")).to_have_count(0)
    page.locator("#source-history").click()
    expect(page.locator(".history-item")).to_have_count(0)
    expect(page.locator("#history-select-all")).to_be_hidden()
    page.locator("#history-close").click()
    page.locator("#target-upload").set_input_files([{**upload, "name": f"目标-{i}.png"} for i in range(31)])
    expect(page.locator(".target-card")).to_have_count(31, timeout=30000)
    expect(page.locator("#target-upload")).to_be_enabled()
    expect(page.locator("#target-count")).to_have_text("31 张")
    page.reload()
    page.locator("#scene-open").click()
    expect(page.get_by_role("button", name="选择场景 场景 B", exact=True)).to_contain_text("待检索 31 张")
    page.get_by_role("button", name="选择场景 默认场景", exact=True).click()
    page.locator("#target-history").click()
    expect(page.locator(".history-item")).to_have_count(0)
    expect(page.locator("#history-select-all")).to_be_visible()
    expect(page.locator("#history-select-all")).to_be_disabled()
    page.locator("#history-close").click()
    page.locator("#scene-open").click()
    page.get_by_role("button", name="选择场景 场景 B", exact=True).click()
    page.locator("#target-history").click()
    expect(page.locator(".history-item")).to_have_count(31)
    expect(page.locator("#history-note")).to_contain_text("不限张数")
    # 全选支持取消和部分选择后的补全，选中数量与添加按钮保持同步。
    page.locator("#history-select-all").click()
    expect(page.locator(".history-item input:checked")).to_have_count(31)
    expect(page.locator("#history-count")).to_have_text("已选 31 张")
    expect(page.locator("#history-select-all")).to_have_text("取消全选")
    page.locator("#history-select-all").click()
    expect(page.locator(".history-item input:checked")).to_have_count(0)
    expect(page.locator("#history-count")).to_have_text("已选 0 张")
    expect(page.locator("#history-add")).to_be_disabled()
    page.locator(".history-item input").first.check()
    expect(page.locator("#history-select-all")).to_have_text("全选当前图片")
    page.locator("#history-select-all").click()
    expect(page.locator(".history-item input:checked")).to_have_count(31)
    page.locator("#history-add").click()
    expect(page.locator(".target-card")).to_have_count(31)
    page.locator("#target-history").click()
    expect(page.locator("#history-select-all")).to_be_disabled()
    expect(page.locator(".history-item input:checked")).to_have_count(0)
    page.locator("#history-close").click()
    page.locator(".target-remove").first.click()
    page.locator("#target-history").click()
    page.locator("#history-select-all").click()
    expect(page.locator(".history-item input:checked")).to_have_count(1)
    expect(page.locator("#history-count")).to_have_text("已选 1 张")
    expect(page.locator(".history-item input:disabled:checked")).to_have_count(0)
    # 移除唯一可选历史后重新统计，不能残留勾选或继续添加已移除图片。
    page.locator(".history-item").filter(has=page.locator("input:checked")).locator(".history-remove").click()
    expect(page.locator("#history-select-all")).to_be_disabled()
    expect(page.locator("#history-add")).to_be_disabled()
    expect(page.locator("#history-count")).to_have_text("已选 0 张")
    page.locator("#history-close").click()
    page.locator("#instruction-history").click()
    expect(page.locator("#history-select-all")).to_be_hidden()
    page.locator("#history-close").click()
    # 切回 A 仍只看到 A 的图片，删除历史的操作也没有影响 B。
    page.locator("#scene-open").click()
    page.get_by_role("button", name=f"选择场景 {scene_name}", exact=True).click()
    page.locator("#target-history").click()
    expect(page.locator(".history-item")).to_have_count(1)
    page.locator("#history-close").click()
    assert not errors, errors


def main():
    # 临时目录隔离所有历史文件，不修改用户正在使用的工作台或图片。
    with tempfile.TemporaryDirectory() as temporary, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()
        base_url = f"http://127.0.0.1:{port}"
        env = {**os.environ, "VLM_DATA_DIR": temporary, "VLM_BASE_URL": "http://127.0.0.1:9/v1"}
        with (Path(temporary) / "server.log").open("w+") as log:
            server = subprocess.Popen([sys.executable, "-m", "uvicorn", "web_app.main:app", "--host", "127.0.0.1", "--port", str(port)],
                                      cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    try:
                        with urlopen(base_url, timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None:
                            log.seek(0)
                            raise RuntimeError(log.read())
                        time.sleep(0.1)
                else:
                    raise RuntimeError("临时服务启动超时")
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(executable_path=os.getenv("BROWSER_EXECUTABLE"), headless=True,
                                                         args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
                    try:
                        page = browser.new_page(viewport={"width": 1440, "height": 1100})
                        check(page, base_url)
                    finally:
                        browser.close()
            finally:
                server.terminate()
                server.wait(timeout=10)
    print("浏览器回归通过：模型连接历史选择/跨服务切换/密钥复用、模型列表/手填/保存恢复/密钥不回显与清除、场景目录隔离、31 张目标历史复用、补充要求历史、框编辑与导出、失败重试、响应式布局")


if __name__ == "__main__":
    main()
