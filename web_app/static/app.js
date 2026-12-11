/* 原生 Canvas 负责框选和叠加绘制；所有业务坐标均保存为原图像素。 */
"use strict";

const $ = (id) => document.getElementById(id);
const canvas = $("image-canvas");
const ctx = canvas.getContext("2d");
const state = {
  sources: [], targets: [], examples: [], results: new Map(),
  scene: { id: "default", name: "默认场景" },
  activeSource: null, activeTarget: null, view: "sample", kind: "positive",
  picture: null, pictureId: null, loading: false, drag: null, selectedDetection: -1,
  selectedExample: null,
  busy: false, uploading: false, controller: null, run: null,
};
let toastTimer;
let loadVersion = 0;
let exampleSequence = 0;
let modelSettingsBusy = false;
let modelConnectionHistory = [];
let healthVersion = 0;
const sampleImageLimit = 30;
let historyWrites = Promise.resolve();
let pendingSaves = 0;
const unsavedExamples = new Map();

function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").className = error ? "error" : "";
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, error ? 6500 : 3500);
}

// 通过 DOM 的 textContent 写入文件名、类别和模型输出，避免 HTML 注入。
function element(tag, className = "", text = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

async function apiError(response) {
  try {
    const body = await response.json();
    if (Array.isArray(body.detail)) return body.detail.map((item) => item.msg).join("；");
    return typeof body.detail === "string" ? body.detail : `请求失败：HTTP ${response.status}`;
  } catch { return `请求失败：HTTP ${response.status}`; }
}

async function checkHealth() {
  const version = ++healthVersion;
  const badge = $("model-status");
  badge.disabled = true;
  try {
    const response = await fetch("/api/health");
    if (!response.ok) throw new Error(await apiError(response));
    const health = await response.json();
    if (version !== healthVersion) return;
    badge.className = `status-badge ${health.connected ? "online" : "offline"}`;
    badge.querySelector("span").textContent = health.connected ? `${health.model} · 已连接` : "模型未连接";
    badge.title = health.message + "（点击重新检测）";
  } catch {
    if (version !== healthVersion) return;
    badge.className = "status-badge offline";
    badge.querySelector("span").textContent = "服务未连接";
  } finally { if (version === healthVersion) badge.disabled = false; }
}

function lockModelSettings(locked) {
  modelSettingsBusy = locked;
  for (const id of ["connection-history", "connection-url", "connection-key", "connection-clear-key", "connection-model", "connection-temperature", "connection-model-list", "connection-fetch-models", "model-settings-save", "model-settings-close"])
    $(id).disabled = locked;
}

function clearModelDraft() {
  // 关闭或保存后清空密钥草稿，不写浏览器存储，也不放进检索参数或导出。
  $("connection-key").value = "";
  $("connection-clear-key").checked = false;
  $("connection-model-list").replaceChildren(); $("connection-model-list").hidden = true;
  $("connection-history").value = "";
}

async function openModelSettings() {
  if (state.busy || state.uploading) return;
  state.uploading = true; refreshControls();
  try {
    const [response, historyResponse] = await Promise.all([fetch("/api/model-settings"), fetch("/api/model-settings/history")]);
    for (const item of [response, historyResponse]) if (!item.ok) throw new Error(await apiError(item));
    const config = await response.json();
    modelConnectionHistory = (await historyResponse.json()).items;
    clearModelDraft();
    const history = $("connection-history");
    history.replaceChildren(element("option", "", "手动配置 / 当前连接")); history.firstChild.value = "";
    for (const item of modelConnectionHistory) {
      const option = element("option", "", `${item.base_url} · ${item.model} · ${item.has_api_key ? "已保存 Key" : "无 Key"}`);
      option.value = item.id; history.append(option);
    }
    $("connection-url").value = config.base_url;
    $("connection-model").value = config.model;
    $("connection-temperature").value = config.temperature;
    $("connection-key-status").textContent = config.has_api_key
      ? "已保存 API Key。留空保留当前 URL 的密钥；更换 URL 请重新填写，或勾选清除。"
      : "当前未配置 API Key。需要鉴权时填写，密钥仅发送到后端保存。";
    $("model-settings-message").textContent = "";
    lockModelSettings(false); $("model-settings-dialog").showModal();
  } catch (error) { toast(`模型设置读取失败：${error.message}`, true); }
  finally { state.uploading = false; refreshControls(); }
}

function modelConnectionDraft() {
  return {
    base_url: $("connection-url").value.trim(), model: $("connection-model").value.trim(),
    api_key: $("connection-clear-key").checked ? "" : ($("connection-key").value.trim() || null),
    history_id: $("connection-history").value || null,
    temperature: Number($("connection-temperature").value),
  };
}

async function fetchModelList() {
  if (modelSettingsBusy || !$("connection-url").reportValidity() || !$("connection-temperature").reportValidity()) return;
  const draft = modelConnectionDraft();
  lockModelSettings(true); $("model-settings-message").textContent = "正在读取模型列表…";
  try {
    const response = await fetch("/api/model-settings/models", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(draft),
    });
    if (!response.ok) throw new Error(await apiError(response));
    const { models } = await response.json();
    const list = $("connection-model-list"); list.replaceChildren(element("option", "", "请选择接口返回的模型"));
    list.firstChild.value = "";
    for (const name of models) { const option = element("option", "", name); option.value = name; list.append(option); }
    list.hidden = !models.length;
    if (models.includes(draft.model)) list.value = draft.model;
    else if (!draft.model && models.length) { list.value = models[0]; $("connection-model").value = models[0]; }
    $("model-settings-message").textContent = models.length ? `连接成功，获取到 ${models.length} 个模型。可以选择或手动填写名称。` : "接口连接成功，模型列表为空，可手动填写名称。";
  } catch (error) {
    $("connection-model-list").replaceChildren(); $("connection-model-list").hidden = true;
    $("model-settings-message").textContent = `${error.message}；可手动填写模型名后保存。`;
  } finally { lockModelSettings(false); }
}

async function saveModelSettings(event) {
  event.preventDefault();
  if (modelSettingsBusy || state.busy) return;
  if (!$("model-settings-form").reportValidity()) return;
  const draft = modelConnectionDraft();
  lockModelSettings(true); $("model-settings-message").textContent = "正在保存…";
  try {
    const response = await fetch("/api/model-settings", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(draft),
    });
    if (!response.ok) throw new Error(await apiError(response));
    $("model-settings-dialog").close();
    toast("模型设置已保存，下次检索使用新配置");
    checkHealth();
  } catch (error) { $("model-settings-message").textContent = `保存失败：${error.message}`; }
  finally { lockModelSettings(false); }
}

