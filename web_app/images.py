"""图片落盘、方向校正和样例裁剪。"""

import base64
import fcntl
import io
import json
import math
import os
import re
import shutil
import tempfile
import warnings
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import SAMPLE_IMAGE_LIMIT, Settings


class ImageStore:
    def __init__(self, config: Settings):
        self.config = config
        self.root = config.data_dir / "images"
        self.root.mkdir(parents=True, exist_ok=True)

    def image_path(self, image_id: str) -> Path:
        # 文件路径只接受服务端生成的编号，不拼接用户文件名。
        if not re.fullmatch(r"[a-f0-9]{32}", image_id):
            raise FileNotFoundError("图片编号无效")
        return self.root / image_id / "image.png"

    def info(self, image_id: str) -> dict:
        path = self.image_path(image_id).with_name("info.json")
        if not path.is_file():
            raise FileNotFoundError("图片不存在，请重新上传")
        return json.loads(path.read_text(encoding="utf-8"))

    @contextmanager
    def history(self):
        # Linux 文件锁同时保护线程和多个应用进程，避免并发上传突破限额或覆盖标注。
        with (self.root.parent / "history.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.root.parent / "history.json"
            records = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"source": [], "target": []}
            if "scenes" not in records:
                # 原子迁移旧索引，保留图片、正负标注和独立的补充要求历史。
                records["scenes"] = [{"id": "default", "name": "默认场景",
                                      "source": records.pop("source", []), "target": records.pop("target", [])}]
                self.write_history(records)
            # 手动清理过原图后，不再展示无法打开的历史记录。
            for scene in records["scenes"]:
                for role in ("source", "target"):
                    scene[role] = [item for item in scene[role] if self.image_path(item["image_id"]).is_file()]
            yield records

    def write_history(self, records):
        # 同目录临时文件原子替换，写入中断时保留上一份完整索引。
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root.parent, delete=False) as temporary:
            try:
                json.dump(records, temporary, ensure_ascii=False)
                temporary.close()
                os.replace(temporary.name, self.root.parent / "history.json")
            finally:
                Path(temporary.name).unlink(missing_ok=True)

    def find_scene(self, records, scene_id: str):
        scene = next((item for item in records["scenes"] if item["id"] == scene_id), None)
        if scene is None:
            raise FileNotFoundError("场景不存在，请重新选择")
        return scene

    def list_scenes(self) -> list[dict]:
        with self.history() as records:
            return [{"id": scene["id"], "name": scene["name"],
                     "source_count": len(scene["source"]), "target_count": len(scene["target"])}
                    for scene in records["scenes"]]

    def create_scene(self, name: str) -> dict:
        with self.history() as records:
            if any(scene["name"] == name for scene in records["scenes"]):
                raise ValueError("同名场景已存在，请直接选择该目录")
            scene = {"id": uuid4().hex, "name": name, "source": [], "target": []}
            records["scenes"].append(scene)
            self.write_history(records)
            return {"id": scene["id"], "name": name, "source_count": 0, "target_count": 0}

    def list_history(self, role: str, scene_id: str = "default") -> dict:
        with self.history() as records:
            scene = self.find_scene(records, scene_id)
            return {"scene_id": scene_id, "limit": SAMPLE_IMAGE_LIMIT if role == "source" else None, "items": [
                {**self.info(item["image_id"]), "examples": item["examples"]} for item in scene[role]
            ]}

    def instruction_history(self) -> list[dict]:
        with self.history() as records:
            return records.get("instructions", [])

    def save_instruction(self, text: str) -> dict:
        # 与图片历史共用锁和原子写入；相同文本复用原记录，避免重复保存。
        with self.history() as records:
            items = records.setdefault("instructions", [])
            entry = next((item for item in items if item["text"] == text), None)
            if entry is None:
                entry = {"id": uuid4().hex, "text": text}
                items.insert(0, entry)
                self.write_history(records)
            return entry

    def delete_instruction(self, instruction_id: str):
        with self.history() as records:
            records["instructions"] = [item for item in records.get("instructions", []) if item["id"] != instruction_id]
            self.write_history(records)

    def remember(self, role: str, image_id: str, examples=None, scene_id: str = "default"):
        self.info(image_id)
        if examples is not None:
            for example in examples:
                if example["image_id"] != image_id:
                    raise ValueError("标注必须属于当前历史图片")
                self.validate_bbox(image_id, example["bbox"])
        with self.history() as records:
            scene = self.find_scene(records, scene_id)
            entry = next((item for item in scene[role] if item["image_id"] == image_id), None)
            if entry is None:
                if role == "source" and len(scene[role]) >= SAMPLE_IMAGE_LIMIT:
                    raise ValueError(f"该场景样例库已满（最多 {SAMPLE_IMAGE_LIMIT} 张），请先移除不需要的历史记录")
                entry = {"image_id": image_id, "examples": []}
                scene[role].insert(0, entry)
            if examples is not None:
                entry["examples"] = examples
            self.write_history(records)

    def forget(self, role: str, image_id: str, scene_id: str = "default"):
        self.image_path(image_id)
        with self.history() as records:
            # 只移除历史引用，不删除可能仍被当前页面或检索任务使用的原图。
            scene = self.find_scene(records, scene_id)
            scene[role] = [item for item in scene[role] if item["image_id"] != image_id]
            self.write_history(records)

    def save(self, data: bytes, filename: str, role: str | None = None, scene_id: str = "default") -> dict:
        if not data or len(data) > self.config.max_upload_bytes:
            raise ValueError("图片为空或超过 20 MB")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as source:
                    if source.format not in {"PNG", "JPEG", "WEBP", "BMP"}:
                        raise ValueError("仅支持 PNG、JPEG、WebP、BMP 图片")
                    if source.width * source.height > self.config.max_image_pixels:
                        raise ValueError("图片像素总数不能超过 3200 万")
                    if getattr(source, "n_frames", 1) > 1:
                        raise ValueError("请上传静态图片")
                    # 统一方向并以无损 PNG 保存；网页、裁剪和返回坐标使用同一张图。
                    corrected = ImageOps.exif_transpose(source)
                    rgba = corrected.convert("RGBA")
                    normalized = Image.new("RGB", rgba.size, "white")
                    normalized.paste(rgba, mask=rgba.getchannel("A"))
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ValueError("图片无法解码或尺寸过大") from exc

        image_id = uuid4().hex
        path = self.image_path(image_id)
        path.parent.mkdir()
        info = {
            "id": image_id,
            "name": Path(filename.replace("\\", "/")).name[:200] or "未命名图片",
            "width": normalized.width,
            "height": normalized.height,
            "url": f"/api/images/{image_id}",
        }
        try:
            normalized.save(path, "PNG")
            thumbnail = normalized.copy()
            thumbnail.thumbnail((360, 240))
            thumbnail.save(path.with_name("thumbnail.jpg"), "JPEG", quality=85)
            path.with_name("info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
            if role is not None:
                self.remember(role, image_id, scene_id=scene_id)
        except Exception:
            # 写入失败时删除半成品，避免留下不可用图片记录。
            shutil.rmtree(path.parent)
            raise
        return info

    def validate_bbox(self, image_id: str, bbox):
        # 保存标注只校验元数据边界，避免每次编辑都解码大图。
        info = self.info(image_id)
        x1, y1, x2, y2 = bbox
        if not (0 <= x1 < x2 <= info["width"] and 0 <= y1 < y2 <= info["height"]):
            raise ValueError("样例框超出原图范围，请重新框选")

    def crop(self, image_id: str, bbox) -> Image.Image:
        self.validate_bbox(image_id, bbox)
        x1, y1, x2, y2 = bbox
        with Image.open(self.image_path(image_id)) as source:
            return source.crop((math.floor(x1), math.floor(y1), math.ceil(x2), math.ceil(y2)))

    def data_url(self, image_id: str, bbox=None, max_side=None) -> str:
        # 仅缩小送入模型的图像；最终检测坐标始终映射回原图。
        if bbox is not None:
            picture = self.crop(image_id, bbox)
        else:
            with Image.open(self.image_path(image_id)) as source:
                picture = source.copy()
        picture.thumbnail((max_side or self.config.max_image_side,) * 2)
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG", quality=92)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
