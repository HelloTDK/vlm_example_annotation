"""组织多图正负样例提示词，调用本地视觉模型并解析坐标。"""

import asyncio
import json
import math
import re

import httpx

from .config import Settings
from .images import ImageStore
from .schemas import SearchRequest

SYSTEM_PROMPT = """你是跨图片同类别目标检索与定位助手。
输入包含带有正负标记与类别名称的样例裁剪图，以及最后一张待检索图。
正样例表示要寻找的物体类别；同名的多个正样例表示该类别的不同外观。
不同类别名表示需要同时寻找多个类别。目标应匹配类别，不要求像素、视角、背景完全相同。
负样例表示必须排除的物体或易混淆外观；不要仅因为共享背景或颜色就排除真正的正类。
只定位最后一张待检索图中的目标，不能返回样例图片中的目标。
每个实例分别给出紧贴物体的矩形框，尽量找全，不要给同一实例重复框。
坐标固定为 0～1000 的归一化坐标：左上角 [0,0]，右下角 [1000,1000]；
bbox 为 [xmin,ymin,xmax,ymax]，x 按图片宽度归一化，y 按图片高度归一化。
label 必须使用对应正样例的类别名；confidence 为 0～1 的匹配程度自评。
只返回 JSON 对象，格式为：
{"detections":[{"label":"目标","bbox":[100,200,300,400],"confidence":0.9}]}
没有匹配物体时返回 {"detections":[]}。不要解释，不要输出 Markdown。"""


class ModelError(RuntimeError):
    """模型不可用或返回内容无法安全解析。"""


def intersection_over_union(a, b):
    # 按类别去除高度重合的重复框，保留模型评分较高的结果。
    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - overlap
    return overlap / union if union else 0


def parse_detections(raw: str, width: int, height: int, threshold: float, labels: set[str]) -> list[dict]:
    # 兼容模型偶尔附带的 Markdown 围栏；格式异常明确报错，不能假装没有目标。
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ModelError("模型没有返回有效 JSON，请重试或减少样例数量") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("detections"), list):
        raise ModelError("模型输出缺少 detections 数组")
    if len(payload["detections"]) > 200:
        raise ModelError("模型返回超过 200 个框，请缩小检索范围")

    candidates = []
    for item in payload["detections"]:
        if not isinstance(item, dict):
            raise ModelError("模型检测结果必须为对象")
        bbox, score, label = item.get("bbox"), item.get("confidence"), item.get("label")
        if (not isinstance(bbox, list) or len(bbox) != 4
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in bbox)
                or type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1
                or not isinstance(label, str) or label not in labels):
            raise ModelError("模型返回的坐标、评分或类别不符合约定，请重试")
        if score < threshold:
            continue
        # 允许轻微越界并裁回图内，拒绝倒置框和完全位于图外的框。
        x1, y1, x2, y2 = [min(1000, max(0, value)) for value in bbox]
        if x2 <= x1 or y2 <= y1:
            raise ModelError("模型返回了无效矩形框，请重试")
        pixels = [math.floor(x1 * width / 1000), math.floor(y1 * height / 1000),
                  math.ceil(x2 * width / 1000), math.ceil(y2 * height / 1000)]
        candidates.append({"label": label, "bbox": pixels, "confidence": float(score)})

    detections = []
    for candidate in sorted(candidates, key=lambda item: item["confidence"], reverse=True):
        if not any(candidate["label"] == kept["label"] and intersection_over_union(candidate["bbox"], kept["bbox"]) > 0.65
                   for kept in detections):
            detections.append(candidate)
    return detections


class ModelClient:
    def __init__(self, config: Settings):
        self.config = config
        headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
        self.client = httpx.AsyncClient(base_url=config.base_url + "/", headers=headers,
                                        timeout=httpx.Timeout(config.timeout, connect=10), trust_env=False)
        # ponytail: 单路模型推理防止本地显存争抢；服务支持并行后再调整并发数。
        self.semaphore = asyncio.Semaphore(1)

    async def health(self):
        try:
            response = await self.client.get("models", timeout=10)
            response.raise_for_status()
            available = [item["id"] for item in response.json()["data"]]
            connected = self.config.model in available
            return {"connected": connected, "model": self.config.model,
                    "message": "模型已连接" if connected else "接口可用，但未找到配置的模型名称"}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return {"connected": False, "model": self.config.model, "message": "无法连接模型，请检查服务和 VLM_BASE_URL"}

    def example_content(self, request: SearchRequest, store: ImageStore):
        content = []
        for index, example in enumerate(request.examples, 1):
            kind = "正样例（需要检索）" if example.kind == "positive" else "负样例（需要排除）"
            content.extend([
                {"type": "text", "text": f"样例 {index}：{kind}；类别名称：{example.label}"},
                {"type": "image_url", "image_url": {"url": store.data_url(example.image_id, example.bbox, 512)}},
            ])
        return content

    async def detect(self, request: SearchRequest, store: ImageStore, image_id: str, examples: list) -> dict:
        info = store.info(image_id)
        target_url = await asyncio.to_thread(store.data_url, image_id)
        content = examples + [
            {"type": "text", "text": "以下是唯一需要定位的待检索图。只返回此图中的匹配目标；坐标使用 0～1000。"},
            {"type": "image_url", "image_url": {"url": target_url}},
            {"type": "text", "text": "补充检索要求：" + (request.instruction.strip() or "根据正样例检索同类别物体，并排除负样例。")},
        ]
        payload = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}],
            "temperature": 0.1, "max_tokens": 8192,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            async with self.semaphore:
                response = await self.client.post("chat/completions", json=payload)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise ModelError("模型请求超时，请减少样例或调高 VLM_TIMEOUT") from exc
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"模型服务返回 HTTP {exc.response.status_code}，请检查模型日志、上下文长度和显存") from exc
        except httpx.RequestError as exc:
            raise ModelError("无法连接模型服务，请检查 localhost:7999 或 VLM_BASE_URL") from exc
        try:
            choice = response.json()["choices"][0]
            raw = choice["message"]["content"]
            if choice.get("finish_reason") == "length":
                raise ModelError("模型输出被截断，请减少样例或目标数量后重试")
            if not isinstance(raw, str) or not raw.strip():
                raise ModelError("模型返回了空内容")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError("模型响应结构不符合 chat/completions 协议") from exc
        labels = {example.label for example in request.examples if example.kind == "positive"}
        return {"image": info, "detections": parse_detections(raw, info["width"], info["height"], request.min_confidence, labels),
                "raw_response": raw}