function activeImage() {
  return state.view === "sample"
    ? state.sources.find((item) => item.id === state.activeSource)
    : state.targets.find((item) => item.id === state.activeTarget);
}

function invalidateResults() {
  state.results.clear();
  state.run = null;
  state.selectedDetection = -1;
  $("progress-track").hidden = true;
}

function refreshControls() {
  const locked = state.busy || state.uploading;
  document.body.classList.toggle("busy", locked);
  for (const id of ["model-settings-open", "scene-open", "scene-new-name", "scene-create-button", "source-upload", "target-upload", "source-history", "target-history", "positive-tool", "negative-tool", "category", "instruction", "instruction-save", "instruction-history", "threshold", "deep-thinking"])
    $(id).disabled = locked;
  $("search-button").disabled = locked || !state.examples.some((item) => item.kind === "positive") || !state.targets.length;
  $("search-button").firstChild.textContent = state.busy ? "正在检索… " : "开始跨图检索 ";
  $("cancel-button").hidden = !state.busy;
  $("export-json").disabled = state.busy || !state.results.size;
  const result = state.results.get(state.activeTarget);
  $("export-image").disabled = state.view !== "result" || result?.type !== "result" || state.loading || state.pictureId !== state.activeTarget;
  if (!state.busy && !state.run) $("progress-text").textContent = "至少添加 1 个正样例和 1 张待检索图片";
  $("source-count").textContent = `${state.sources.length} / ${sampleImageLimit}`;
  $("target-count").textContent = `${state.targets.length} 张`;
  $("result-count").textContent = [...state.results.values()].filter((item) => item.type === "result").length;
  $("sample-view").classList.toggle("active", state.view === "sample");
  $("result-view").classList.toggle("active", state.view === "result");
  $("sample-view").setAttribute("aria-pressed", state.view === "sample");
  $("result-view").setAttribute("aria-pressed", state.view === "result");
  $("canvas-stage").classList.toggle("result-mode", state.view === "result");
  $("canvas-mode").hidden = !activeImage() || state.view !== "sample";
  $("canvas-mode").textContent = state.busy ? "检索中 · 暂停编辑" : `${state.kind === "positive" ? "正样例" : "负样例"} · 拖动框选`;
  $("canvas-mode").classList.toggle("negative-mode", state.kind === "negative");
  for (const kind of ["positive", "negative"]) {
    $(kind + "-tool").classList.toggle("selected", state.kind === kind);
    $(kind + "-tool").setAttribute("aria-pressed", state.kind === kind);
  }
  const selected = selectedExample();
  $("annotation-editor").hidden = !selected;
  if (selected) {
    $("selected-example-label").textContent = `${selected.kind === "positive" ? "正例" : "负例"} · ${selected.label}`;
    $("selection-readout").textContent = `选中标注 · ${selected.label} · [${selected.bbox.join(", ")}]`;
    for (const kind of ["positive", "negative"]) $("selection-" + kind).setAttribute("aria-pressed", selected.kind === kind);
  }
  for (const id of ["selection-positive", "selection-negative", "selection-delete", "selection-clear"]) $(id).disabled = locked;
  $("annotation-save-status").textContent = pendingSaves ? "正在保存标注…" : unsavedExamples.size ? "标注保存失败 · 点击重试" : "标注已自动保存到历史";
  $("annotation-save-status").disabled = locked || pendingSaves > 0 || !unsavedExamples.size;
}

function renderSources() {
  const list = $("source-list");
  list.replaceChildren();
  for (const image of state.sources) {
    const item = element("div", `source-item${state.activeSource === image.id ? " selected" : ""}`);
    const select = element("button");
    select.style.cssText = "padding:0;width:100%;height:100%;display:block";
    select.title = image.name;
    select.setAttribute("aria-label", `标注 ${image.name}`);
    const thumb = document.createElement("img");
    thumb.src = `${image.url}/thumbnail`;
    thumb.alt = image.name;
    select.append(thumb);
    select.onclick = () => { state.activeSource = image.id; setView("sample"); };
    const remove = element("button", "remove-image", "×");
    remove.title = "移除图片及其样例";
    remove.setAttribute("aria-label", `移除 ${image.name}`);
    remove.disabled = state.busy || state.uploading;
    remove.onclick = () => {
      state.sources = state.sources.filter((entry) => entry.id !== image.id);
      const hasExamples = state.examples.some((entry) => entry.image_id === image.id);
      state.examples = state.examples.filter((entry) => entry.image_id !== image.id);
      if (hasExamples) invalidateResults();
      if (state.activeSource === image.id) state.activeSource = state.sources[0]?.id ?? null;
      render(); loadActiveImage();
    };
    item.append(select, remove);
    list.append(item);
  }
}

function renderExamples() {
  const positive = state.examples.filter((item) => item.kind === "positive").length;
  $("example-count").textContent = `正 ${positive} / 负 ${state.examples.length - positive}`;
  const list = $("example-list");
  list.replaceChildren();
  if (!state.examples.length) list.append(element("div", "quiet-empty", "还没有样例，请在图片上拖动框选"));
  for (const example of state.examples) {
    const card = element("div", `example-card${state.selectedExample === example.id ? " selected" : ""}`);
    const thumb = document.createElement("img");
    thumb.src = example.thumbnail || `${state.sources.find((image) => image.id === example.image_id)?.url}/thumbnail`;
    thumb.alt = `${example.label}裁剪图`;
    const info = element("button", "example-info");
    info.setAttribute("aria-label", `编辑${example.label}标注`);
    info.onclick = () => { selectExample(example); setView("sample"); };
    const title = element("strong");
    title.append(element("span", `example-tag${example.kind === "negative" ? " neg" : ""}`, example.kind === "positive" ? "正" : "负"), document.createTextNode(example.label));
    const coords = element("small", "", `[${example.bbox.join(", ")}]`);
    coords.title = state.sources.find((item) => item.id === example.image_id)?.name ?? "";
    info.append(title, coords);
    const remove = element("button", "delete-example", "×");
    remove.title = "删除样例";
    remove.setAttribute("aria-label", `删除${example.label}样例`);
    remove.disabled = state.busy || state.uploading;
    remove.onclick = () => {
      deleteExample(example);
    };
    card.append(thumb, info, remove);
    list.append(card);
  }
}

