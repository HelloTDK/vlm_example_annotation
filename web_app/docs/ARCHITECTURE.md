# 代码架构与数据约定

本文描述当前工作区实现，供后续 AI 定位代码。操作与环境变量说明见 [README](../README.md)，修改流程见 [开发指南](DEVELOPMENT.md)。

## 模块地图

| 文件 | 职责与主要符号 | 修改时联动检查 |
| --- | --- | --- |
| `start.sh` | 切到仓库根目录，启动 `web_app.main:app` | README 启动命令、监听地址 |
| `restart.sh` | 按启动命令和工作目录定位进程，正常停止后复用 `start.sh` | README 重启命令、`tests/test_restart.py` |
| `config.py` | 冻结的 `Settings`、环境初值 `settings`、模型配置持久化与公开字段过滤 | 图片限制、模型请求、环境变量说明 |
| `main.py` | `lifespan()` 加载模型连接；配置/模型列表、图片、健康与检索路由 | schema、错误状态码、NDJSON 消费端 |
| `schemas.py` | `Example`、`SavedExamples`、`SearchRequest`，Pydantic 输入校验 | `startSearch()`、导出 JSON、测试 |
| `images.py` | `ImageStore.save/info/validate_bbox/crop/data_url`、历史索引与标注保存 | 所有坐标来源、图片元数据与编码 |
| `model.py` | `SYSTEM_PROMPT`、`REVIEW_PROMPT`、`ModelClient`、两个解析器 | 模型协议、标签、复核、去重、错误隔离 |
| `static/index.html` | 工作台 DOM、表单约束、无障碍属性 | `app.js` 的元素 ID、CSS 选择器 |
| `static/app.js` | 会话状态、历史选择、框选编辑、自动保存、流解析、可视化、下载 | API 与坐标协议 |
| `static/style.css` | 三栏布局、画布显示、响应式样式 | Canvas 显示尺寸与移动端交互 |
| `tests/test_app.py` | `WorkflowTest`，内存模型响应、历史限额与临时图片目录 | 被改行为的断言和模拟返回值 |

没有数据库、后台任务队列、前端包管理或构建产物。`requirements.txt` 列出 FastAPI、uvicorn、Pillow、python-multipart、httpx；Pydantic 随 FastAPI 引入。

## 一次检索如何执行

```mermaid
sequenceDiagram
    participant UI as 浏览器 app.js
    participant API as main.py
    participant Store as ImageStore
    participant Client as ModelClient
    participant VLM as 本地模型服务
    UI->>API: POST /api/images（样例图和目标图分别上传）
    API->>Store: save：校正方向、白底 RGB、落盘
    Store-->>UI: id / name / width / height / url
    Note over UI: 原图像素框选，保存正负角色与类别
    UI->>API: POST /api/search（本轮请求快照）
    API->>Store: 校验全部目标引用与样例裁剪范围
    API->>Client: example_content：正例 P 分组，再负例 N 分组
    API-->>UI: start 事件
    loop 按请求顺序逐张目标图
        API->>Client: detect
        Client->>VLM: complete：全部样例裁剪 + 当前目标整图
        VLM-->>Client: 最终 content 中的归一化 detections JSON
        Note over Client: 校验、阈值筛选、转原图像素、同类去重
        opt 有负例且有候选
            Client->>Store: 从原图裁出候选，每批最多 8 个
            Client->>VLM: complete：全部样例 + 本批候选裁剪
            VLM-->>Client: reviews JSON
            Note over Client: parse_reviews，仅保留明确通过的候选
        end
        API-->>UI: result 或 error 事件
    end
    API-->>UI: done 事件
```

`main.search()` 在开始流之前读取全部目标元数据、完成样例裁剪编码；这时的输入问题返回普通 HTTP 错误。进入结果流后，单图异常转成 `error` 事件并记录 ERROR，继续下一张；日志包含图片 ID、连接、模式和耗时。非预期异常记录堆栈，向前端返回通用错误信息。`start.sh` 加载 `logging.json`，将应用与 uvicorn 的运行、访问日志统一写入 `web_app/logs/app.log` 并轮转。

