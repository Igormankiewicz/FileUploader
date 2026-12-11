"use strict";

const $ = (id) => document.getElementById(id);
const els = {
  hostCard: $("host-card"), noFiles: $("no-files"), fileList: $("file-list"),
  downloadAllBtn: $("download-all-btn"),
  ownCard: $("own-card"), ownNone: $("own-none"), ownInfo: $("own-info"),
  ownName: $("own-name"), ownMeta: $("own-meta"), ownHash: $("own-hash"), ownIp: $("own-ip"),
  ownSender: $("own-sender"), nameInput: $("name-input"),
  uploadCard: $("upload-card"), dropzone: $("dropzone"), input: $("file-input"),
  progressWrap: $("progress-wrap"), progressBar: $("progress-bar"),
  progressText: $("progress-text"), cancelBtn: $("cancel-btn"), message: $("message"),
  dialog: $("confirm-dialog"), confirmText: $("confirm-text"),
  confirmYes: $("confirm-yes"), confirmNo: $("confirm-no"),
};

let isHost = false;
let ownFile = null;
let activeXhr = null;

function formatBytes(n) {
  if (n === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(Math.floor(Math.log(n) / Math.log(1024)), units.length - 1);
  return `${(n / 1024 ** i).toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function setMessage(text, kind = "") {
  els.message.textContent = text; // textContent only: names/IPs are never injected as HTML
  els.message.className = kind;
}

function metaLine(meta) {
  return `${formatBytes(meta.size)} · sent ${new Date(meta.uploaded_at).toLocaleString()}`;
}

/* --- promise-based confirm dialog --- */
let confirmResolve = null;
function askConfirm(text) {
  return new Promise((resolve) => {
    confirmResolve = resolve;
    els.confirmText.textContent = text;
    els.dialog.showModal();
  });
}
els.confirmYes.addEventListener("click", () => { els.dialog.close(); confirmResolve?.(true); confirmResolve = null; });
els.confirmNo.addEventListener("click", () => { els.dialog.close(); confirmResolve?.(false); confirmResolve = null; });

/* --- rendering --- */
function renderHost(files) {
  els.fileList.textContent = "";
  els.noFiles.hidden = files.length > 0;
  const hasFiles = files.length > 0;
  els.downloadAllBtn.classList.toggle("disabled", !hasFiles);
  if (hasFiles) els.downloadAllBtn.href = "/download-all";
  else els.downloadAllBtn.removeAttribute("href");
  for (const meta of files) {
    const entry = document.createElement("div");
    entry.className = "file-entry";

    const info = document.createElement("div");
    info.className = "file-entry-info";
    // Sender is the prominent heading (typed name, else the IP) so that
    // duplicate filenames like two main.py are easy to tell apart.
    const senderLine = document.createElement("p");
    senderLine.className = "sender-name";
    senderLine.textContent = meta.sender_name || meta.ip;
    const nameLine = document.createElement("p");
    nameLine.className = "filename";
    nameLine.textContent = meta.name;
    const metaLineEl = document.createElement("p");
    metaLineEl.className = "muted";
    metaLineEl.textContent = metaLine(meta)
      + (meta.sender_name ? "" : " · no name given (IP used)");
    const hashLine = document.createElement("p");
    hashLine.className = "muted small hash";
    hashLine.textContent = `SHA-256: ${meta.sha256}`;
    info.append(senderLine, nameLine);
    if (meta.sender_name) {
      const ipLine = document.createElement("p");
      ipLine.className = "ip muted";
      ipLine.textContent = meta.ip;
      info.append(ipLine);
    }
    info.append(metaLineEl, hashLine);

    const actions = document.createElement("div");
    actions.className = "row";
    const dl = document.createElement("a");
    dl.className = "btn primary";
    dl.href = `/download?ip=${encodeURIComponent(meta.ip)}`;
    dl.textContent = "⬇ Download";
    const del = document.createElement("button");
    del.className = "btn danger";
    del.type = "button";
    del.textContent = "Delete";
    del.addEventListener("click", async () => {
      if (!(await askConfirm(`Delete the file from ${meta.ip} (“${meta.name}”)?`))) return;
      const res = await fetch(`/file?ip=${encodeURIComponent(meta.ip)}`, { method: "DELETE" });
      if (res.ok) { setMessage(`Deleted file from ${meta.ip}.`, "ok"); refresh(); }
      else setMessage("Delete failed.", "error");
    });
    actions.append(dl, del);
    entry.append(info, actions);
    els.fileList.append(entry);
  }
}

function renderClient() {
  els.ownIp.textContent = myIp;
  els.ownNone.hidden = !!ownFile;
  els.ownInfo.hidden = !ownFile;
  if (ownFile) {
    els.ownName.textContent = ownFile.name;
    els.ownMeta.textContent = metaLine(ownFile);
    els.ownHash.textContent = `SHA-256: ${ownFile.sha256}`;
    els.ownSender.textContent = ownFile.sender_name
      ? `Sent as: ${ownFile.sender_name}`
      : "Sent as: your IP (no name given)";
  }
}

let myIp = "";
async function refresh() {
  try {
    const res = await fetch("/api/status");
    if (!res.ok) return;
    const data = await res.json();
    isHost = !!data.is_host;
    myIp = data.ip || "";
    ownFile = data.own_file || null;

    els.hostCard.hidden = !isHost;
    els.ownCard.hidden = isHost;
    els.uploadCard.hidden = isHost;

    if (isHost) {
      const listRes = await fetch("/api/files");
      const list = listRes.ok ? (await listRes.json()).files : [];
      renderHost(list);
    } else {
      renderClient();
    }
  } catch { /* server unreachable; keep last state */ }
}

/* --- client upload (send) --- */
async function uploadFile(file) {
  if (ownFile) {
    const ok = await askConfirm(
      `Replace your previously sent file “${ownFile.name}” with “${file.name}”?`);
    if (!ok) return;
  }
  const fd = new FormData();
  fd.append("sender_name", els.nameInput.value.trim());
  fd.append("file", file);
  const xhr = new XMLHttpRequest();
  activeXhr = xhr;
  els.progressWrap.hidden = false;
  els.progressBar.style.width = "0%";
  els.progressText.textContent = `Sending ${file.name} (${formatBytes(file.size)})…`;
  els.cancelBtn.disabled = false;
  xhr.upload.addEventListener("progress", (e) => {
    if (e.lengthComputable) {
      const pct = Math.round((e.loaded / e.total) * 100);
      els.progressBar.style.width = pct + "%";
      els.progressText.textContent = `${formatBytes(e.loaded)} / ${formatBytes(e.total)} (${pct}%)`;
    }
  });
  xhr.addEventListener("load", () => {
    activeXhr = null;
    els.progressWrap.hidden = true;
    if (xhr.status >= 200 && xhr.status < 300) {
      setMessage(`“${file.name}” sent. The host can now download it from your IP.`, "ok");
      refresh();
    } else {
      let detail = `Upload failed (HTTP ${xhr.status}).`;
      try { detail = JSON.parse(xhr.responseText).detail || detail; } catch {}
      setMessage(detail, "error");
    }
  });
  xhr.addEventListener("error", () => {
    activeXhr = null;
    els.progressWrap.hidden = true;
    setMessage("Upload failed — connection error. Your previous file (if any) is unchanged.", "error");
  });
  xhr.addEventListener("abort", () => {
    activeXhr = null;
    els.progressWrap.hidden = true;
    setMessage("Upload cancelled. Your previous file (if any) is unchanged.", "error");
  });
  xhr.open("POST", "/upload");
  xhr.send(fd);
}

els.cancelBtn.addEventListener("click", () => { if (activeXhr) activeXhr.abort(); });
els.dropzone.addEventListener("click", () => els.input.click());
els.dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); els.input.click(); }
});
els.input.addEventListener("change", () => {
  if (els.input.files[0]) uploadFile(els.input.files[0]);
  els.input.value = "";
});
["dragenter", "dragover"].forEach((ev) =>
  els.dropzone.addEventListener(ev, (e) => { e.preventDefault(); els.dropzone.classList.add("dragging"); }));
["dragleave", "drop"].forEach((ev) =>
  els.dropzone.addEventListener(ev, (e) => { e.preventDefault(); els.dropzone.classList.remove("dragging"); }));
els.dropzone.addEventListener("drop", (e) => {
  const file = e.dataTransfer.files[0];
  if (file) uploadFile(file);
});

/* Remember the typed name on this device/browser for next time. */
els.nameInput.value = localStorage.getItem("senderName") || "";
els.nameInput.addEventListener("input", () => {
  localStorage.setItem("senderName", els.nameInput.value);
});

refresh();
setInterval(refresh, 5000);