function renderTargets() {
  const list = $("target-list");
  list.replaceChildren();
  if (!state.targets.length) list.append(element("div", "quiet-empty", "待检索队列为空"));
  for (const image of state.targets) {
    const result = state.results.get(image.id);
    const card = element("div", `target-card${state.view === "result" && state.activeTarget === image.id ? " selected" : ""}`);
    const select = element("button");
    select.style.cssText = "display:flex;align-items:center;gap:9px;flex:1;min-width:0;padding:0;text-align:left";
    select.setAttribute("aria-label", `查看 ${image.name}`);
    const thumb = document.createElement("img");
    thumb.src = `${image.url}/thumbnail`; thumb.alt = image.name;
    const info = element("span", "target-info");
    const status = result?.type === "result" ? `${result.detections.length} 个目标 · ${result.elapsed}s` : result?.type === "error" ? "检索失败 · 点击查看" : state.busy ? "排队 / 检索中" : "待检索";
    const statusClass = result?.type === "result" ? " done" : result?.type === "error" ? " failed" : "";
    info.append(element("span", "target-name", image.name), element("span", `target-status${statusClass}`, status));
    select.append(thumb, info);
    select.onclick = () => { state.activeTarget = image.id; state.selectedDetection = -1; setView("result"); };
    const remove = element("button", "target-remove", "×");
    remove.title = "移除待检索图片";
    remove.setAttribute("aria-label", `移除 ${image.name}`);
    remove.disabled = state.busy || state.uploading;
    remove.onclick = () => {
      state.targets = state.targets.filter((entry) => entry.id !== image.id);
      state.results.delete(image.id);
      if (state.activeTarget === image.id) state.activeTarget = state.targets[0]?.id ?? null;
      render(); loadActiveImage();
    };
    card.append(select, remove); list.append(card);
  }
}

function renderDetails() {
  const list = $("detection-list");
  list.replaceChildren();
  const result = state.view === "result" ? state.results.get(state.activeTarget) : null;
  $("raw-details").hidden = !result?.raw_response;
  $("raw-output").textContent = result?.raw_response
    ? result.raw_response + (result.negative_review ? "\n\n负例复核：\n" + JSON.stringify(result.negative_review, null, 2) : "") : "";
  if (state.view === "sample") {
    $("detail-title").textContent = "框选说明";
    list.append(element("div", "tips", "空白处拖动新建标注；点击已有框或左侧标注选中，拖动控制点缩放、框内拖动移动。选中后按 1 / 2 或工具栏切换正负例，Del 删除，Esc 取消选中。标注会自动保存到历史样例。"));
  } else if (!result) {
    $("detail-title").textContent = "检测结果";
    list.append(element("div", "quiet-empty", state.busy ? "正在等待模型返回此图结果…" : "点击“开始跨图检索”生成检测结果"));
  } else if (result.type === "error") {
    $("detail-title").textContent = "检索失败";
    list.append(element("div", "tips", result.error));
  } else {
    $("detail-title").textContent = `检测结果 · ${result.detections.length} 个目标${result.negative_review ? ` · 复核排除 ${result.negative_review.rejected_count} 个` : ""}`;
    if (!result.detections.length) list.append(element("div", "quiet-empty", "未找到达到评分阈值的目标，可补充正样例或降低阈值后重试"));
    result.detections.forEach((detection, index) => {
      const row = element("button", `detection-row${index === state.selectedDetection ? " selected" : ""}`);
      row.style.width = "100%";
      const text = element("span");
      text.append(element("span", "detection-index", `${index + 1}`), document.createTextNode(detection.label));
      const coords = element("small", "", `[${detection.bbox.join(", ")}]`);
      row.append(text, coords, element("span", "detection-score", detection.confidence.toFixed(2)));
      row.onclick = () => { state.selectedDetection = index; $("selection-readout").textContent = `${detection.label} · 原图坐标 [${detection.bbox.join(", ")}] · 模型评分 ${detection.confidence.toFixed(2)}`; renderDetails(); draw(); };
      list.append(row);
    });
  }
}

function render() { renderSources(); renderExamples(); renderTargets(); renderDetails(); refreshControls(); }

function setView(view) {
  if (state.drag) state.drag = null;
  state.view = view;
  render();
  loadActiveImage();
}

async function loadActiveImage() {
  const version = ++loadVersion;
  const info = activeImage();
  if (selectedExample()?.image_id !== info?.id) state.selectedExample = null;
  state.drag = null;
  $("image-name").textContent = info?.name ?? "尚未选择图片";
  $("image-size").textContent = info ? `${info.width} × ${info.height} px` : "原图坐标";
  $("selection-readout").textContent = "原图坐标 [x1, y1, x2, y2] · 左上角为 (0, 0)";
  $("canvas-empty").hidden = Boolean(info);
  if (!info) {
    state.picture = null; state.pictureId = null; state.loading = false;
    canvas.hidden = true; $("image-loading").hidden = true; refreshControls(); return;
  }
  if (state.pictureId === info.id && state.picture) {
    state.loading = false; canvas.hidden = false; $("image-loading").hidden = true;
    draw(); refreshControls(); return;
  }
  state.loading = true;
  canvas.hidden = true;
  $("image-loading").hidden = false;
  refreshControls();
  const picture = new Image();
  try {
    picture.src = info.url;
    await picture.decode();
    // 快速切图时只接受最后一次加载，避免旧图覆盖新图造成坐标错位。
    if (version !== loadVersion) return;
    state.picture = picture; state.pictureId = info.id;
    canvas.width = picture.naturalWidth; canvas.height = picture.naturalHeight;
    for (const example of state.examples.filter((item) => item.image_id === info.id)) example.thumbnail = exampleThumbnail(example.bbox);
    renderExamples();
    canvas.hidden = false;
    draw();
  } catch {
    if (version === loadVersion) { state.picture = null; state.pictureId = null; toast("图片载入失败，请检查后端或重新上传", true); }
  } finally {
    if (version === loadVersion) { state.loading = false; $("image-loading").hidden = true; refreshControls(); }
  }
}