定位/复核解析失败时，`detect()` 在 ModelError 上附带对应最终答案 `raw_response`，`main.search()` 对 Key 和图片 data URL 脱敏后截断至 2000 字符，写入错误事件的可选 `raw_response` 并记录日志（转义换行）。前端沿用已有模型输出展开区域显示；不携带请求内容或独立思考正文。首轮字段校验分开报告 bbox、confidence、label，格式化错误不能自动生成评分或改名。

`ModelClient.complete()` 共用一个 `httpx.AsyncClient`，单个模型 POST 受 `Semaphore(1)` 限制；健康检查不经过该信号量。信号量只在单个应用进程内生效，不是整台机器的全局锁；增加 uvicorn worker 会增加实际模型并发。多次检索请求的定位、复核调用也可能交错排队。连接变更保持同一 HTTP 客户端和信号量，`main.search()` 捕获冻结的 Settings 快照并传入 `detect/complete`；每次上游调用使用快照的完整 URL 和独立 Authorization 头。

## 坐标链路

| 阶段 | 坐标/尺寸 | 实现位置 |
| --- | --- | --- |
| 上传 | EXIF 校正后宽高；透明区域合成白底；保存 RGB PNG | `ImageStore.save()` |
| 浏览器显示 | Canvas 内部宽高等于图片自然宽高，CSS 只缩放显示 | `loadActiveImage()`、CSS |
| 指针框选 | `x=(clientX-left)*canvas.width/rect.width`；y 独立换算，取整并限制到图内 | `pointerCoords()`、`dragBox()` |
| 请求框 | 原图像素，可为浮点数，宽高均至少 4 像素 | `Example.valid_bbox()` |
| 样例裁剪 | 检查原图边界，左上 floor、右下 ceil；最长边 512，不放大 | `ImageStore.crop/data_url()`、`example_content()` |
| 目标模型输入 | 保持比例、不填充，最长边由 `VLM_MAX_IMAGE_SIDE` 决定，默认 1536 | `ImageStore.data_url()` |
| 首轮模型输出 | `[xmin,ymin,xmax,ymax]`，横纵分别按整图映射到 `0～1000` | `SYSTEM_PROMPT` |
| API 检测框 | 坐标裁到 `[0,1000]` 后，左上乘原图宽高并 floor，右下乘原图宽高并 ceil | `parse_detections()` |
| 候选复核 | 用已转换的原图像素框从原图裁剪，最长边 512 | `ModelClient.detect()` |
| 绘制与导出 | 原图像素；PNG 用独立 Canvas 保持原始分辨率 | `draw()`、`paintBox()`、导出事件 |

例如原图 `200×120`，模型框 `[100,200,600,700]` 转成 `[20,24,120,84]`。不要再按送入模型的缩略图尺寸或网页显示尺寸进行第二次缩放。

`parse_detections()` 先验证条目字段，再跳过低评分条目，再检查裁回图内的矩形是否有效；按评分降序，仅对同名类别执行 IoU `> 0.65` 去重。评分等于阈值时保留，IoU 等于 0.65 时不去重。类别必须属于本轮正例标签集合。原始模型数组最多 200 项，超限直接报错。

## HTTP 与流协议

