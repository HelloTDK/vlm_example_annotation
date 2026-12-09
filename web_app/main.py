"""FastAPI 入口：上传、图片读取及逐图检索结果流。"""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .images import ImageStore
from .model import ModelClient, ModelError
from .schemas import SearchRequest

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.store = ImageStore(settings)
    app.state.model = ModelClient(settings)
    try:
        yield
    finally:
        await app.state.model.client.aclose()


app = FastAPI(title="跨图片同类别检索", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health():
    return await app.state.model.health()


@app.post("/api/images")
async def upload_image(file: UploadFile = File(...)):
    try:
        # 最多读取限制值再多一个字节，避免把超大上传全部放入内存。
        data = await file.read(settings.max_upload_bytes + 1)
        return await asyncio.to_thread(app.state.store.save, data, file.filename or "image")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        await file.close()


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
    try:
        # 在开始返回结果流之前验证全部引用和裁剪范围，错误可以直接展示给用户。
        infos = await asyncio.to_thread(lambda: [store.info(image_id) for image_id in request.image_ids])
        examples = await asyncio.to_thread(model.example_content, request, store)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    async def events():
        yield json.dumps({"type": "start", "total": len(infos)}, ensure_ascii=False) + "\n"
        for index, info in enumerate(infos):
            started = time.monotonic()
            try:
                result = await model.detect(request, store, info["id"], examples)
                event = {"type": "result", **result}
            except (ModelError, FileNotFoundError, ValueError) as exc:
                event = {"type": "error", "image": info, "error": str(exc)}
            except Exception:
                logger.exception("检索图片 %s 失败", info["id"])
                event = {"type": "error", "image": info, "error": "检索出现内部错误，请检查后端日志"}
            event.update(completed=index + 1, total=len(infos), elapsed=round(time.monotonic() - started, 2))
            yield json.dumps(event, ensure_ascii=False) + "\n"
        yield json.dumps({"type": "done", "total": len(infos)}) + "\n"

    # 每处理一张图立即发送结果；断开连接会取消当前等待的模型请求。
    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