function paintBox(context, bbox, label, color, scale = 1, emphasized = false) {
  const [x1, y1, x2, y2] = bbox;
  context.strokeStyle = color;
  context.fillStyle = color + (emphasized ? "24" : "0e");
  context.lineWidth = (emphasized ? 3 : 2) * scale;
  context.fillRect(x1, y1, x2 - x1, y2 - y1);
  context.strokeRect(x1, y1, x2 - x1, y2 - y1);
  context.font = `500 ${12 * scale}px "Microsoft YaHei", sans-serif`;
  const textWidth = context.measureText(label).width + 12 * scale;
  const tagHeight = 23 * scale;
  const top = Math.max(0, y1 - tagHeight);
  const left = Math.max(0, Math.min(x1, context.canvas.width - textWidth));
  context.fillStyle = color;
  context.fillRect(left, top, textWidth, tagHeight);
  context.fillStyle = "#ffffff";
  context.fillText(label, left + 6 * scale, top + 16 * scale);
}

function draw() {
  if (!state.picture || state.pictureId !== activeImage()?.id || canvas.hidden) return;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(state.picture, 0, 0);
  const scale = canvas.width / Math.max(1, canvas.getBoundingClientRect().width);
  if (state.view === "sample") {
    state.examples.filter((item) => item.image_id === state.activeSource).forEach((example) => {
      const bbox = state.drag?.exampleId === example.id ? dragBox() : example.bbox;
      paintBox(ctx, bbox, `${example.kind === "positive" ? "+" : "−"} ${example.label}`, example.kind === "positive" ? "#16866b" : "#d5695b", scale, state.selectedExample === example.id);
    });
    if (state.drag?.mode === "create") paintBox(ctx, dragBox(), state.kind === "positive" ? "+ 正样例" : "− 负样例", state.kind === "positive" ? "#16866b" : "#d5695b", scale);
    const selected = selectedExample();
    if (selected) {
      ctx.fillStyle = "white"; ctx.strokeStyle = "#157f6a"; ctx.lineWidth = 1.5 * scale;
      for (const handle of boxHandles(state.drag?.exampleId === selected.id ? dragBox() : selected.bbox)) {
        ctx.fillRect(handle.x - 4 * scale, handle.y - 4 * scale, 8 * scale, 8 * scale);
        ctx.strokeRect(handle.x - 4 * scale, handle.y - 4 * scale, 8 * scale, 8 * scale);
      }
    }
  } else {
    state.results.get(state.activeTarget)?.detections?.forEach((detection, index) => {
      paintBox(ctx, detection.bbox, `${index + 1} ${detection.label} ${detection.confidence.toFixed(2)}`, "#16866b", scale, state.selectedDetection === index);
    });
  }
}

function pointerCoords(event) {
  const rect = canvas.getBoundingClientRect();
  return [Math.round(Math.max(0, Math.min(canvas.width, (event.clientX - rect.left) * canvas.width / rect.width))),
    Math.round(Math.max(0, Math.min(canvas.height, (event.clientY - rect.top) * canvas.height / rect.height)))];
}

// 选中框与拖拽预览分离；只有松手时提交，Esc 或失去捕获会还原原框。
function selectedExample() {
  return state.view === "sample" ? state.examples.find((item) => item.id === state.selectedExample && item.image_id === state.activeSource) : null;
}

function selectExample(example) {
  state.selectedExample = example?.id ?? null;
  if (example) { state.activeSource = example.image_id; state.kind = example.kind; }
  refreshControls(); renderExamples(); draw();
}

function exampleThumbnail(bbox) {
  const thumb = document.createElement("canvas");
  const ratio = Math.min(1, 120 / Math.max(bbox[2] - bbox[0], bbox[3] - bbox[1]));
  thumb.width = Math.max(1, Math.round((bbox[2] - bbox[0]) * ratio));
  thumb.height = Math.max(1, Math.round((bbox[3] - bbox[1]) * ratio));
  thumb.getContext("2d").drawImage(state.picture, bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1], 0, 0, thumb.width, thumb.height);
  return thumb.toDataURL("image/jpeg");
}

function examplePayload(imageId) {
  return state.examples.filter((item) => !imageId || item.image_id === imageId)
    .map(({ image_id, kind, bbox, label }) => ({ image_id, kind, bbox: [...bbox], label }));
}

function saveSourceHistory(imageId, examples = examplePayload(imageId), sceneId = state.scene.id) {
  // 将每次编辑的快照顺序写入，防止慢请求覆盖新标注；失败快照保留用于重试。
  unsavedExamples.set(imageId, examples);
  pendingSaves++;
  refreshControls();
  historyWrites = historyWrites.then(async () => {
    try {
      const response = await fetch(`/api/history/source/${imageId}?scene_id=${sceneId}`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ examples }),
      });
      if (!response.ok) throw new Error(await apiError(response));
      if (unsavedExamples.get(imageId) === examples) unsavedExamples.delete(imageId);
    } catch (error) {
      if (unsavedExamples.get(imageId) === examples) toast(`标注未保存：${error.message}。可点击保存状态重试`, true);
    }
    finally { pendingSaves--; refreshControls(); }
  });
}

function commitExampleChange(imageId) {
  invalidateResults();
  saveSourceHistory(imageId);
  render(); draw();
}

function deleteExample(example = selectedExample()) {
  if (!example || state.busy || state.uploading) return;
  state.drag = null;
  state.examples = state.examples.filter((item) => item.id !== example.id);
  if (state.selectedExample === example.id) state.selectedExample = null;
  commitExampleChange(example.image_id);
}

function boxHandles([x1, y1, x2, y2]) {
  const xm = (x1 + x2) / 2, ym = (y1 + y2) / 2;
  return [["nw", x1, y1], ["n", xm, y1], ["ne", x2, y1], ["e", x2, ym],
    ["se", x2, y2], ["s", xm, y2], ["sw", x1, y2], ["w", x1, ym]]
    .map(([name, x, y]) => ({ name, x, y }));
}

function hitAnnotation(point) {
  const selected = selectedExample();
  const rect = canvas.getBoundingClientRect();
  if (selected) {
    // 小框的控制点可能重叠，按屏幕距离选最近点，避免总是命中左上角而无法放大。
    const handle = boxHandles(selected.bbox).map((item) => ({ ...item,
      distance: Math.hypot((point[0] - item.x) * rect.width / canvas.width, (point[1] - item.y) * rect.height / canvas.height),
    })).filter((item) => item.distance <= 8).sort((a, b) => a.distance - b.distance)[0];
    if (handle) return { example: selected, handle: handle.name };
  }
  // 重叠框优先选择最后绘制的框；也可通过左侧列表精确选择被覆盖的框。
  const example = [...state.examples].reverse().find((item) => item.image_id === state.activeSource
    && point[0] >= item.bbox[0] && point[0] <= item.bbox[2] && point[1] >= item.bbox[1] && point[1] <= item.bbox[3]);
  return example ? { example, handle: null } : null;
}

