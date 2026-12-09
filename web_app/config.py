"""集中管理模型连接与本地图片目录。"""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    # 默认直接连接已经部署的本地模型，可通过环境变量覆盖。
    base_url: str = os.getenv("VLM_BASE_URL", "http://localhost:7999/v1").rstrip("/")
    model: str = os.getenv("VLM_MODEL", "qwen4-35b-a3b")
    api_key: str = os.getenv("VLM_API_KEY", "")
    data_dir: Path = Path(os.getenv("VLM_DATA_DIR", str(Path(__file__).parent / "data")))
    timeout: float = float(os.getenv("VLM_TIMEOUT", "300"))
    max_image_side: int = int(os.getenv("VLM_MAX_IMAGE_SIDE", "1536"))
    max_upload_bytes: int = 20 * 1024 * 1024
    max_image_pixels: int = 32_000_000

    def __post_init__(self):
        if self.timeout <= 0 or not 256 <= self.max_image_side <= 8192:
            raise ValueError("VLM_TIMEOUT 必须大于 0，VLM_MAX_IMAGE_SIDE 必须在 256～8192 之间")


settings = Settings()
