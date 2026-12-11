"""组织多图正负样例提示词，调用本地视觉模型并解析坐标。"""

import asyncio
import json
import logging
import math
import re
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .images import ImageStore
from .schemas import SearchRequest

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是通过正负视觉样例进行跨图片检索与精确定位的助手。
输入由正样例 P、负样例 N 和唯一一张待检索图 T 组成。每段文字标记只说明紧随其后的图片。
所有样例都是用户框选的物体局部裁剪；只有 T 是待定位的完整图片。

【覆盖整图的检索策略】
任务是找全所有有视觉证据的同类实例，而不是只返回最显著或最像样例的一个。
先分别观察每个 P 的核心结构与每个 N 的排除特征，区分物体本体和无关背景。
对每个正类独立搜索 T：按上/中/下、左/中/右的九宫格从左上到右下逐区扫描，
并检查跨区边界；这些只是观察区域，不是输出框，也不是输入图已经被裁成九张图片。
每区同时检查大、中、小尺度；重点查看远处、暗部、图像边缘、支架附近、遮挡缝隙及重复排列部件。
找到一个实例后继续扫描其余区域，不能假定目标数量等于样例数或只应出现一对。
相邻、成排、大小不同的实例分别确认；不能把多个独立物体合并成一个大框。
寻找相似目标时允许尺度、旋转、透视、光照、颜色、锈蚀和背景变化，不要求与正例像素一致。
部分遮挡时，只要可见的类别关键结构足够且不符合负例，就仍应识别；
不能因为非关键部位不可见而直接漏掉，也不能臆造完全不可见的目标或决定正负的关键部件。
完成首轮后从右下到左上复查尚未确认的区域，核对是否因大小、角度、暗光或遮挡漏掉相似实例。
重复结构只用于提示检查位置，实际是否有目标必须由当前图中的可见证据决定，禁止按对称性补框。

【判定规则，必须先于坐标输出执行】
1. 正样例定义可检索的物体类别及其可见结构、部件组合和状态。同名正样例是同类的不同外观，
   不同名称正样例定义多个待检索类别。类别名仅用于输出标签，不能替代观察图片；“目标”等泛称没有视觉含义。
2. 负样例是明确的排除证据，不是另一个待检索类别，也不是不需要参考的背景图片。
   负样例的名称仅为备注；即使名称与正样例相同或都叫“目标”，其图片中的物体仍必须排除。
3. 负样例优先于正样例和补充文字要求。候选物体即使属于正例的大类别、即使正类匹配评分很高，
   只要其关键结构与状态符合任一负样例，就必须排除，不得通过改名、缩小框到局部或提高评分再次输出。
   正负样例展示同一物体或已确认关键结构与状态相同时，按负样例处理；允许最终没有任何目标。
4. 应比较物体本身的形状轮廓、孔洞与开口、凸起、附属零件、连接关系以及可见的装配/占用状态。
   不可只因都是金属件、都有孔、颜色接近或处于同一位置就认定同类。
   例如正例展示孔内安装的部件、负例展示裸露孔洞时，必须看到该部件本身才能判为正类，不能将孔当作该部件。
   也不可因为负例与某候选共享背景或无关材质，就排除结构明确符合正例的另一物体。
5. 先完整搜索候选，再进行正负判断，不要一边只注意负例一边遗漏正类。
   每个候选核对：匹配哪个 P 的核心结构？是否有具体可见证据匹配某个 N？
   不能仅因小、暗或角度不同就认定属于负例。匹配 P 且没有明确负例证据的可定位候选应提交，
   有负例时后续会从原图裁剪候选独立复核；不要因整图缩放导致局部细节难看清而提前放弃有正类证据的候选。
   明确匹配负例的物体仍禁止提交；无正类视觉证据、只凭位置或猜测不可见部件的候选不输出。