| 方法与路径 | 输入 | 响应 |
| --- | --- | --- |
| `GET /` | 无 | 工作台 HTML |
| `GET /static/*` | 静态路径 | JavaScript / CSS |
| `GET /api/model-settings` | 无 | `{base_url,model,has_api_key}`，无密钥明文 |
| `PUT /api/model-settings` | `ModelConnection` | 保存并应用，模型名必须非空；返回公开连接字段 |
| `GET /api/model-settings/history` | 无 | `{items:[{id,base_url,model,has_api_key}]}`；不返回密钥 |
| `POST /api/model-settings/models` | `ModelConnection` 草稿，模型名可为空 | 使用草稿请求上游 `/models`，返回 `{models:[]}`，不保存 |
| `GET /api/health` | 无 | `{connected, model, message}`；调用上游 `GET models` 检查模型名 |
| `POST /api/images` | multipart 单个 `file`；可选查询参数 `role=source/target`、`scene_id=default` | 图片元数据；指定 role 时保存到对应场景；该场景样例满额返回 400，目标不限张数，省略仅上传 |
| `GET /api/instructions` | 无 | `{items:[{id,text}]}`，从新到旧的补充要求历史 |
| `POST /api/instructions` | `SavedInstruction`：`{text}` | 去首尾空白后去重保存，返回 `{id,text}`，拒绝空白及超过 2000 字符的文本 |
| `DELETE /api/instructions/{instruction_id}` | 32 位十六进制条目 ID | 删除补充要求条目，返回 204 |
| `GET /api/scenes` | 无 | `{items:[{id,name,source_count,target_count}]}` |
| `POST /api/scenes` | `SceneRequest`：`{name}` | 新建场景目录，去首尾空白，同名返回 400 |
| `GET /api/history/{role}` | `source` / `target`，查询参数 `scene_id` | `{scene_id, limit, items}`；source limit=30，target limit=null，图片元数据附带 `examples` |
| `PUT /api/history/source/{image_id}` | `SavedExamples`：`{examples:[...]}` | 查询参数 `scene_id` 指定场景；校验同图引用和框范围后保存，成功 `{saved:true}` |
| `DELETE /api/history/{role}/{image_id}` | 用途和图片 ID | 按查询参数 `scene_id` 移除历史引用，返回 204，保留磁盘原图 |
| `GET /api/images/{image_id}` | 32 位小写十六进制 ID | 方向校正后的 PNG |
| `GET /api/images/{image_id}/thumbnail` | 同上 | JPEG 缩略图，最大 `360×240` |
| `POST /api/search` | `SearchRequest` JSON | `application/x-ndjson`，每行一个完整 JSON 事件 |

历史接口可以列出按用途保存的图片；当前没有物理删除原图、保存检索任务、恢复整轮会话或导入结果接口。

`ModelConnection.history_id` 可选，测试和保存均通过 `connection_settings()` 在后端解析历史密钥。URL 必须等于该记录的 URL；Key 为 null 保留历史值、空字符串清除、非空更新。`model_settings.json` 顶层保存当前连接，`history` 数组保存带随机 ID 的历史。lifespan 读取两者后将当前连接加入历史，兼容旧文件；保存按 URL + 模型去重前移、更新 Key，通过同一次原子替换写入两者，成功后再更新内存。当前仅支持单进程配置管理。

图片元数据结构为 `{id, name, width, height, url}`，`url` 形如 `/api/images/<id>`，`name` 是去掉路径并截至 200 字符的上传文件名。原始文件名不会用作磁盘目录。

### 请求约束

| 字段 | 默认与约束 |
| --- | --- |
| `examples` | 必填，1～24 个，至少一个 `positive` |
| `examples[].image_id` | 必填，32 位小写十六进制 ID |
| `examples[].kind` | 必填，只能为 `positive` / `negative` |
| `examples[].bbox` | 必填，4 个非负有限数值，宽高均 ≥ 4，实际图片边界由 `crop()` 再验证 |
| `examples[].label` | 默认 `目标`；1～80 字符，去首尾空白后不能空 |
| `image_ids` | 必填，至少 1 项，无张数上限；按首次出现顺序去重 |
| `instruction` | 默认空，最多 2000 字符 |
| `deep_thinking` | 默认 `false`，严格布尔，不接受字符串 `"false"` |
| `min_confidence` | 默认 `0.25`，有限数值，范围 `[0,1]` |

请求和样例均 `extra="forbid"`；前端样例对象里的临时 `id`、`thumbnail` 必须在发送前去掉。结构校验失败由 FastAPI 返回 422；引用不存在返回 404；图片内容不合法或样例超原图范围等返回 400。流开始后的单图失败使用事件表示，HTTP 状态仍可为 200。

### NDJSON 事件

