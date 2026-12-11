"""FastAPI 入口：上传、图片读取及逐图检索结果流。"""

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import connection_settings, load_model_history, load_model_settings, public_connection, save_model_settings, settings
from .images import ImageStore
from .model import ModelClient, ModelError
from .schemas import ImageId, ImageRole, ModelConnection, SavedExamples, SavedInstruction, SceneId, SceneRequest, SearchRequest

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.store = ImageStore(settings)
    config = await asyncio.to_thread(load_model_settings, settings)
    history = await asyncio.to_thread(load_model_history, config)
    # 首次升级将已有连接加入历史，避免切换地址后丢失原来的密钥。
    app.state.model_history = await asyncio.to_thread(save_model_settings, config, history)
    app.state.model = ModelClient(config)
    app.state.configuration_lock = asyncio.Lock()
    try:
        yield
    finally:
        await app.state.model.client.aclose()


app = FastAPI(title="跨图片同类别检索", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # 不回显校验失败时的输入值，尤其不能把错误的 API Key 放入 HTTP 响应。
    errors = [{key: item[key] for key in ("loc", "msg", "type")} for item in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.get("/api/model-settings")
async def model_settings():
    return public_connection(app.state.model.config)


@app.get("/api/model-settings/history")
async def model_connection_history():
    # 不把原始记录返回浏览器，只返回可选 ID、连接信息和密钥是否存在。
    return {"items": [{"id": item["id"], "base_url": item["base_url"], "model": item["model"],
                       "temperature": item["temperature"],
                       "has_api_key": bool(item["api_key"])} for item in app.state.model_history]}


@app.put("/api/model-settings")
async def update_model_settings(request: ModelConnection):
    if not request.model:
        raise HTTPException(400, "请选择或填写模型名称")
    # 保存成功后再切换活动配置；保存失败仍使用上次连接。
    async with app.state.configuration_lock:
        try:
            config = connection_settings(app.state.model.config, request, app.state.model_history)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            history = await asyncio.to_thread(save_model_settings, config, app.state.model_history)
        except OSError as exc:
            raise HTTPException(500, "模型设置保存失败，请检查数据目录写入权限") from exc
        app.state.model.config = config
        app.state.model_history = history
    return public_connection(config)


@app.post("/api/model-settings/models")
async def available_models(request: ModelConnection):
    # 使用表单草稿探测，不会提前改变已保存配置，也不强制模型必须来自列表。
    try:
        config = connection_settings(app.state.model.config, request, app.state.model_history)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        return {"models": await app.state.model.list_models(config)}
    except ModelError as exc:
        logger.error("读取模型列表失败 url=%s model=%s: %s", config.base_url, config.model, exc)
        raise HTTPException(502, str(exc)) from exc


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health():
    status = await app.state.model.health()
    if not status["connected"]:
        logger.warning("模型连接检查失败: %s", status["message"])
    return status


@app.post("/api/images")
async def upload_image(file: UploadFile = File(...), role: ImageRole | None = None, scene_id: SceneId = "default"):
    try:
        # 最多读取限制值再多一个字节，避免把超大上传全部放入内存。
        data = await file.read(settings.max_upload_bytes + 1)
        return await asyncio.to_thread(app.state.store.save, data, file.filename or "image", role, scene_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        await file.close()


@app.get("/api/instructions")
async def instruction_history():
    return {"items": await asyncio.to_thread(app.state.store.instruction_history)}


@app.post("/api/instructions")
async def save_instruction(request: SavedInstruction):
    return await asyncio.to_thread(app.state.store.save_instruction, request.text)


@app.delete("/api/instructions/{instruction_id}", status_code=204)
async def delete_instruction(instruction_id: ImageId):
    await asyncio.to_thread(app.state.store.delete_instruction, instruction_id)


@app.get("/api/scenes")
async def scenes():
    return {"items": await asyncio.to_thread(app.state.store.list_scenes)}


@app.post("/api/scenes")
async def create_scene(request: SceneRequest):
    try:
        return await asyncio.to_thread(app.state.store.create_scene, request.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/history/{role}")
async def image_history(role: ImageRole, scene_id: SceneId = "default"):
    try:
        return await asyncio.to_thread(app.state.store.list_history, role, scene_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.put("/api/history/source/{image_id}")
async def save_examples(image_id: ImageId, request: SavedExamples, scene_id: SceneId = "default"):
    try:
        examples = [example.model_dump(mode="json") for example in request.examples]
        await asyncio.to_thread(app.state.store.remember, "source", image_id, examples, scene_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"saved": True}


@app.delete("/api/history/{role}/{image_id}", status_code=204)
async def remove_history(role: ImageRole, image_id: ImageId, scene_id: SceneId = "default"):
    try:
        await asyncio.to_thread(app.state.store.forget, role, image_id, scene_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.get("/api/images/{image_id}")
async def get_image(image_id: str):
    try:
        path = app.state.store.image_path(image_id)
        info = await asyncio.to_thread(app.state.store.info, image_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return FileResponse(path, media_type="image/png", filename=info["name"], content_disposition_type="inline")


@app.get("/api/images/{image_id}/thumbnail")
async def get_thumbnail(image_id: str):
    try:
        path = app.state.store.image_path(image_id).with_name("thumbnail.jpg")
        await asyncio.to_thread(app.state.store.info, image_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return FileResponse(path, media_type="image/jpeg")


@app.post("/api/search")
async def search(request: SearchRequest):
    store, model = app.state.store, app.state.model
    # 固定整轮配置，包括所有图片和候选复核，其他页面保存设置也不会影响本轮。
    config = model.config
    try:
        # 在开始返回结果流之前验证全部引用和裁剪范围，错误可以直接展示给用户。
        infos = await asyncio.to_thread(lambda: [store.info(image_id) for image_id in request.image_ids])
        examples = await asyncio.to_thread(model.example_content, request, store)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    async def events():
        yield json.dumps({"type": "start", "total": len(infos), "model_connection": {
            "base_url": config.base_url, "model": config.model, "temperature": config.temperature,
        }}, ensure_ascii=False) + "\n"
        for index, info in enumerate(infos):
            started = time.monotonic()
            try:
                result = await model.detect(request, store, info["id"], examples, config)
                event = {"type": "result", **result}
            except (ModelError, FileNotFoundError, ValueError) as exc:
                # 结果流中的失败仍是 HTTP 200，必须单独记入日志才能追查模型错误。
                logger.error("检索失败 image=%s url=%s model=%s temperature=%s deep_thinking=%s elapsed=%.2fs: %s",
                             info["id"], config.base_url, config.model, config.temperature, request.deep_thinking,
                             time.monotonic() - started, exc)
                event = {"type": "error", "image": info, "error": str(exc)}
                raw = getattr(exc, "raw_response", "")
                if raw:
                    # 失败也保留最终答案摘要；先脱敏再截断，日志转义换行防止伪造日志行。
                    if config.api_key:
                        raw = raw.replace(config.api_key, "[REDACTED]")
                    raw = re.sub(r"data:image/[^\s\"']+", "[IMAGE]", raw)
                    raw = raw[:2000]
                    event["raw_response"] = raw
                    logger.error("模型最终答案摘要 image=%s: %s", info["id"], json.dumps(raw, ensure_ascii=False))
            except Exception:
                logger.exception("检索图片 %s 失败", info["id"])
                event = {"type": "error", "image": info, "error": "检索出现内部错误，请检查后端日志"}
            event.update(completed=index + 1, total=len(infos), elapsed=round(time.monotonic() - started, 2))
            yield json.dumps(event, ensure_ascii=False) + "\n"
        yield json.dumps({"type": "done", "total": len(infos)}) + "\n"

    # 每处理一张图立即发送结果；断开连接会取消当前等待的模型请求。
    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
