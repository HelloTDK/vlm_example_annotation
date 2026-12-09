/* 原生 Canvas 负责框选和叠加绘制；所有业务坐标均保存为原图像素。 */
"use strict";

const $ = (id) => document.getElementById(id);
const canvas = $("image-canvas");
const ctx = canvas.getContext("2d");
const state = {
  sources: [], targets: [], examples: [], results: new Map(),
  activeSource: null, activeTarget: null, view: "sample", kind: "positive",
  picture: null, pictureId: null, loading: false, drag: null, selectedDetection: -1,
  busy: false, uploading: false, controller: null, run: null,
};
let toastTimer;
let loadVersion = 0;
let exampleSequence = 0;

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
  const badge = $("model-status");
  badge.disabled = true;
  try {
    const response = await fetch("/api/health");
    if (!response.ok) throw new Error(await apiError(response));
    const health = await response.json();
    badge.className = `status-badge ${health.connected ? "online" : "offline"}`;
    badge.querySelector("span").textContent = health.connected ? `${health.model} · 已连接` : "模型未连接";
    badge.title = health.message + "（点击重新检测）";
  } catch {
    badge.className = "status-badge offline";
    badge.querySelector("span").textContent = "服务未连接";
  } finally { badge.disabled = false; }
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
  for (const id of ["source-upload", "target-upload", "positive-tool", "negative-tool", "category", "instruction", "threshold"])
    $(id).disabled = locked;
  $("search-button").disabled = locked || !state.examples.some((item) => item.kind === "positive") || !state.targets.length;
  $("search-button").firstChild.textContent = state.busy ? "正在检索… " : "开始跨图检索 ";
  $("cancel-button").hidden = !state.busy;
  $("export-json").disabled = state.busy || !state.results.size;
  const result = state.results.get(state.activeTarget);
  $("export-image").disabled = state.view !== "result" || result?.type !== "result" || state.loading || state.pictureId !== state.activeTarget;
  if (!state.busy && !state.run) $("progress-text").textContent = "至少添加 1 个正样例和 1 张待检索图片";
  $("source-count").textContent = `${state.sources.length} 张图片`;
  $("target-count").textContent = `${state.targets.length} / 50`;
  $("result-count").textContent = [...state.results.values()].filter((item) => item.type === "result").length;
  $("sample-view").classList.toggle("active", state.view === "sample");
  $("result-view").classList.toggle("active", state.view === "result");
  $("sample-view").setAttribute("aria-pressed", state.view === "sample");
  $("result-view").setAttribute("aria-pressed", state.view === "result");
  $("canvas-stage").classList.toggle("result-mode", state.view === "result");
  $("canvas-mode").hidden = !activeImage() || state.view !== "sample";
  $("canvas-mode").textContent = state.busy ? "检索中 · 暂停编辑" : `${state.kind === "positive" ? "正样例" : "负样例"} · 拖动框选`;
  $("canvas-mode").classList.toggle("negative-mode", state.kind === "negative");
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
    const card = element("div", "example-card");
    const thumb = document.createElement("img");
    thumb.src = example.thumbnail;
    thumb.alt = `${example.label}裁剪图`;
    const info = element("div", "example-info");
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
      state.examples = state.examples.filter((entry) => entry.id !== example.id);
      invalidateResults(); render(); draw();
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
  $("raw-output").textContent = result?.raw_response ?? "";
  if (state.view === "sample") {
    $("detail-title").textContent = "框选说明";
    list.append(element("div", "tips", "正样例表示需要寻找的类别，负样例表示需要排除的外观。选框尽量贴合目标；点击左侧 × 可删除选框。按 1 / 2 切换正负样例。"));
  } else if (!result) {
    $("detail-title").textContent = "检测结果";
    list.append(element("div", "quiet-empty", state.busy ? "正在等待模型返回此图结果…" : "点击“开始跨图检索”生成检测结果"));
  } else if (result.type === "error") {
    $("detail-title").textContent = "检索失败";
    list.append(element("div", "tips", result.error));
  } else {
    $("detail-title").textContent = `检测结果 · ${result.detections.length} 个目标`;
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
      paintBox(ctx, example.bbox, `${example.kind === "positive" ? "+" : "−"} ${example.label}`, example.kind === "positive" ? "#16866b" : "#d5695b", scale);
    });
    if (state.drag) paintBox(ctx, dragBox(), state.kind === "positive" ? "+ 正样例" : "− 负样例", state.kind === "positive" ? "#16866b" : "#d5695b", scale);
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

function dragBox() {
  const { start, end } = state.drag;
  return [Math.min(start[0], end[0]), Math.min(start[1], end[1]), Math.max(start[0], end[0]), Math.max(start[1], end[1])];
}

