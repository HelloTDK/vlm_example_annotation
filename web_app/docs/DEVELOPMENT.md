# 后续 AI 开发指南

接手时先读 [AGENTS.md](../AGENTS.md) 与 [架构和协议](ARCHITECTURE.md)。以下内容帮助定位任务、验证修改，列出的扩展方向不代表必须实施。

## 按任务定位代码

| 任务/现象 | 先读的符号 | 需要一起核对 |
| --- | --- | --- |
| 同类别漏检、检索要求不生效 | `SYSTEM_PROMPT`、`ModelClient.detect()` | 实际输入分辨率、样例差异、阈值前后候选、是否被复核排除 |
| 负例未排除或正例被误删 | `example_content()`、`REVIEW_PROMPT`、`parse_reviews()` | P/N 顺序、候选原图裁剪、同名正负冲突、`negative_review.reviews` |
| 框整体偏移或缩放不对 | `ImageStore.save()`、`pointerCoords()`、`parse_detections()` | EXIF 后宽高、独立横纵比例、Canvas 自然尺寸、是否重复转换 |
| 历史容量或复用异常 | `ImageStore.history/remember/list_history/forget()`、`openHistory()` | scene_id + role 分组、每场景 30 张样例上限、目标不限张数、文件锁、空标注、当前工作区去重 |
| 图上编辑或保存异常 | `hitAnnotation()`、`dragBox()`、`commitExampleChange()`、`saveSourceHistory()` | 8 个控制点、4 像素下限、Esc 回滚、Del 焦点保护、顺序快照、失败重试 |
| 补充要求历史保存/复用 | `SavedInstruction`、`ImageStore.save_instruction()`、`saveInstruction/openInstructionHistory()` | 空白和长度验证、去重、图片索引兼容、文本安全显示、请求快照 |
| 新增检索参数 | `SearchRequest`、`startSearch()`、`ModelClient.detect/complete()` | 控件、任务锁定、请求快照、定位与复核传参、导出、测试 |
| 模型连接/思考模式兼容 | `ModelConnection`、`config.load/save_model_settings`、`ModelClient.list_models/complete()`、模型设置弹窗 | `/models` 返回 ID、服务模板参数、最终 `content` 与 `finish_reason` |
| 流式结果、进度或停止异常 | `main.search()`、`startSearch()`、`handleSearchEvent()` | HTTP 错误与事件错误、分包中文、`done`、取消后状态与结果保留 |
| 上传、格式、方向或裁剪问题 | `upload_image()`、`ImageStore`、`Example` | 字节/像素限制、动画拒绝、透明底、路径 ID、越界检查 |
| 前端样例/结果关联错误 | `invalidateResults()`、`loadActiveImage()`、`refreshControls()` | 快速切图版本、`pictureId`、按钮锁定、运行快照 |
| JSON 或标注图导出问题 | `export-json/export-image` 事件、`paintBox()` | 原图尺寸、失败图、取消任务、实际请求快照与当前表单差异 |

先找共享函数及全部调用方，再确定修改位置。例如定位与复核都经过 `complete()`，连接和错误处理修复通常应放在这里。

## 开发与检查

在仓库根目录执行：

```bash
git status --short
python -m unittest discover -s web_app/tests -v
node --check web_app/static/app.js
git diff --check
```

启动命令和环境变量见 [README](../README.md)。`Settings` 的环境初值在模块导入时读取，lifespan 再读取界面保存的模型设置覆盖连接字段。URL、Key、模型名、温度可在网页保存后立即用于新检索；其余环境配置变更需重启。应用不自动加载 `.env`。`start.sh` 固定监听 `0.0.0.0:5555`；需要临时改端口可从仓库根目录直接运行：

```bash
mkdir -p web_app/logs
python -m uvicorn web_app.main:app --host 127.0.0.1 --port 5556 --log-config web_app/logging.json
```