function dragBox() {
  const { start, end, mode, original, handle } = state.drag;
  if (mode === "create") return [Math.min(start[0], end[0]), Math.min(start[1], end[1]), Math.max(start[0], end[0]), Math.max(start[1], end[1])];
  if (mode === "move") {
    // 整体夹紧位移而非四个端点，靠近图边时保持原宽高。
    const dx = Math.max(-original[0], Math.min(canvas.width - original[2], end[0] - start[0]));
    const dy = Math.max(-original[1], Math.min(canvas.height - original[3], end[1] - start[1]));
    return [original[0] + dx, original[1] + dy, original[2] + dx, original[3] + dy];
  }
  const box = [...original];
  if (handle.includes("w")) box[0] = Math.min(end[0], box[2] - 4);
  if (handle.includes("e")) box[2] = Math.max(end[0], box[0] + 4);
  if (handle.includes("n")) box[1] = Math.min(end[1], box[3] - 4);
  if (handle.includes("s")) box[3] = Math.max(end[1], box[1] + 4);
  return box;
}

canvas.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || state.drag || state.view !== "sample" || state.loading || state.busy || state.uploading
      || !state.picture || state.pictureId !== state.activeSource) return;
  event.preventDefault(); canvas.focus({ preventScroll: true });
  const point = pointerCoords(event);
  // Shift 拖动强制新建，允许在已有大框内部标注另一个目标。
  const hit = event.shiftKey ? null : hitAnnotation(point);
  selectExample(hit?.example);
  if (!hit && state.examples.length >= 24) return toast("正负样例总数最多为 24 个，请删除部分样例后再添加", true);
  canvas.setPointerCapture(event.pointerId);
  state.drag = { start: point, end: point, pointerId: event.pointerId, mode: hit ? (hit.handle ? "resize" : "move") : "create",
    exampleId: hit?.example.id, original: hit ? [...hit.example.bbox] : null, handle: hit?.handle };
});
canvas.addEventListener("pointermove", (event) => {
  const point = pointerCoords(event);
  $("pointer-position").textContent = `x: ${point[0]} · y: ${point[1]}`;
  if (!state.drag || state.drag.pointerId !== event.pointerId) {
    const hit = state.view === "sample" && !state.busy && !state.uploading ? hitAnnotation(point) : null;
    canvas.style.cursor = state.view !== "sample" ? "default" : hit?.handle ? `${hit.handle}-resize` : hit ? "move" : "crosshair";
    return;
  }
  state.drag.end = point;
  $("selection-readout").textContent = `选框原图坐标 [${dragBox().join(", ")}]`;
  draw();
});
canvas.addEventListener("pointerup", (event) => {
  if (!state.drag || state.drag.pointerId !== event.pointerId) return;
  state.drag.end = pointerCoords(event);
  const drag = state.drag, bbox = dragBox();
  state.drag = null;
  if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);
  if (drag.mode !== "create") {
    const example = selectedExample();
    if (example && bbox.some((value, index) => value !== example.bbox[index])) {
      example.bbox = bbox; example.thumbnail = exampleThumbnail(bbox);
      commitExampleChange(example.image_id);
    } else { refreshControls(); draw(); }
    return;
  }
  if (bbox[2] - bbox[0] < 4 || bbox[3] - bbox[1] < 4) { draw(); return; }
  const example = { id: ++exampleSequence, image_id: state.activeSource, kind: state.kind, bbox,
    label: $("category").value.trim() || "目标", thumbnail: exampleThumbnail(bbox) };
  state.examples.push(example);
  selectExample(example);
  commitExampleChange(example.image_id);
});
canvas.addEventListener("pointercancel", () => { state.drag = null; refreshControls(); draw(); });
canvas.addEventListener("lostpointercapture", () => { if (state.drag) { state.drag = null; refreshControls(); draw(); } });

function setKind(kind) {
  if (state.busy || state.uploading) return;
  state.kind = kind;
  state.drag = null;
  const example = selectedExample();
  if (example && example.kind !== kind) { example.kind = kind; commitExampleChange(example.image_id); }
  else { refreshControls(); draw(); }
}

async function switchScene(scene) {
  if (state.busy || state.uploading) return;
  if (scene.id === state.scene.id) { $("scene-dialog").close(); return; }
  // 等待旧场景的保存队列完成；失败时保留工作区，避免把未保存框丢在旧场景。
  state.uploading = true; refreshControls();
  try {
    await historyWrites;
    if (unsavedExamples.size) throw new Error("请先关闭目录窗口，点击保存状态重试未保存标注，再切换场景");
    state.scene = { id: scene.id, name: scene.name };
    state.sources = []; state.targets = []; state.examples = [];
    state.activeSource = null; state.activeTarget = null; state.selectedExample = null;
    state.drag = null; state.picture = null; state.pictureId = null;
    invalidateResults();
    $("scene-name").textContent = scene.name;
    $("scene-dialog").close(); setView("sample");
    toast(`已进入场景「${scene.name}」，可上传或从该场景历史中选择图片`);
  } catch (error) { $("scene-message").textContent = error.message; }
  finally { state.uploading = false; render(); }
}

async function loadSceneFolders() {
  const response = await fetch("/api/scenes");
  if (!response.ok) throw new Error(await apiError(response));
  const { items } = await response.json();
  const list = $("scene-list"); list.replaceChildren();
  for (const scene of items) {
    const folder = element("button", "scene-folder");
    folder.setAttribute("aria-label", `选择场景 ${scene.name}`);
    folder.setAttribute("aria-current", scene.id === state.scene.id ? "true" : "false");
    const icon = element("span", "folder-icon", "📁"); icon.setAttribute("aria-hidden", "true");
    const text = element("span");
    text.append(element("strong", "", scene.name), element("small", "", `样例 ${scene.source_count} / ${sampleImageLimit} 张 · 待检索 ${scene.target_count} 张`));
    folder.append(icon, text); folder.onclick = () => switchScene(scene); list.append(folder);
  }
}

