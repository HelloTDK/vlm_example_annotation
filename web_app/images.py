"""图片落盘、方向校正和样例裁剪。"""

import base64
import io
import json
import math
import re
import shutil
import warnings
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import Settings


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

    def save(self, data: bytes, filename: str) -> dict:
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
        except Exception:
            # 写入失败时删除半成品，避免留下不可用图片记录。
            shutil.rmtree(path.parent)
            raise
        return info

    def crop(self, image_id: str, bbox) -> Image.Image:
        info = self.info(image_id)
        x1, y1, x2, y2 = bbox
        if not (0 <= x1 < x2 <= info["width"] and 0 <= y1 < y2 <= info["height"]):
            raise ValueError("样例框超出原图范围，请重新框选")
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