`start.sh` 自动创建 `web_app/logs/` 并加载 `logging.json`；启动、访问、运行异常和检索失败统一落在 `web_app/logs/app.log`，按 10 MiB 轮转，保留 5 个备份。直接运行 uvicorn 时也需传入上述日志配置，命令从仓库根目录执行。模型检索失败即使外层 HTTP 为 200 也会记录 ERROR，优先按图片 ID 查找；上游错误摘要脱敏后截断，不要为排查问题打印 API Key、完整提示词或 base64 图片。

Node 只用于可选的 JavaScript 语法检查，不是应用运行依赖。不要为了编辑现有前端而增加构建工具。

同一模型已有测试记录时复用已有结论，不重复运行真实模型推理测试。界面交互改动使用临时服务和模拟响应验证，不消耗真实模型调用。

待检索历史弹窗的「全选当前图片」只作用于当前场景可添加的目标图，支持取消全选；已在工作区及已移除的图片不参与统计，无可选项时禁用。样例历史和补充要求历史不显示该按钮。浏览器回归覆盖 31 张全选/取消、部分勾选补全、跳过已有图片与移除后的状态更新。

### 现有自动测试能证明什么

`tests/test_app.py` 使用 `unittest`、`TemporaryDirectory`、FastAPI `TestClient` 和 `httpx.MockTransport`，不连接真实模型、不调用 GPU。修改后优先在现有测试中增加最小回归断言。

| 测试方法 | 当前覆盖 |
| --- | --- |
| `test_model_temperature_persistence_and_validation` | 温度范围/类型校验、旧文件默认 0、保存/重启/历史恢复、密钥保留与文件权限；快照测试另验证定位和复核保持旧温度、新任务使用新温度 |
| `test_format_validation_retries_once` | 缺评分重试后成功、最多两次、HTTP 429 不重试、原图和连接快照保留、复核重试仍执行负例优先 |
| `test_dashscope_thinking_parameters_and_vision_model` | 官方云端域名识别、定位/复核的布尔思考参数、深度模式不使用 JSON 模式、本地协议保留、文本 qwen-plus 拒绝图片检索 |
| `test_model_connection_history` | 旧连接迁移、历史列表不泄密、测试/保存复用历史 Key、ID 与 URL 校验、保存失败原子性、去重更新与清除、重启后恢复 |
| `test_model_image_limit_error` | 远端单请求图片限额错误显示允许/实际张数与 vLLM 修复参数，短密钥不误遮住公开限额 |
| `test_project_file_logging` | 真实日志配置将 uvicorn 启动、访问与应用中文错误写入同一文件，无重复记录 |
| `test_history_limits_annotations_and_reuse` | 30 张样例限额、超过 30 张目标保存、满额回滚、历史持久化、同图和坐标验证、更新角色与大小、空标注、移除引用保留原图 |
| `test_instruction_history` | 旧索引兼容、非法输入拒绝、多行文本、去重、跨实例持久化、图片与文本历史互不覆盖、删除 |
| `test_scene_migration_isolation_and_unlimited_search` | 旧索引迁移保留标注与补充要求、目录名校验、场景隔离、未知场景拒绝、并发样例限额、35 张目标图完整流 |
| `test_model_settings_save_discovery_and_key_privacy` | 模型列表草稿、完整 URL 和鉴权头、手工模型名、保存失败不切换、0600 权限、重启读取、无密钥回显、保留/清除/新 URL 不复用 Key |
| `test_search_uses_one_connection_snapshot` | 模拟运行中切换连接，两张图及其复核均使用旧快照，新任务使用新 URL/模型/Key |
| `test_workflow_and_invalid_inputs` | 上传与读取、多图正负例分组、目标去重、单图 HTTP 503 隔离、缺正例/越界/倒置/不存在 ID、同名负例优先、深度与快速模式向定位和复核透传、截断与空最终答案 |
| `test_negative_review_validation` | keep 与负例匹配冲突、复核遗漏、重复或非法候选 ID、非法负例 ID、非法判定 |
| `test_coordinate_parser` | 非正方形坐标映射、边界裁回、评分过滤、同类去重、围栏 JSON、空结果、部分非法输出 |
| `test_image_orientation_and_limits` | EXIF 方向、文件名清理、裁剪范围、字节上限 |