async function openScenes() {
  if (state.busy || state.uploading) return;
  state.uploading = true; refreshControls();
  try {
    $("scene-message").textContent = "";
    await loadSceneFolders();
    $("scene-dialog").showModal();
  } catch (error) { toast(`场景目录读取失败：${error.message}`, true); }
  finally { state.uploading = false; refreshControls(); }
}

async function createScene(event) {
  event.preventDefault();
  if (state.busy || state.uploading) return;
  const name = $("scene-new-name").value.trim();
  if (!name) return;
  state.uploading = true; refreshControls();
  try {
    const response = await fetch("/api/scenes", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }),
    });
    if (!response.ok) throw new Error(await apiError(response));
    $("scene-new-name").value = "";
    await loadSceneFolders();
    $("scene-message").textContent = `场景「${name}」已创建，点击目录进入。`;
  } catch (error) { $("scene-message").textContent = error.message; }
  finally { state.uploading = false; refreshControls(); }
}

async function saveInstruction() {
  if (state.busy || state.uploading) return;
  const text = $("instruction").value.trim();
  if (!text) return toast("请先填写补充检索要求", true);
  state.uploading = true; refreshControls();
  try {
    // 保存点击时的快照，保存操作不改变已有检索结果或请求快照。
    const response = await fetch("/api/instructions", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }),
    });
    if (!response.ok) throw new Error(await apiError(response));
    toast("补充检索要求已保存，相同内容不会重复添加");
  } catch (error) { toast(`保存失败：${error.message}`, true); }
  finally { state.uploading = false; refreshControls(); }
}

async function openInstructionHistory() {
  if (state.busy || state.uploading) return;
  state.uploading = true; refreshControls();
  try {
    const response = await fetch("/api/instructions");
    if (!response.ok) throw new Error(await apiError(response));
    const { items } = await response.json();
    $("history-title").textContent = "历史补充检索要求";
    $("history-note").textContent = "点击一条要求填入输入框，之后可以继续修改；下次开始检索时生效。";
    $("history-add").hidden = true;
    $("history-select-all").hidden = true;
    const list = $("history-list"); list.replaceChildren();
    let count = items.length;
    const updateCount = () => {
      $("history-count").textContent = `共 ${count} 条`;
      if (!count) list.replaceChildren(element("div", "quiet-empty", "暂无历史要求，请填写后点击「保存当前要求」"));
    };
    for (const item of items) {
      const row = element("div", "history-item");
      // 历史文本始终通过 textContent 渲染，多行文字和 HTML 字符保持原样。
      const use = element("button", "instruction-entry", item.text);
      use.title = "使用这条要求";
      use.onclick = () => {
        if (state.busy || state.uploading) return;
        $("instruction").value = item.text;
        $("history-dialog").close(); $("instruction").focus();
      };
      const remove = element("button", "history-remove", "删除");
      remove.setAttribute("aria-label", "删除这条历史要求");
      remove.onclick = async () => {
        remove.disabled = true;
        try {
          const response = await fetch(`/api/instructions/${item.id}`, { method: "DELETE" });
          if (!response.ok) throw new Error(await apiError(response));
          row.remove(); count--; updateCount();
        } catch (error) { toast(error.message, true); remove.disabled = false; }
      };
      row.append(use, remove); list.append(row);
    }
    updateCount(); $("history-dialog").showModal();
  } catch (error) { toast(error.message, true); }
  finally { state.uploading = false; refreshControls(); }
}

// 历史对话框每次从服务端读取，刷新页面或换浏览器后仍能复用已保存图片和样例框。
async function openHistory(role) {
  if (state.busy || state.uploading) return;
  state.uploading = true;
  render();
  try {
    await historyWrites;
    const response = await fetch(`/api/history/${role}?scene_id=${state.scene.id}`);
    if (!response.ok) throw new Error(await apiError(response));
    const history = await response.json();
    // ponytail: 当前一次展示场景内全部历史；数千张图出现卡顿时再增加分页。
    const collection = role === "source" ? state.sources : state.targets;
    const list = $("history-list");
    list.replaceChildren();
    $("history-add").hidden = false;
    const selectAll = $("history-select-all");
    selectAll.hidden = role !== "target";
    $("history-title").textContent = `${state.scene.name} / ${role === "source" ? "样例库" : "待检索图片"}`;
    $("history-note").textContent = `当前场景已保存 ${history.items.length}${history.limit === null ? " 张，不限张数" : ` / ${history.limit} 张`}。上传后自动保存，移除历史保留原图与当前工作区引用。`;
    const choices = [];
    const updateCount = () => {
      const count = choices.filter((item) => item.checkbox.checked).length;
      $("history-count").textContent = `已选 ${count} 张`;
      $("history-add").disabled = !count;
      // 已在工作区或已移除的图片不可选，全选状态只统计当前可添加的图片。
      const available = choices.filter((item) => !item.checkbox.disabled);
      selectAll.disabled = !available.length;
      selectAll.textContent = available.length && count === available.length ? "取消全选" : "全选当前图片";
    };
    selectAll.onclick = () => {
      const available = choices.filter((item) => !item.checkbox.disabled);
      const checked = !available.every((item) => item.checkbox.checked);
      for (const { checkbox } of available) checkbox.checked = checked;
      updateCount();
    };
    for (const image of history.items) {
      const row = element("div", "history-item");
      const label = element("label");
      const checkbox = document.createElement("input"); checkbox.type = "checkbox";
      const present = collection.some((item) => item.id === image.id);
      checkbox.disabled = present; checkbox.setAttribute("aria-label", `选择 ${image.name}`);
      checkbox.onchange = updateCount;
      const thumb = document.createElement("img"); thumb.src = `${image.url}/thumbnail`; thumb.alt = image.name;
      const text = element("span");
      text.append(element("strong", "", image.name), element("small", "", `${image.width} × ${image.height}${role === "source" ? ` · ${image.examples.length} 个标注` : ""}${present ? " · 已在工作区" : ""}`));
      label.append(checkbox, thumb, text);
      const remove = element("button", "history-remove", "移除历史");
      remove.setAttribute("aria-label", `移除历史 ${image.name}`);
      remove.onclick = async () => {
        // 只更新历史目录；工作区仍可继续使用，之后编辑会重新保存该图。
        remove.disabled = true;
        try {
          const response = await fetch(`/api/history/${role}/${image.id}?scene_id=${state.scene.id}`, { method: "DELETE" });
          if (!response.ok) throw new Error(await apiError(response));
          checkbox.checked = false; checkbox.disabled = true; row.remove();
          history.items = history.items.filter((item) => item.id !== image.id);
          $("history-note").textContent = `当前场景已保存 ${history.items.length}${history.limit === null ? " 张，不限张数" : ` / ${history.limit} 张`}。移除记录保留当前工作区图片；继续编辑该图会重新保存。`;
          updateCount();
        } catch (error) { toast(error.message, true); remove.disabled = false; }
      };
      row.append(label, remove); list.append(row); choices.push({ image, checkbox });
    }
    if (!history.items.length) list.append(element("div", "quiet-empty", "暂无历史图片，上传后会自动保存"));
    updateCount();
    $("history-add").onclick = () => {
      if (state.busy || state.uploading) return;
      const images = choices.filter((item) => item.checkbox.checked).map((item) => item.image);
      if (!images.length) return;
      if (role === "source" && collection.length + images.length > sampleImageLimit) return toast(`当前场景最多添加 ${sampleImageLimit} 张样例图，请先移除部分工作区图片`, true);
      if (role === "source" && state.examples.length + images.reduce((sum, image) => sum + image.examples.length, 0) > 24)
        return toast("选择后的正负样例超过 24 个，请减少选图或删除部分当前标注", true);
      for (const { examples, ...info } of images) {
        collection.push(info);
        if (role === "source") state.examples.push(...examples.map((example) => ({ ...example, bbox: [...example.bbox], id: ++exampleSequence })));
      }
      if (role === "source") { invalidateResults(); state.activeSource = images[0].id; state.selectedExample = null; setView("sample"); }
      else { state.activeTarget = images[0].id; setView("result"); }
      $("history-dialog").close();
    };
    $("history-dialog").showModal();
  } catch (error) { toast(error.message, true); }
  finally { state.uploading = false; render(); }
}