canvas.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || state.view !== "sample" || state.loading || state.busy || state.uploading || !state.picture) return;
  if (state.examples.length >= 24) return toast("正负样例总数最多为 24 个，请删除部分样例后再添加", true);
  canvas.setPointerCapture(event.pointerId);
  const point = pointerCoords(event);
  state.drag = { start: point, end: point, pointerId: event.pointerId };
});
canvas.addEventListener("pointermove", (event) => {
  const point = pointerCoords(event);
  $("pointer-position").textContent = `x: ${point[0]} · y: ${point[1]}`;
  if (!state.drag || state.drag.pointerId !== event.pointerId) return;
  state.drag.end = point;
  $("selection-readout").textContent = `选框原图坐标 [${dragBox().join(", ")}]`;
  draw();
});
canvas.addEventListener("pointerup", (event) => {
  if (!state.drag || state.drag.pointerId !== event.pointerId) return;
  state.drag.end = pointerCoords(event);
  const bbox = dragBox();
  state.drag = null;
  if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);
  if (bbox[2] - bbox[0] < 4 || bbox[3] - bbox[1] < 4) { draw(); return toast("选框的宽和高至少为 4 个原图像素", true); }
  const label = $("category").value.trim() || "目标";
  // 样例缩略图在浏览器中裁剪，推理裁剪仍由服务端从原图完成。
  const thumb = document.createElement("canvas");
  const ratio = Math.min(1, 120 / Math.max(bbox[2] - bbox[0], bbox[3] - bbox[1]));
  thumb.width = Math.max(1, Math.round((bbox[2] - bbox[0]) * ratio));
  thumb.height = Math.max(1, Math.round((bbox[3] - bbox[1]) * ratio));
  thumb.getContext("2d").drawImage(state.picture, bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1], 0, 0, thumb.width, thumb.height);
  state.examples.push({ id: ++exampleSequence, image_id: state.activeSource, kind: state.kind, bbox, label, thumbnail: thumb.toDataURL("image/jpeg") });
  invalidateResults();
  render(); draw();
  $("selection-readout").textContent = `${state.kind === "positive" ? "正样例" : "负样例"} · ${label} · [${bbox.join(", ")}]`;
});
canvas.addEventListener("pointercancel", () => { state.drag = null; draw(); });
canvas.addEventListener("lostpointercapture", () => { if (state.drag) { state.drag = null; draw(); } });

function setKind(kind) {
  if (state.busy || state.uploading) return;
  state.kind = kind;
  state.drag = null;
  $("positive-tool").classList.toggle("selected", kind === "positive");
  $("negative-tool").classList.toggle("selected", kind === "negative");
  $("positive-tool").setAttribute("aria-pressed", kind === "positive");
  $("negative-tool").setAttribute("aria-pressed", kind === "negative");
  refreshControls(); draw();
}

async function upload(files, role) {
  if (state.busy || state.uploading || !files.length) return;
  const collection = role === "source" ? state.sources : state.targets;
  const limit = 50;
  if (collection.length + files.length > limit) return toast(`每组最多 ${limit} 张图片`, true);
  state.uploading = true;
  render();
  let uploaded = 0;
  try {
    for (const file of files) {
      if (file.size > 20 * 1024 * 1024) { toast(`${file.name} 超过 20 MB，已跳过`, true); continue; }
      const form = new FormData(); form.append("file", file);
      try {
        const response = await fetch("/api/images", { method: "POST", body: form });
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
    examples: state.examples.map(({ image_id, kind, bbox, label }) => ({ image_id, kind, bbox, label })),
    image_ids: state.targets.map((image) => image.id),
    instruction: $("instruction").value.trim(),
    min_confidence: Number($("threshold").value),
  };
  state.run = { created_at: new Date().toISOString(), request, status: "running" };
  state.activeTarget = state.targets[0].id;
  setView("result");
  $("progress-track").hidden = false;
  $("progress-bar").style.width = "0%";
  $("progress-text").textContent = `正在检索 1 / ${state.targets.length} 张，请等待模型返回…`;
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

$("positive-tool").onclick = () => setKind("positive");
$("negative-tool").onclick = () => setKind("negative");
$("sample-view").onclick = () => setView("sample");
$("result-view").onclick = () => setView("result");
$("model-status").onclick = checkHealth;
$("search-button").onclick = startSearch;
$("cancel-button").onclick = () => state.controller?.abort();
$("threshold").oninput = () => { $("threshold-value").value = Number($("threshold").value).toFixed(2); };
document.addEventListener("keydown", (event) => {
  if (["INPUT", "TEXTAREA"].includes(document.activeElement.tagName)) return;
  if (event.key === "1") setKind("positive");
  if (event.key === "2") setKind("negative");
  if (event.key === "Escape") { state.drag = null; draw(); }
});
window.addEventListener("beforeunload", (event) => { if (state.busy || state.uploading || state.examples.length) { event.preventDefault(); event.returnValue = ""; } });
new ResizeObserver(draw).observe($("canvas-stage"));
setupUpload("source"); setupUpload("target");
render(); checkHealth();