| `type` | 字段 | 语义 |
| --- | --- | --- |
| `start` | `total, model_connection` | 本轮去重后的目标图数量及实际连接 `{base_url,model,temperature}`，不含密钥 |
| `result` | `image, detections, raw_response, negative_review, completed, total, elapsed` | 单图完成；`detections=[]` 是成功但未检出 |
| `error` | `image, error, completed, total, elapsed` | 单图失败；不是空检测结果 |
| `done` | `total` | 全部目标图处理结束，允许包含失败图片 |

`completed` 从 1 开始；`elapsed` 是当前图片处理用时（秒，两位小数），含定位、复核和可能的模型排队，不是本轮累计耗时。正常处理会发送 `done`，取消或连接中断时可能收不到。

检测项为 `{label, bbox, confidence}`。`raw_response` 保留首轮最终答案原文，因此其中的框仍是模型归一化坐标，也可能包含后来被筛掉的候选；界面绘制应使用处理后的 `detections`。

没有触发复核时 `negative_review=null`；触发时结构为：

```json
{
  "candidate_count": 1,
  "rejected_count": 1,
  "reviews": [
    {
      "candidate_id": "C1",
      "decision": "reject",
      "matched_negative_ids": ["N1"],
      "reason": "与负例的关键结构和状态相同",
      "bbox": [20, 24, 120, 84],
      "label": "目标"
    }
  ]
}
```

`candidate_count` 是阈值筛选及去重后的候选数。`rejected_count` 包含 `reject` 和 `uncertain`。模型每批只看到本批 `C1…C8`；`parse_reviews()` 必须收到完整、无重复且合法的编号，`detect()` 再转换为本图全局 C 编号并补上原图框与标签。若返回 `keep` 却列出负例匹配，后端强制改成 `reject`。复核原始文本不单独导出，导出的是解析后的审查记录。

## 模型调用约定

- 上游路径为 `POST chat/completions`，输入是 system 提示词与交错的文字/`image_url` 内容；图片使用 JPEG data URL，不要求模型服务访问本应用图片路径。
- `example_content()` 始终先正例 P，再负例 N；各组内保留用户样例顺序。负例对全部正类生效，没有按类别绑定负例的字段。
- `complete()` 使用连接快照的 `temperature`（默认 0），深度模式 `max_tokens=16384`、快速模式 `8192`。DashScope 官方域名（`dashscope.aliyuncs.com`、`dashscope-intl.aliyuncs.com`、`dashscope-us.aliyuncs.com`、`*.maas.aliyuncs.com`）使用顶层布尔 `enable_thinking`，不发送 `chat_template_kwargs` 和 `reasoning_format`；其他地址保留本地模板协议 `chat_template_kwargs.enable_thinking`、`reasoning_effort=xhigh/off`、`reasoning_format=deepseek`。除云端深度思考外，设置 `response_format={"type":"json_object"}`；云端深度模式通过提示词要求 JSON，后端仍严格校验。DashScope `qwen-plus` 文本系列在带图片时提前报错，防止模型忽略图片后输出猜测。
- 只取 `choices[0].message.content`。即使有思考内容，只要最终答案为空或 `finish_reason=length` 就报错。
- 解析器兼容最终 JSON 外层 Markdown 围栏，以及直接的顶层检测/复核数组（分别等价于 `{"detections":[...]}` / `{"reviews":[...]}`）。坐标仅兼容已确认的 `bbox_2d` 别名：`bbox` 缺席时使用，两者存在但不同则拒绝，不猜测坐标单位或其他字段别名。条目的类别、坐标、评分、复核覆盖与负例优先规则仍严格校验，不从解释文字猜测框。JSON Object 模式不能保证业务字段及模型遵循情况。
- 无负例或无候选时，每张目标图调用一次；有负例且有 K 个候选时调用 `1 + ceil(K/8)` 次。一次请求的全部样例裁剪内容先构造并复用，每批复核仍发送全部正负样例。
- `complete_validated()` 统一定位与复核的调用后校验：仅解析器抛出 ModelError 时追加具体校验要求，使用同一连接快照和原图重新请求一次；再次校验失败附带最终答案给 HTTP 层脱敏记录。网络、HTTP、超时、截断与空答案由 `complete()` 报错，不进入重试。重试不合并前后结果、不默认补字段，复核仍必须成功。没有实际九宫格裁图、多轮补检或自动切片；九宫格只是首轮提示词中的观察要求。