async function upload(files, role) {
  if (state.busy || state.uploading || !files.length) return;
  const collection = role === "source" ? state.sources : state.targets;
  if (role === "source" && collection.length + files.length > sampleImageLimit) return toast(`当前场景最多 ${sampleImageLimit} 张样例图`, true);
  state.uploading = true;
  render();
  let uploaded = 0;
  // ponytail: 逐张上传并刷新队列，先保证每张失败可见；大批量确有瓶颈时再合并重绘。
  try {
    for (const file of files) {
      if (file.size > 20 * 1024 * 1024) { toast(`${file.name} 超过 20 MB，已跳过`, true); continue; }
      const form = new FormData(); form.append("file", file);
      try {
        const response = await fetch(`/api/images?role=${role}&scene_id=${state.scene.id}`, { method: "POST", body: form });
        if (!response.ok) throw new Error(await apiError(response));
        const image = await response.json();
        collection.push(image); uploaded++;
        if (role === "source") { state.activeSource = image.id; state.view = "sample"; }
        else if (!state.activeTarget) state.activeTarget = image.id;
        render(); loadActiveImage();
      } catch (error) { toast(`${file.name}：${error.message}`, true); }
    }
  } finally {
    state.uploading = false;
    $(role === "source" ? "source-upload" : "target-upload").value = "";
    render();
    if (uploaded === files.length) toast(`已添加 ${uploaded} 张图片`);
  }
}

