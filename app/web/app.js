/* 长幅图纸逐行预览前端：分片上传 + SSE 逐行渲染 */
"use strict";

const $ = (id) => document.getElementById(id);

const els = {
  fileInput: $("file-input"),
  fileName: $("file-name"),
  start: $("btn-start"),
  pause: $("btn-pause"),
  resume: $("btn-resume"),
  abort: $("btn-abort"),
  chunkSize: $("chunk-size"),
  delayMs: $("delay-ms"),
  status: $("upload-status"),
  meta: $("preview-meta"),
  scroll: $("canvas-scroll"),
  canvas: $("canvas"),
  errorBox: $("preview-error"),
  archiveImg: $("archive-img"),
  archiveLink: $("archive-link"),
  archiveMeta: $("archive-meta"),
  versionList: $("archive-versions"),
  refreshArchive: $("btn-refresh-archive"),
};

const ctx = els.canvas.getContext("2d", { alpha: false });
let imageData = null;

let sessionId = null;
let evtSource = null;
let file = null;
let offset = 0;
let paused = false;
let aborted = false;
let uploading = false;
let terminal = false;
let resumeResolve = null;
let rowsReceived = 0;
let headerInfo = null;
let lastVersion = null;

// --------------------------------------------------------------------------- //
// 界面工具
// --------------------------------------------------------------------------- //
function setStatus(text, kind = "idle") {
  els.status.textContent = text;
  els.status.className = `status ${kind}`;
}

function setButtons() {
  const hasFile = !!file;
  els.start.disabled = !hasFile || uploading;
  els.pause.disabled = !uploading || paused || terminal;
  els.resume.disabled = !uploading || !paused || terminal;
  els.abort.disabled = !uploading || terminal;
}

function showError(message, detail) {
  terminal = true;
  els.errorBox.classList.remove("hidden");
  els.errorBox.innerHTML = "";
  const t = document.createElement("div");
  t.className = "title";
  t.textContent = "本次预览已撤下：" + message;
  const d = document.createElement("div");
  d.className = "detail";
  d.textContent = detail ? "服务端细节：" + detail : "";
  els.errorBox.append(t, d);
  // 撤下本次预览
  ctx.clearRect(0, 0, els.canvas.width, els.canvas.height);
  els.canvas.width = els.canvas.height = 0;
  els.meta.textContent = "预览已撤下，可重新选择文件上传下一张。";
  setStatus(message, "error");
}