## 前端状态与持久化

| 状态/函数 | 作用与注意事项 |
| --- | --- |
| `state.scene` | 当前场景 ID 与名称，目录卡片通过 `/api/scenes` 读取；切换清空工作区和结果，等待标注保存成功 |
| `state.sources / targets / examples` | 两组图片元数据与选框；样例附带本地编号及预览缩略图 |
| `state.results` | 按目标图 ID 存储 `result/error` 事件的 Map |
| `state.run` | `created_at`、提交时的 `request` 快照、`status` |
| `state.busy / uploading` | 检索、上传或加载历史时锁定输入；历史弹窗开启后使用原生模态交互 |
| `state.selectedExample`、`state.drag` | 按本地标注 ID 选择；创建/移动/缩放只预览，pointerup 提交，Esc/丢失捕获撤销 |
| `historyWrites`、`pendingSaves`、`unsavedExamples` | 顺序发送每次编辑的不可变快照；失败保留最新快照，可点击保存状态重试 |
| `state.picture / pictureId`、`loadVersion` | 只接收最后一次切图加载结果，绘制与导出前检查图片 ID |
| `invalidateResults()` | 清空结果和运行快照；创建/删除/移动/缩放样例、切换正负角色、载入历史样例、移除含样例的源图、新检索会调用 |
| `startSearch()` | 构造请求快照；TextDecoder + 换行缓冲解析流；用 `done` 判断正常结束 |
| `AbortController` | 停止 fetch，保留已完成结果；再次开始会重新检索全部目标 |

任务状态为 `running → completed / completed_with_errors / cancelled / failed`。调整表单、增减目标队列不会自动重写已有请求快照；解释旧结果以 `state.run.request` 为准，不能认为当前表单一定对应旧结果。

JSON 下载包含 `coordinate_system`、`confidence_note`、本轮运行快照（含 `scene={id,name}`）、当前 `source_images/target_images` 和结果事件数组；当前队列可能已在检索后发生变化，原始本轮目标列表见 `request.image_ids`。PNG 下载在浏览器生成，只绘制当前成功结果，保持原图宽高。

服务端保存 `VLM_DATA_DIR/images/<id>/` 下的 `image.png`、`thumbnail.jpg`、`info.json`，另用 `history.json` 保存按用途分组的历史引用与样例标注：

```json
{
  "scenes": [{
    "id": "default", "name": "默认场景",
    "source": [{"image_id": "0123456789abcdef0123456789abcdef", "examples": []}],
    "target": []
  }],
  "instructions": []
}
```

`ImageStore.history()` 使用 Linux `fcntl.flock` 串行化索引读写，`write_history()` 用同目录临时文件原子替换。限额由 `config.SAMPLE_IMAGE_LIMIT=30` 定义：每个场景的 source 最多 30 张、target 无数量上限；已有图更新不占新名额，新图满额时报错，上传事务会清理新图目录。更新标注前检查全部框属于该图、坐标合法，避免部分写入。单图可为纯负例或空框，检索时才要求正例；`SavedExamples` 最多 24 项。历史按新加入的先后排列，编辑不会改变顺序。

`openHistory()` 每次从后端获取最新列表，允许多选；已在当前工作区的图片禁选，添加源图时一并加载原有标注并重新分配本地标注 ID。源图合并后仍受本轮 24 个框上限限制。当前工作区源图最多 30 张；目标图的上传、工作区、历史选择与后端检索请求均无数量上限。

`saveSourceHistory()` 在创建、删除、移动、缩放、正负切换后保存该图全部标注。串行队列防止同一页面的旧保存请求覆盖新快照；不同浏览器共同编辑同图时按最后一次写入覆盖，当前没有多用户版本冲突检测。失败时保留内存标注和可重试快照，离开页面会提醒。图片从工作区移除时不会把删除后的空框写回历史，便于再次选择复用。