function setupUpload(role) {
  $(role + "-upload").addEventListener("change", (event) => upload([...event.target.files], role));
  const zone = $(role + "-drop");
  zone.addEventListener("dragover", (event) => { event.preventDefault(); if (!state.busy && !state.uploading) zone.classList.add("drag-over"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
  zone.addEventListener("drop", (event) => { event.preventDefault(); zone.classList.remove("drag-over"); upload([...event.dataTransfer.files], role); });
}

function handleSearchEvent(event) {
  if (event.type === "start" && event.model_connection && state.run) state.run.model_connection = event.model_connection;
  if (event.type === "result" || event.type === "error") {
    state.results.set(event.image.id, event);
    $("progress-bar").style.width = `${event.completed / event.total * 100}%`;
    $("progress-text").textContent = `已完成 ${event.completed} / ${event.total} 张 · 本张用时 ${event.elapsed}s`;
    render(); draw();
  }
}

async function startSearch() {
  if (state.busy || state.uploading || $("search-button").disabled) return;
  invalidateResults();
  state.busy = true;
  state.drag = null;
  state.controller = new AbortController();
  const request = {
    examples: examplePayload(),
    image_ids: state.targets.map((image) => image.id),
    instruction: $("instruction").value.trim(),
    deep_thinking: $("deep-thinking").checked,
    min_confidence: Number($("threshold").value),
  };
  state.run = { created_at: new Date().toISOString(), scene: { ...state.scene }, request, status: "running" };
  state.activeTarget = state.targets[0].id;
  setView("result");
  $("progress-track").hidden = false;
  $("progress-bar").style.width = "0%";
  $("progress-text").textContent = request.deep_thinking
    ? `正在深度检索 1 / ${state.targets.length} 张 · 模型思考、逐区扫描与复查中，请耐心等待…`
    : `正在快速检索 1 / ${state.targets.length} 张 · 逐区扫描与负例复核中…`;
  let finished = false;
  try {
    const response = await fetch("/api/search", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request), signal: state.controller.signal });
    if (!response.ok) throw new Error(await apiError(response));
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    const accept = (line) => {
      if (!line.trim()) return;
      const event = JSON.parse(line);
      if (event.type === "done") finished = true;
      handleSearchEvent(event);
    };
    // 按换行解析流，网络分包即使切开中文或 JSON 也不会丢失数据。
    while (true) {
      const { value, done } = await reader.read();
      pending += decoder.decode(value, { stream: !done });
      const lines = pending.split("\n");
      pending = lines.pop();
      lines.forEach(accept);
      if (done) { if (pending.trim()) accept(pending); break; }
    }
    if (!finished) throw new Error("结果连接提前关闭，已完成的结果已保留，可重新检索");
    const failed = [...state.results.values()].filter((item) => item.type === "error").length;
    const total = [...state.results.values()].reduce((sum, item) => sum + (item.detections?.length ?? 0), 0);
    state.run.status = failed ? "completed_with_errors" : "completed";
    $("progress-text").textContent = `检索完成 · ${total} 个目标${failed ? ` · ${failed} 张失败` : ""}`;
    toast(failed ? `检索完成，${failed} 张图片失败，点击图片查看原因` : `检索完成，共找到 ${total} 个目标`, Boolean(failed));
  } catch (error) {
    state.run.status = error.name === "AbortError" ? "cancelled" : "failed";
    $("progress-text").textContent = error.name === "AbortError" ? `已停止 · 保留 ${state.results.size} 张结果` : error.message;
    if (error.name !== "AbortError") toast(error.message, true);
  } finally {
    state.busy = false; state.controller = null;
    render(); draw();
  }
}

function download(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url; link.download = filename; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

$("export-json").onclick = () => {
  const payload = {
    coordinate_system: "原图像素，已校正 EXIF 方向；bbox=[xmin,ymin,xmax,ymax]；原点为左上角",
    confidence_note: "模型匹配程度自评，不是经校准的概率",
    ...state.run,
    source_images: state.sources,
    target_images: state.targets,
    results: [...state.results.values()],
  };
  download(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" }), "跨图检索结果.json");
};
$("export-image").onclick = () => {
  const image = activeImage();
  const result = state.results.get(image?.id);
  if (!image || !state.picture || result?.type !== "result" || state.pictureId !== image.id) return;
  const output = document.createElement("canvas");
  output.width = image.width; output.height = image.height;
  const context = output.getContext("2d");
  context.drawImage(state.picture, 0, 0);
  const scale = Math.max(1, image.width / 1100);
  result.detections.forEach((detection, index) => paintBox(context, detection.bbox, `${index + 1} ${detection.label} ${detection.confidence.toFixed(2)}`, "#16866b", scale));
  output.toBlob((blob) => { if (blob) download(blob, `${image.name.replace(/\.[^.]+$/, "")}_标注.png`); else toast("标注图片生成失败", true); }, "image/png");
};

$("model-settings-open").onclick = openModelSettings;
$("model-settings-close").onclick = () => { if (!modelSettingsBusy) $("model-settings-dialog").close(); };
$("model-settings-dialog").addEventListener("cancel", (event) => { if (modelSettingsBusy) event.preventDefault(); });
$("model-settings-dialog").addEventListener("close", clearModelDraft);
$("model-settings-form").onsubmit = saveModelSettings;
$("connection-fetch-models").onclick = fetchModelList;
$("connection-history").onchange = () => {
  const item = modelConnectionHistory.find((entry) => entry.id === $("connection-history").value);
  // 只填入公开信息；测试和保存时由后端按历史 ID 取密钥，选用不立即切换活动连接。
  $("connection-key").value = ""; $("connection-clear-key").checked = false;
  $("connection-model-list").replaceChildren(); $("connection-model-list").hidden = true;
  if (item) {
    $("connection-url").value = item.base_url; $("connection-model").value = item.model;
    // 温度是历史连接的一部分，选择后连同 URL 和模型回填。
    $("connection-temperature").value = item.temperature;
    $("connection-key-status").textContent = item.has_api_key ? "历史连接已保存 API Key，留空即可复用；填写新 Key 可更新。" : "此历史连接未保存 API Key，可按需填写。";
    $("model-settings-message").textContent = "已选用历史连接，点击保存并应用后生效。";
  } else {
    $("connection-key-status").textContent = "已取消历史选择；留空仅保留当前活动 URL 的密钥，其他 URL 需重新填写。";
    $("model-settings-message").textContent = "可手动修改连接并保存。";
  }
};
$("connection-model-list").onchange = () => { if ($("connection-model-list").value) $("connection-model").value = $("connection-model-list").value; };
for (const id of ["connection-url", "connection-key", "connection-clear-key"]) $(id).addEventListener("input", () => {
  if (id === "connection-url") {
    // 手动更换地址后取消历史密钥引用，避免向新服务器带出旧密钥。
    $("connection-history").value = "";
    $("connection-key-status").textContent = "URL 已修改；可重新选择历史连接复用密钥，或手动填写新 API Key。";
  }
  $("connection-model-list").replaceChildren(); $("connection-model-list").hidden = true;
  $("model-settings-message").textContent = "连接参数已修改，可重新获取模型列表。";
});
$("scene-open").onclick = openScenes;
$("scene-close").onclick = () => $("scene-dialog").close();
$("scene-create").onsubmit = createScene;
$("instruction-save").onclick = saveInstruction;
$("instruction-history").onclick = openInstructionHistory;
$("source-history").onclick = () => openHistory("source");
$("target-history").onclick = () => openHistory("target");
$("history-close").onclick = () => $("history-dialog").close();
$("selection-positive").onclick = () => setKind("positive");
$("selection-negative").onclick = () => setKind("negative");
$("selection-delete").onclick = () => deleteExample();
$("selection-clear").onclick = () => selectExample(null);
$("annotation-save-status").onclick = () => { for (const [imageId, examples] of [...unsavedExamples]) saveSourceHistory(imageId, examples); };
$("positive-tool").onclick = () => setKind("positive");
$("negative-tool").onclick = () => setKind("negative");
$("sample-view").onclick = () => setView("sample");
$("result-view").onclick = () => setView("result");
$("model-status").onclick = checkHealth;
$("search-button").onclick = startSearch;
$("cancel-button").onclick = () => state.controller?.abort();
$("threshold").oninput = () => { $("threshold-value").value = Number($("threshold").value).toFixed(2); };
document.addEventListener("keydown", (event) => {
  if ($("model-settings-dialog").open || $("scene-dialog").open || $("history-dialog").open || ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName) || document.activeElement.isContentEditable) return;
  if (event.key === "1") setKind("positive");
  if (event.key === "2") setKind("negative");
  if (event.key === "Delete" && selectedExample() && !state.busy && !state.uploading) { event.preventDefault(); deleteExample(); }
  if (event.key === "Escape") {
    if (state.drag) state.drag = null;
    else state.selectedExample = null;
    refreshControls(); renderExamples(); draw();
  }
});
window.addEventListener("beforeunload", (event) => { if (state.busy || state.uploading || pendingSaves || unsavedExamples.size) { event.preventDefault(); event.returnValue = ""; } });
new ResizeObserver(draw).observe($("canvas-stage"));
setupUpload("source"); setupUpload("target");
render(); checkHealth();