function resetPreview() {
  terminal = false;
  paused = false;
  aborted = false;
  offset = 0;
  rowsReceived = 0;
  headerInfo = null;
  imageData = null;
  els.canvas.width = els.canvas.height = 0;
  els.errorBox.classList.add("hidden");
  els.errorBox.innerHTML = "";
  els.meta.textContent = "等待 IHDR 到达……";
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function drawRow(index, gray) {
  if (!imageData) return;
  const px = imageData.data;
  const w = imageData.width;
  const base = index * w * 4;
  for (let x = 0; x < w; x++) {
    const g = gray[x];
    const p = base + x * 4;
    px[p] = g;
    px[p + 1] = g;
    px[p + 2] = g;
    px[p + 3] = 255;
  }
  ctx.putImageData(imageData, 0, 0);
}

// --------------------------------------------------------------------------- //
// SSE
// --------------------------------------------------------------------------- //
function openEvents(sid) {
  const es = new EventSource(`/api/events?sid=${encodeURIComponent(sid)}`);

  es.addEventListener("header", (ev) => {
    const { width, height } = JSON.parse(ev.data);
    headerInfo = { width, height };
    els.canvas.width = width;
    els.canvas.height = height;
    imageData = ctx.createImageData(width, height);
    // 默认填充深灰，未到达行与已到达行可区分
    imageData.data.fill(30);
    ctx.putImageData(imageData, 0, 0);
    els.meta.textContent = `IHDR 已到：${width} × ${height}，8 位灰度，非隔行。`;
  });

  es.addEventListener("row", (ev) => {
    const row = JSON.parse(ev.data);
    const gray = row.data && row.data.b64 ? b64ToBytes(row.data.b64) : null;
    if (!gray) return;
    drawRow(row.index, gray);
    rowsReceived += 1;
    if (rowsReceived % 10 === 0 || (headerInfo && rowsReceived === headerInfo.height)) {
      els.meta.textContent =
        `已到 ${rowsReceived}${headerInfo ? " / " + headerInfo.height : ""} 行，` +
        `可在框内滚动翻看；像素由服务端反过滤还原，与原图一致。`;
    }
  });

  es.addEventListener("status", (ev) => {
    const s = JSON.parse(ev.data);
    if (!terminal) setStatus(s.message, "running");
  });

  es.addEventListener("complete", (ev) => {
    const info = JSON.parse(ev.data);
    terminal = true;
    lastVersion = info.version || null;
    setStatus(
      `整张图核验通过：${info.width} × ${info.height}，共 ${info.rows} 行，` +
      `已切换归档图（${lastVersion || "当前版本"}）。`,
      "ok"
    );
    els.meta.textContent = `全部 ${info.rows} 行到达并核验通过。`;
    refreshArchiveImage();
    closeEvents();
    setButtons();
  });

  es.addEventListener("error", (ev) => {
    if (terminal) return;
    let payload = {};
    try { payload = JSON.parse(ev.data); } catch (_) { /* 连接级错误 */ }
    if (payload && payload.message) {
      showError(payload.message, payload.detail || "");
      // 服务端已关闭连接，主动断开，避免 EventSource 自动重连反复重放错误
      closeEvents();
    } else if (!uploading) {
      setStatus("事件连接中断。", "error");
    }
    setButtons();
  });

  return es;
}

function closeEvents() {
  if (evtSource) {
    evtSource.close();
    evtSource = null;
  }
}

// --------------------------------------------------------------------------- //
// 上传
// --------------------------------------------------------------------------- //
async function createSession() {
  const resp = await fetch("/api/sessions", { method: "POST" });
  if (!resp.ok) throw new Error("无法创建上传会话");
  return (await resp.json()).session_id;
}

async function postPart(sid, blob, query) {
  const resp = await fetch(`/api/upload?sid=${encodeURIComponent(sid)}&${query}`, {
    method: "POST",
    body: blob,
    headers: { "Content-Type": "application/octet-stream" },
  });
  let payload = null;
  try { payload = await resp.json(); } catch (_) { /* 非 JSON */ }
  return { ok: resp.ok, payload };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function uploadLoop() {
  uploading = true;
  resetPreview();
  setButtons();

  try {
    sessionId = await createSession();
    closeEvents();
    evtSource = openEvents(sessionId);

    const partSize = Math.max(32, parseInt(els.chunkSize.value, 10) || 128);
    const delay = Math.max(0, parseInt(els.delayMs.value, 10) || 0);

    while (offset < file.size) {
      if (aborted) return;
      if (paused) {
        setStatus(
          `已暂停于第 ${offset} 字节。已到达的 ${rowsReceived} 个像素行仍可滚动翻看，` +
          `当前数据块的 CRC 校验值尚未收到也不影响这些行。`,
          "running"
        );
        await new Promise((resolve) => { resumeResolve = resolve; });
        resumeResolve = null;
        if (aborted) return;
      }

      const slice = file.slice(offset, Math.min(offset + partSize, file.size));
      const isLast = offset + partSize >= file.size;
      setStatus(
        `上传中：${offset}/${file.size} 字节，已还原 ${rowsReceived} 行……`,
        "running"
      );
      const { ok, payload } = await postPart(
        sessionId, slice, isLast ? "end=1" : "end=0"
      );
      if (!ok) {
        // 中止与在途分片竞态时错误可能已由 SSE 处理，避免重复弹错
        if (terminal) return;
        if (payload && payload.message) showError(payload.message, payload.detail || "");
        else showError("上传失败，预览已撤下。", "");
        return;
      }
      offset += slice.size;
      if (delay) await sleep(delay);
    }

    if (!terminal) {
      setStatus("末片已发送，等待整图核验……", "running");
    }
  } catch (err) {
    if (!terminal) showError("网络中断，按截断处理。", String(err));
  } finally {
    uploading = false;
    setButtons();
  }
}

// --------------------------------------------------------------------------- //
// 归档
// --------------------------------------------------------------------------- //
function refreshArchiveImage() {
  const bust = `t=${Date.now()}`;
  // 预览始终指向不可变的当前版本地址，避免换图途中读到“换了对象”的旧字节
  const current = lastVersion
    ? `/api/archive/${encodeURIComponent(lastVersion)}`
    : "/api/archive";
  els.archiveImg.src = `${current}?${bust}`;
  els.archiveLink.href = `${current}?download=1&${bust}`;
  refreshArchiveMeta();
}

async function refreshArchiveMeta() {
  if (!els.archiveMeta) return;
  try {
    const resp = await fetch(`/api/archive/meta?t=${Date.now()}`);
    if (!resp.ok) throw new Error("meta 请求失败");
    renderArchiveMeta(await resp.json());
  } catch (err) {
    if (els.archiveMeta) els.archiveMeta.textContent = "归档版本信息暂不可用。";
  }
}

function renderArchiveMeta(meta) {
  if (!els.archiveMeta) return;
  lastVersion = meta.current || lastVersion;
  const cur = (meta.valid_versions || []).find((v) => v.version === meta.current);
  if (cur) {
    const resume = `${location.origin}${cur.resume_url}`;
    els.archiveMeta.textContent =
      `当前版本 ${cur.version}（${cur.size} 字节）；` +
      `断点续传用单段 Range 向 ${resume} 取剩余字节，` +
      `链接对最近 ${meta.retention} 版有效，更早的链接返回过期提示。`;
  } else {
    els.archiveMeta.textContent = "暂无归档版本。";
  }
  // 版本列表：当前版与上一版可直接复制，已过期的标注为不可续传
  els.versionList.innerHTML = "";
  const valid = meta.valid_versions || [];
  valid.forEach((v, i) => {
    const li = document.createElement("li");
    const label = v.status === "current" ? "当前" : `上一版`;
    const link = document.createElement("a");
    link.href = v.url;
    link.textContent = `${v.version}（${label}，${v.size} 字节）`;
    const copy = document.createElement("button");
    copy.className = "copy-link";
    copy.textContent = "复制续传链接";
    copy.addEventListener("click", async () => {
      const url = `${location.origin}${v.resume_url}`;
      try {
        await navigator.clipboard.writeText(url);
        copy.textContent = "已复制";
      } catch (_) {
        copy.textContent = url;  // 剪贴板不可用时直接把链接显示出来
      }
      setTimeout(() => { copy.textContent = "复制续传链接"; }, 1500);
    });
    li.append(link, copy);
    els.versionList.appendChild(li);
  });
  if (meta.expired && meta.expired.length) {
    const li = document.createElement("li");
    li.className = "expired";
    li.textContent = `已过期（续下载链接返回 410）：${meta.expired.join("、")}`;
    els.versionList.appendChild(li);
  }
}

// --------------------------------------------------------------------------- //
// 事件绑定
// --------------------------------------------------------------------------- //
els.fileInput.addEventListener("change", () => {
  file = els.fileInput.files[0] || null;
  els.fileName.textContent = file ? `${file.name}（${file.size} 字节）` : "未选择文件";
  resetPreview();
  setStatus("已选择文件，点击开始上传。", "idle");
  setButtons();
});

els.start.addEventListener("click", () => {
  if (!file || uploading) return;
  uploadLoop();
  setButtons();
});

els.pause.addEventListener("click", () => {
  paused = true;
  setButtons();
});

els.resume.addEventListener("click", () => {
  paused = false;
  if (resumeResolve) resumeResolve();
  setButtons();
});

els.abort.addEventListener("click", async () => {
  if (!uploading || terminal) return;
  aborted = true;
  paused = false;
  if (resumeResolve) resumeResolve();
  try {
    if (sessionId) await postPart(sessionId, new Blob(), "abort=1");
  } catch (_) { /* SSE 的 error 事件会兜底提示 */ }
  setButtons();
});

els.refreshArchive.addEventListener("click", () => {
  lastVersion = null;
  refreshArchiveImage();
});

setButtons();
refreshArchiveImage();