以上单元测试不验证浏览器交互、真实模型精度、真实 GPU 取消，也没有穷尽所有图片格式和限制。另有 `tests/check_browser.py`，需在装有 Playwright 和 Chromium 的环境手动运行，使用临时服务与存储、模拟检索结果，覆盖历史恢复、角色切换、移动缩放、Esc/Del、输入框防误删、编辑后提交与导出、保存失败重试及平板/手机布局。设置 `BROWSER_EXECUTABLE` 可指定 Chromium 路径；该脚本不属于默认 unittest 自动发现范围。修改到复核多批编号、不同类别重叠等尚未覆盖的路径时，应针对该路径补回归检查。

测试通过之外，按改动选择必要的验证：

1. **前端交互**：多张源图混合框选正负例；历史多选与容量提示；选中框切换角色、移动、八点缩放与 Del 删除；刷新重选恢复；保存失败重试；切图、删除、取消框选；开始后控件锁定；结果切换与高亮；停止后保留结果；重启检索清空旧结果；窄屏布局；JSON 和原分辨率 PNG 下载。快速连续切图时，显示图片和坐标必须一致。
2. **模型提示词/推理变化**：先用可控合成图检查标签、坐标与正负冲突；再用实际业务正负样例和目标图做修改前后对照。记录参数、候选数、复核原因、最终框和耗时。
3. **流或代理变化**：核对每行 JSON、逐图到达、异常图后的继续处理、取消和提前断流。流式响应已设置 `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`，代理仍需实际验证。

文档修改只需核对事实、链接与差异，不需要调用模型或重启正在使用的服务。README 中的历史验证记录是当时案例，不是本次自动复现结果。

## 排查时容易误判的地方

- **“HTTP 200 就是全成功”**：检索错误可能在 NDJSON `error` 事件中；必须读取到 `done` 才表示本轮流正常结束。
- **“第一张成功后续失败一定是调用过快”**：字段校验失败发生在 HTTP 200 之后，先按 image ID 查看 `模型最终答案摘要` 或页面展开模型输出，确认 bbox/confidence/label。429 或明确限流响应才是限流证据，不要用固定延时掩盖输出格式错误。
- **“单图调用成功说明支持跨图检索”**：vLLM 可能只允许单次 1 张图；定位发送样例数 + 1 张目标图，复核发送样例数 + 最多 8 张候选。当前配置最多需要 32 张，可在模型服务器启动参数中设置 `--limit-mm-per-prompt '{"image":32}'` 并重启；网页参数无法修改远端服务限额。
- **“空检测说明接口坏了”**：合法空结果可能是阈值过滤或负例复核排除；先比较 `raw_response`、`negative_review` 和最终 `detections`。
- **“样例名称控制负例范围”**：负例名称只作备注，全部负例作用于全部正类；同名正负仍按角色处理。
- **“九宫格已经做了切片”**：当前只在提示词中要求观察九宫格，实际目标输入仍是一张整图。
- **“提高思考等级会补回像素”**：目标图缩到默认最长边 1536；思考无法恢复被缩掉的细节。优先查看目标实际输入和原图候选裁剪。
- **“提高阈值就能解决所有误检”**：评分是模型自评，未校准。复核 `uncertain` 也会被排除；阈值改变不能替代视觉证据对照。
- **“输出格式异常可以当空结果”**：这会隐藏模型故障；解析失败必须报错，复核失败不能静默保留候选。
- **“官方接口会固定返回 detections”**：业务字段来自提示词，JSON 模式不保证字段。云端可能直接返回数组，解析器会将其视为 detections/reviews 的内容，条目仍严格校验；不要为消除错误把任意对象或错误信息转换成空结果。
- **“改了表单，旧结果就变了”**：参数在开始检索时快照保存；类别输入只影响之后新建选框。添加/删除/移动/缩放样例和修改正负角色会清空结果，单纯改表单不会重算；选中框时正负工具直接修改当前框。
- **“停止按钮能保证 GPU 马上停止”**：前端只取消 HTTP；服务端 GPU 计算是否立即停止由模型服务实现决定。
- **“增加 worker 只会提升网页吞吐”**：每个进程有自己的模型信号量，会同时增加模型请求并发。

