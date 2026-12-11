"""集中管理模型连接与本地图片目录。"""

import os
import json
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

# 每个场景独立限制样例图片数量；待检索图片不限制张数。
SAMPLE_IMAGE_LIMIT = 30


@dataclass(frozen=True)
class Settings:
    # 首次启动使用环境变量或本地预设；界面保存后由 model_settings.json 覆盖。
    base_url: str = os.getenv("VLM_BASE_URL", "http://localhost:7999/v1").rstrip("/")
    model: str = os.getenv("VLM_MODEL", "qwen4-35b-a3b")
    api_key: str = field(default=os.getenv("VLM_API_KEY", ""), repr=False)
    temperature: float = 0.0
    data_dir: Path = Path(os.getenv("VLM_DATA_DIR", str(Path(__file__).parent / "data")))
    timeout: float = float(os.getenv("VLM_TIMEOUT", "300"))
    max_image_side: int = int(os.getenv("VLM_MAX_IMAGE_SIDE", "1536"))
    max_upload_bytes: int = 20 * 1024 * 1024
    max_image_pixels: int = 32_000_000

    def __post_init__(self):
        if self.timeout <= 0 or not 256 <= self.max_image_side <= 8192:
            raise ValueError("VLM_TIMEOUT 必须大于 0，VLM_MAX_IMAGE_SIDE 必须在 256～8192 之间")


settings = Settings()


def connection_settings(current: Settings, request, history=()) -> Settings:
    # 历史引用只允许用于原 URL；改地址后不能把历史密钥发送到另一个服务。
    if request.history_id:
        record = next((item for item in history if item["id"] == request.history_id), None)
        if record is None:
            raise ValueError("模型连接历史不存在，请重新选择")
        if record["base_url"] != request.base_url:
            raise ValueError("接口 URL 已修改，请取消历史选择并重新填写 API Key")
        current = replace(current, base_url=record["base_url"], api_key=record["api_key"])
    # 更换 URL 时不能把旧服务的密钥隐式发送到新服务，需重新填写。
    key = (current.api_key if request.base_url == current.base_url else "") if request.api_key is None else request.api_key.get_secret_value()
    return replace(current, base_url=request.base_url, model=request.model, api_key=key, temperature=request.temperature)


def public_connection(config: Settings) -> dict:
    return {"base_url": config.base_url, "model": config.model, "temperature": config.temperature, "has_api_key": bool(config.api_key)}


def load_model_settings(config: Settings) -> Settings:
    from .schemas import ModelConnection

    path = config.data_dir / "model_settings.json"
    if not path.exists():
        return config
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("history", None)
        request = ModelConnection.model_validate(data)
        if not request.model:
            raise ValueError("模型名称为空")
    except (ValueError, TypeError, AttributeError):
        # 不在启动异常中输出包含密钥的配置内容。
        raise ValueError("model_settings.json 配置无效，请修复或移除该文件后重启") from None
    return connection_settings(config, request)


def load_model_history(config: Settings) -> list[dict]:
    from .schemas import ModelConnection

    path = config.data_dir / "model_settings.json"
    if not path.exists():
        return []
    try:
        records = json.loads(path.read_text(encoding="utf-8")).get("history", [])
        if not isinstance(records, list):
            raise ValueError()
        history = []
        for item in records:
            identifier = item["id"]
            if uuid.UUID(identifier).hex != identifier:
                raise ValueError()
            request = ModelConnection.model_validate({key: item[key] for key in ("base_url", "model", "api_key")} | {"temperature": item.get("temperature", 0.0)})
            if not request.model:
                raise ValueError()
            history.append({"id": identifier, "base_url": request.base_url, "model": request.model, "temperature": request.temperature,
                            "api_key": request.api_key.get_secret_value() if request.api_key else ""})
        return history
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("model_settings.json 连接历史无效，请修复配置文件") from None


def save_model_settings(config: Settings, history=()) -> list[dict]:
    # 相同 URL 和模型更新密钥并移至最前，活动连接与历史一次原子写入。
    matching = next((item for item in history if (item["base_url"], item["model"]) == (config.base_url, config.model)), None)
    active = {"base_url": config.base_url, "model": config.model, "api_key": config.api_key, "temperature": config.temperature}
    record = {"id": matching["id"] if matching else uuid.uuid4().hex, **active}
    updated = [record] + [item for item in history if (item["base_url"], item["model"]) != (config.base_url, config.model)]
    config.data_dir.mkdir(parents=True, exist_ok=True)
    # NamedTemporaryFile 默认权限为 0600，原子替换防止写入失败破坏上次配置。
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.data_dir, delete=False) as temporary:
        try:
            json.dump({**active, "history": updated}, temporary, ensure_ascii=False)
            temporary.close()
            os.replace(temporary.name, config.data_dir / "model_settings.json")
        finally:
            Path(temporary.name).unlink(missing_ok=True)
    return updated