`forget()` 只移除历史条目；原图和当前工作区引用不删除，继续编辑已移除的源图会尝试重新加入历史。历史记录上限不限制磁盘原图总数。人工清理原图后，对应历史记录不再展示。旧版本文件没有用途信息，不自动猜测分组；需要重新上传才能从页面加入历史。

当前图片队列、检索结果和任务状态仍只在浏览器内存中，刷新后需从历史重新选择；没有整轮会话恢复或 localStorage 恢复。`tests/check_browser.py` 提供隔离临时服务的可选浏览器回归，使用模拟检索结果验证图上编辑、保存恢复、提交与导出。

补充检索要求通过 `saveInstruction()` 手动保存，`openInstructionHistory()` 复用历史弹窗，使用 `textContent` 显示多行文本，选中后填回输入框。`ImageStore.instruction_history/save_instruction/delete_instruction` 与图片历史共用文件锁和原子写入，在 `history.json` 的 `instructions` 数组保存 `{id,text}`；旧索引缺少该字段时按空历史处理，图片写入保留文本记录。相同文本去首尾空白后复用 ID，不自动覆盖旧条目，保存失败保留当前输入。仅保存和选用文本不改变已有任务快照，下次 `startSearch()` 提交时生效。

场景目录使用 `scenes` 数组持久化：`{id,name,source:[],target:[]}`，创建 ID 为服务端 UUID，默认场景 ID 为 `default`；场景名仅作显示，不用于拼接文件路径。所有图片历史 API 的 `scene_id` 默认 `default`，非法格式返回 422、不存在返回 404。同一原图在不同场景可有独立标注。`history()` 发现旧顶层 source/target 时，在持锁状态下原子迁入默认场景并保留 instructions。`saveSourceHistory()` 捕获提交时的 scene ID；`switchScene()` 等待写入完成且拒绝带未保存失败标注切换。全局补充要求历史不按场景隔离。


## 模型连接配置

`config.load_model_settings()` 在 lifespan 读取 `model_settings.json` 并覆盖连接环境初值。`save_model_settings()` 使用权限为 0600 的同目录临时文件原子替换，API 由 `configuration_lock` 串行化保存，成功后才替换 `app.state.model.config`；失败保留旧连接，重启也读取上次完整保存。配置与图片/场景索引分文件，互不覆盖。当前为单进程服务，多个 worker 的活动配置刷新尚未统一。

`ModelConnection.temperature` 是严格数值，范围 0～2、有限值、默认 0，拒绝字符串与布尔值；当前连接和历史均保存并返回该字段，旧记录缺省补 0，历史按 URL + 模型去重时更新温度。每轮快照把温度透传给定位、复核与格式重试，并随 start/导出记录。

`ModelConnection` 验证 HTTP(S) URL（无用户信息、查询参数、片段、空白）、模型名和 SecretStr 密钥。`connection_settings()` 对省略或 null Key 只保留同 URL 的旧值，新 URL 默认为空密钥；显式空字符串清除。获取模型列表使用表单草稿，不改活动连接；列表失败返回 502，允许离线手动保存模型名。

`ModelClient.list_models()` 验证 `data[].id`，去重保序；`health()` 复用列表读取检查选中名称。`complete()` 使用每轮快照里的模型名、URL、Key；定位与每批复核都显式透传该快照。`start` 事件仅暴露实际 URL、名称和温度，前端写入 `state.run.model_connection` 并随结果导出。`public_connection()` 仅返回 Key 是否存在；422 错误处理去掉输入值，避免错误密钥回显。

`openModelSettings()` 每次读取公开连接字段；`fetchModelList()` 读取表单草稿用于下拉选择；`saveModelSettings()` 保存后刷新健康状态。模型设置弹窗使用原生密码框，关闭时清空密钥草稿，读取/保存/探测期间禁用表单，检索期间禁止打开；不使用 localStorage 保存密钥。`healthVersion` 避免旧健康探测响应覆盖配置变更后的新状态。