## 当前边界与按需扩展

| 当前边界 | 有明确需求时的最小改动方向 |
| --- | --- |
| 小目标依赖整图缩放与模型能力，没有实际切片 | 先用 `VLM_MAX_IMAGE_SIDE` 做对照；仍漏检且有标注依据时再设计切片、全图坐标映射和跨片去重 |
| 所有样例在每次定位/复核中发送，上限不等于服务上下文保证可容纳 | 出现上下文问题先减少样例；需提高上限时评估视觉 token、耗时与显存 |
| 模型请求单进程内串行；仅答案校验失败自动重试一次，无网络重试或任务恢复 | 明确需要多用户吞吐或断线恢复时再定义并发限制、任务持久化和网络重试语义 |
| 历史图片与标注已持久化，但原图无自动清理、整轮任务不恢复 | 需要会话恢复时再持久化任务与结果；清理原图时处理活动引用，不能只按文件年龄删除 |
| 页面无账号认证，默认监听所有网卡 | 对外或多用户部署时落实认证、访问隔离及配额；已保存密钥不回显到浏览器；用户输入仅通过密码框送往后端 |
| 没有真实业务的精度/召回率基准 | 优化检索前整理固定样例与目标标注，分别统计误检、漏检、定位偏差和耗时 |

上传边界当前为单图 20 MB、3200 万像素；静态 PNG/JPEG/WebP/BMP；每场景样例历史/工作区最多 30 张；待检索图保存、工作区和单次请求不限制张数，样例总数最多 24。带 role 的上传归属 scene_id 指定场景，只有样例图受每场景容量限制；省略 role 时兼容旧的仅上传行为。历史目录上限不代表磁盘文件数量上限，移除记录保留原图。持久化使用 Linux `fcntl` 文件锁，迁移到 Windows 需调整锁实现。变更限制要一起核对配置、schema、前端校验、提示文案和模型上下文容量。

## 可直接交给后续 AI 的任务模板

```text
请在 web_app 中完成：<具体行为变化>。

先读根目录 AGENTS.md、web_app/AGENTS.md，以及 web_app/docs 下与任务有关的文档；
以当前源码为准，检查 git status 并保留已有修改。

复现输入/步骤：<图片引用、正负样例框、类别、参数、操作顺序>。
当前结果：<检测、错误、复核记录或界面行为>。
预期结果：<可验证的行为；如涉及精度，附人工标注和允许的误差>。
限制：<兼容要求、资源或时间限制>。

沿入口到实际处理函数检查所有调用方，给出最小必要修改，代码加中文解释注释。
保留原图像素坐标、负例优先、复核失败报错、逐图失败隔离及流协议。
为新增/修复逻辑补最小回归检查，运行适用的现有检查并更新受影响文档。
交付说明修改文件、验证结果和未验证的部分；没有真实对照时不要宣称精度提升。
```

场景改动重点读 `ImageStore.find_scene/list_scenes/create_scene`、`SceneRequest` 和前端 `loadSceneFolders/switchScene`。使用目录卡片选择应用内分组，实际图片文件仍在统一 images 目录。检索仍逐张进行，没有张数上限不代表处理时间恒定；当前历史列表一次读取并显示所有条目，大规模数据确有性能问题时再分页。浏览器回归已覆盖新建目录、切换隔离、刷新重新选择场景、31 张目标上传及历史多选，原图和旧标注无需搬动。

修改模型连接功能时，验证保存失败和列表失败互不影响活动配置，Key 从不放入公开返回或错误输入回显，跨 URL 不隐式复用 Key。检索入口只捕获一次配置快照，定位和所有复核必须显式透传。浏览器回归包含模型表单、模型列表选择、手动填写、刷新恢复和 Key 清除；内存上游测试验证实际请求的 URL、Authorization 与模型字段。