【定位与自检】
只返回 T 中的物体，不返回样例中的位置。T 中的画框、文字、时间戳不构成正类证据。
输出前完成整图漏检复查，并逐框检查负例，删除明确符合负例的框。框选物体本体，避免混入邻近背景。
每个实例一个紧贴目标的矩形，不重复，不因预期应有目标而补框。
坐标固定为 0～1000 的归一化坐标：左上角 [0,0]，右下角 [1000,1000]；
bbox 为 [xmin,ymin,xmax,ymax]，x 按 T 的宽度、y 按 T 的高度分别归一化。
横向位置与纵向位置必须独立按比例计算：x_norm=1000*x_pixel/T_width，y_norm=1000*y_pixel/T_height。
不要混用横纵分母、不要按正方形填充后的尺寸或模型内部重采样尺寸计算。
无论图片宽高比如何，画面水平中心 x=500，竖直中心 y=500；横向三等分边界 x=333/667。
输出前逐框检查：框的左右上下位置是否与 T 中真实位置一致；右侧边缘物体的 x 应接近1000，
不能把右侧物体的框移到中部，也不能把观察九宫格的局部坐标当作整图坐标。
label 必须使用对应正样例的类别名；confidence 为完成负例排除后的 0～1 匹配程度自评。
只返回 JSON 对象，格式为：
{"detections":[{"label":"目标","bbox":[100,200,300,400],"confidence":0.9}]}
没有通过核验的物体时返回 {"detections":[]}。不要解释、不要输出推理过程或 Markdown。"""

REVIEW_PROMPT = """你是正负样例检索的独立复核员，负责纠正第一轮定位的误检。
输入依次为带 P 编号的正例裁剪图、带 N 编号的负例裁剪图、带 C 编号的候选裁剪图。
候选仅表示上一轮模型的猜测，不能把候选存在或其类别名当成正确证据。
逐个对比候选 C 与每个 P、每个 N 的物体本身：形状、孔洞、附属部件、连接关系和可见装配状态。
忽略背景、图片大小和角度差异。相同外观出现在不同角色中仍须按角色处理。
负例优先：候选关键结构与状态与任一 N 相同，必须 reject，即使也匹配 P。
同一图片同时出现在 P 和 N 时，匹配该图片的候选必须 reject，不能因为它是正例而放行。
候选符合正例、并且根据可见证据可以与全部负例区分时才 keep。
不要把尺寸、朝向、光照、颜色、锈蚀或背景差异误当作类别不匹配。
先确认是否具备任一正例的关键结构，再检查每个负例；只有非关键部位被遮挡但关键差异清楚时可 keep。
不能因为候选是从全图找到的小物体就直接 uncertain，先仔细检查当前原图裁剪中实际可见的结构。
候选模糊、缺少区分证据、无法判断结构与状态时为 uncertain；不能把“未看清”当作“不匹配负例”。
不能仅因同为金属、同色或同属大类别就排除不同物体；需比较物体结构与状态。
名称均可为“目标”，正负角色由 P/N 标记决定，不能依赖名称猜测。
只输出 JSON：
{"reviews":[{"candidate_id":"C1","decision":"reject","matched_negative_ids":["N1"],"reason":"与N1的关键结构和状态相同"}]}
每个 C 必须恰好返回一条，decision 只能为 keep/reject/uncertain；matched_negative_ids 为匹配的 N 编号数组，
不匹配时为 []；reason 用简短中文说明可见的判定依据。不要输出坐标、Markdown 或推理过程。"""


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
    # 部分云端模型直接返回检测数组；仅统一外层结构，条目仍逐项严格校验。
    if isinstance(payload, list):
        payload = {"detections": payload}
    if not isinstance(payload, dict) or not isinstance(payload.get("detections"), list):
        raise ModelError("模型输出缺少 detections 数组：应返回 {\"detections\":[...]} 或直接的检测数组；JSON 模式不保证业务字段")
    if len(payload["detections"]) > 200:
        raise ModelError("模型返回超过 200 个框，请缩小检索范围")

    candidates = []
    for index, item in enumerate(payload["detections"], 1):
        if not isinstance(item, dict):
            raise ModelError("模型检测结果必须为对象")
        # Qwen 定位输出有时采用 bbox_2d；仅在 bbox 缺席时接受这个已确认的同义字段。
        bbox = item.get("bbox", item.get("bbox_2d"))
        if "bbox" in item and "bbox_2d" in item and item["bbox"] != item["bbox_2d"]:
            raise ModelError(f"第 {index} 个检测框 bbox 与 bbox_2d 冲突，无法确定坐标")
        score, label = item.get("confidence"), item.get("label")
        # 分字段报告错误，区分字段遗漏、类型错误和模型自行改名，不能凭猜测补评分或类别。
        if (not isinstance(bbox, list) or len(bbox) != 4
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in bbox)):
            raise ModelError(f"第 {index} 个检测框 bbox 无效：必须是包含 4 个有限数字的数组，实际类型 {type(bbox).__name__}")
        if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
            raise ModelError(f"第 {index} 个检测框 confidence 无效：必须是 0～1 的数字，不能缺失或为字符串，实际类型 {type(score).__name__}")
        if not isinstance(label, str) or label not in labels:
            raise ModelError(f"第 {index} 个检测框 label 无效：必须与某个正样例的类别名称完全一致")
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


def parse_reviews(raw: str, count: int, negative_count: int) -> list[dict]:
    # 复核遗漏、重复编号或结构异常都报错，不可把解析失败当成候选已通过。
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ModelError("负例复核没有返回有效 JSON，请重试") from exc
    # 复核与定位采用相同的外层兼容规则，不放松候选覆盖和负例优先校验。
    if isinstance(payload, list):
        payload = {"reviews": payload}
    if not isinstance(payload, dict) or not isinstance(payload.get("reviews"), list):
        raise ModelError("负例复核缺少 reviews 数组")
    expected = {f"C{index}" for index in range(1, count + 1)}
    negative_ids = {f"N{index}" for index in range(1, negative_count + 1)}
    reviews = {}
    for item in payload["reviews"]:
        if not isinstance(item, dict):
            raise ModelError("负例复核条目必须为对象")
        candidate_id, decision = item.get("candidate_id"), item.get("decision")
        matches, reason = item.get("matched_negative_ids"), item.get("reason")
        if (not isinstance(candidate_id, str) or candidate_id not in expected or candidate_id in reviews
                or not isinstance(decision, str) or decision not in {"keep", "reject", "uncertain"}
                or not isinstance(matches, list) or any(not isinstance(value, str) or value not in negative_ids for value in matches)
                or not isinstance(reason, str) or not reason.strip()):
            raise ModelError("负例复核的候选编号、判定或理由不符合约定")
        # 即使模型同时返回 keep 和负例匹配，也按负例优先规则排除。
        reviews[candidate_id] = {"candidate_id": candidate_id, "decision": "reject" if matches else decision,
                                 "matched_negative_ids": matches, "reason": reason.strip()}
    if set(reviews) != expected:
        raise ModelError("负例复核未覆盖全部候选，请重试")
    return [reviews[f"C{index}"] for index in range(1, count + 1)]


class ModelClient:
    def __init__(self, config: Settings):
        self.config = config
        # 请求显式携带连接快照，更新配置无需关闭旧连接，也不会改变正在检索的任务。
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(config.timeout, connect=10), trust_env=False)
        # ponytail: 单路模型推理防止本地显存争抢；服务支持并行后再调整并发数。
        self.semaphore = asyncio.Semaphore(1)

    async def list_models(self, config: Settings | None = None):
        config = config or self.config
        try:
            headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
            response = await self.client.get(config.base_url + "/models", headers=headers, timeout=10)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"获取模型列表失败：HTTP {exc.response.status_code}，请检查 URL 和 API Key") from exc
        except httpx.HTTPError as exc:
            raise ModelError("无法读取模型列表，请检查 URL、网络及接口服务") from exc
        try:
            data = response.json()["data"]
            if not isinstance(data, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                                                or not item["id"].strip() for item in data):
                raise ValueError("模型列表结构无效")
            return list(dict.fromkeys(item["id"] for item in data))
        except (ValueError, KeyError, TypeError) as exc:
            raise ModelError("模型列表格式无效，接口应返回 data 数组及模型 id") from exc

    async def health(self):
        config = self.config
        try:
            available = await self.list_models(config)
            connected = config.model in available
            return {"connected": connected, "model": config.model,
                    "message": "模型已连接" if connected else "接口可用，但未找到配置的模型名称"}
        except ModelError as exc:
            return {"connected": False, "model": config.model, "message": str(exc)}

    def example_content(self, request: SearchRequest, store: ImageStore):
        content = []
        # 按正例、负例分组并独立编号，避免用户交替框选时混淆图像角色。
        for kind in ("positive", "negative"):
            group = [example for example in request.examples if example.kind == kind]
            for index, example in enumerate(group, 1):
                if kind == "positive":
                    caption = f"正样例 P{index}【需要检索】；输出类别名：{json.dumps(example.label, ensure_ascii=False)}。下一张是正例裁剪图。"
                else:
                    caption = (f"负样例 N{index}【必须排除，优先级高于正例】；备注名称（不是检索类别）："
                               f"{json.dumps(example.label, ensure_ascii=False)}。下一张是负例裁剪图；"
                               "待检索图中与其关键结构和状态相同的物体禁止输出，即使也像正例。")
                content.extend([
                    {"type": "text", "text": caption},
                    {"type": "image_url", "image_url": {"url": store.data_url(example.image_id, example.bbox, 512)}},
                ])
        return content

    async def complete(self, system_prompt: str, content: list, deep_thinking: bool = False, config: Settings | None = None) -> str:
        # 定位与复核共用连接、并发限制和异常处理，避免复核绕过错误检查。
        config = config or self.config
        hostname = urlsplit(config.base_url).hostname or ""
        dashscope = (hostname in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com"}
                     or hostname.endswith(".maas.aliyuncs.com"))
        # 文本模型可能接受请求却忽略图片，提前报错，避免把纯文本猜测当视觉检测。
        if dashscope and (config.model == "qwen-plus" or config.model.startswith("qwen-plus-")) and any(item.get("type") == "image_url" for item in content):
            raise ModelError("当前 DashScope 模型 qwen-plus 是文本模型，不能用于图片检索。请在模型设置中选择支持图片输入的视觉模型，例如 qwen3-vl-plus，再保存并应用。")
        payload = {
            "model": config.model,
            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
            # 给思考和最终 JSON 留出共同的输出预算，不将思考正文交给坐标解析器。
            "temperature": config.temperature, "max_tokens": 16384 if deep_thinking else 8192,
            "response_format": {"type": "json_object"},
        }
        if dashscope:
            # 云端兼容接口使用顶层布尔开关，不能传本地模板的 off/xhigh 或 reasoning_format。
            payload["enable_thinking"] = deep_thinking
            if deep_thinking:
                # DashScope VL 的 JSON 模式仅支持非思考；思考时靠提示词约束，最终仍严格校验 JSON。
                payload.pop("response_format")
        else:
            payload["reasoning_format"] = "deepseek"
            payload["chat_template_kwargs"] = {"enable_thinking": deep_thinking,
                                               "reasoning_effort": "xhigh" if deep_thinking else "off"}
        try:
            async with self.semaphore:
                headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
                response = await self.client.post(config.base_url + "/chat/completions", json=payload, headers=headers)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise ModelError("模型请求超时，请减少样例或调高 VLM_TIMEOUT") from exc
        except httpx.HTTPStatusError as exc:
            # 只提取服务错误摘要，不记录请求图片、提示词和鉴权头；密钥在截断前脱敏。
            try:
                error = exc.response.json().get("error", {})
                detail = error.get("message", "") if isinstance(error, dict) else error
            except (ValueError, AttributeError):
                detail = ""
            detail = detail if isinstance(detail, str) else ""
            # 已知协议错误只读取公开的图片限额，重新生成提示，避免短密钥误遮住数量。
            image_limit = re.match(r"At most (\d+) image\(s\) may be provided in one prompt\.", detail)
            if image_limit:
                count = sum(item.get("type") == "image_url" for item in content)
                raise ModelError(
                    f"模型服务返回 HTTP {exc.response.status_code}：服务单次最多允许 {int(image_limit[1])} 张图片，"
                    f"本次发送 {count} 张（样例裁剪和待检索图或复核候选）。"
                    '请在模型服务器的 vLLM 启动参数中设置 --limit-mm-per-prompt \'{"image":32}\' 后重启模型服务；'
                    "当前最多 24 个样例，负例复核每批最多 8 个候选。"
                ) from exc
            if config.api_key:
                detail = detail.replace(config.api_key, "[REDACTED]")
            detail = re.sub(r"data:image/[^\s\"']+", "[IMAGE]", detail)
            detail = " ".join(detail.split())[:1000]
            message = f"模型服务返回 HTTP {exc.response.status_code}"
            raise ModelError(message + (f"：{detail}" if detail else "，请检查模型日志、上下文长度和显存")) from exc
        except httpx.RequestError as exc:
            raise ModelError("无法连接模型服务，请在模型设置中检查 URL 和网络") from exc
        try:
            choice = response.json()["choices"][0]
            raw = choice["message"]["content"]
            if choice.get("finish_reason") == "length":
                raise ModelError("模型思考或最终输出达到长度上限，请减少样例或目标数量后重试")
            if not isinstance(raw, str) or not raw.strip():
                raise ModelError("模型返回了空内容")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError("模型响应结构不符合 chat/completions 协议") from exc
        return raw

    async def complete_validated(self, system_prompt, content, deep_thinking, config, parser):
        # 只对最终答案校验失败重新看图一次，不重试 HTTP/超时，也不替模型补造缺失字段。
        for attempt in range(2):
            raw = await self.complete(system_prompt, content, deep_thinking, config)
            try:
                return raw, parser(raw)
            except ModelError as exc:
                if attempt:
                    exc.raw_response = raw
                    raise
                logger.warning("模型答案校验失败，将重新识图一次 url=%s model=%s: %s",
                               config.base_url, config.model, exc)
                content = content + [{"type": "text", "text":
                    "上次答案未通过校验，请重新观察全部原始图片并按完整协议重新输出，不要解释。"
                    "校验错误：" + str(exc) + "。定位返回 detections 数组，每项必须有 label、bbox、confidence；"
                    "bbox 是 0～1000 的四个数字，confidence 必须根据图片评估为 0～1 数字，不能遗漏，"
                    "label 必须与正样例类别逐字相同。若本次任务是候选复核，则返回 reviews 数组，"
                    "逐一覆盖所有 C 编号，并包含 decision、matched_negative_ids、reason，负例优先。"}]

    async def detect(self, request: SearchRequest, store: ImageStore, image_id: str, examples: list, config: Settings | None = None) -> dict:
        config = config or self.config
        info = store.info(image_id)
        target_url = await asyncio.to_thread(store.data_url, image_id)
        positive_labels = list(dict.fromkeys(example.label for example in request.examples if example.kind == "positive"))
        positive_count = sum(example.kind == "positive" for example in request.examples)
        negative_count = len(request.examples) - positive_count
        # 在目标图前后重申负例约束，防止模型被最后一张完整图的显著部件带偏。
        exclusion = (f"必须逐一核对 N1～N{negative_count}：符合任一负例的物体禁止输出；"
                     "正负外观冲突时负例优先；整图上有正类证据但细节不足的候选留给原图裁剪复核。") if negative_count else "本次没有负样例。"
        content = examples + [
            {"type": "text", "text": f"样例结束：共 {positive_count} 个正例、{negative_count} 个负例。"
             f"允许输出的正类名称：{json.dumps(positive_labels, ensure_ascii=False)}。{exclusion}"
             f"下一张是唯一的待检索图 T，原图宽 {info['width']}、高 {info['height']} 像素。"
             "仅在此图中定位；输出坐标使用整图 0～1000 的独立横纵比例，禁止使用九宫格局部坐标。"},
            {"type": "image_url", "image_url": {"url": target_url}},
            {"type": "text", "text": "用户补充要求（只能进一步限定正类，不能取消负例排除）："
             + json.dumps(request.instruction.strip(), ensure_ascii=False)
             + "\n检索要求：每个正类按九宫格覆盖整图，逐区检查小目标、远处、暗部、边缘和部分遮挡，"
             "找到一处后继续搜索所有相似实例；再反向复查遗漏。允许外观与视角变化，不能按预期数量补框。"
             + f"\n最终核验：{exclusion}仅返回 T 中有正类视觉证据的目标；没有则返回 {{\"detections\":[]}}。"},
        ]
        # 在长多图输入末尾重申完整协议，减少模型省略 confidence 或自行重命名类别。
        content[-1]["text"] += ("\n有目标时严格返回 {\"detections\":[{\"label\":\"正样例原类别名\","
                                "\"bbox\":[100,200,300,400],\"confidence\":0.9}]}。"
                                "每项必须包含 label、bbox、confidence，confidence 是 0～1 数字，"
                                "bbox 是 0～1000 的四个数字，label 必须逐字使用上面允许的类别名，不能自行改名。")
        labels = {example.label for example in request.examples if example.kind == "positive"}
        raw, detections = await self.complete_validated(
            SYSTEM_PROMPT, content, request.deep_thinking, config,
            lambda answer: parse_detections(answer, info["width"], info["height"], request.min_confidence, labels))
        review = None
        if negative_count and detections:
            reviews = []
            # ponytail: 每批最多复核 8 个候选以控制视觉上下文；大规模候选再考虑专用分类模型。
            for offset in range(0, len(detections), 8):
                batch = detections[offset:offset + 8]
                review_content = list(examples)
                for index, detection in enumerate(batch, 1):
                    crop_url = await asyncio.to_thread(store.data_url, image_id, detection["bbox"], 512)
                    review_content.extend([
                        {"type": "text", "text": f"候选 C{index}【待复核，不能默认正确】；下一张仅为候选物体裁剪图。"},
                        {"type": "image_url", "image_url": {"url": crop_url}},
                    ])
                review_content.append({"type": "text", "text": f"复核 C1～C{len(batch)}，共 {len(batch)} 个候选。"
                                       f"逐个对比 P1～P{positive_count} 和 N1～N{negative_count}，负例优先；"
                                       "匹配负例则 reject，无法区分则 uncertain。只返回 reviews JSON。"})
                review_raw, batch_reviews = await self.complete_validated(
                    REVIEW_PROMPT, review_content, request.deep_thinking, config,
                    lambda answer: parse_reviews(answer, len(batch), negative_count))
                for index, item in enumerate(batch_reviews):
                    item.update(candidate_id=f"C{offset + index + 1}", bbox=batch[index]["bbox"], label=batch[index]["label"])
                reviews.extend(batch_reviews)
            kept = [item for item, decision in zip(detections, reviews) if decision["decision"] == "keep"]
            review = {"candidate_count": len(detections), "rejected_count": len(detections) - len(kept), "reviews": reviews}
            detections = kept
        return {"image": info, "detections": detections, "raw_response": raw, "negative_review": review}
