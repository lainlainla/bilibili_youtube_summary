const $ = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="summary-token"]').content;
const statusText = {queued: "等待中", running: "正在总结", completed: "已保存", attention: "需要查看", failed: "失败"};
let queue = null;
let files = [];
let pickerMode = "queue";
let selected = new Set();
let submitting = false;
let loadingFiles = false;
let followLatest = true;
let displayedTask = "";
let resultTitle = "summary";
let resultIncomplete = false;
let savedSourceDir = "";
let resultRequest = 0;
let polling = false;
let timer;

async function api(path, data) {
  const response = await fetch(path, {method: data === undefined ? "GET" : "POST",
    headers: {"Content-Type": "application/json", "X-Summary-Token": token},
    body: data === undefined ? undefined : JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
  return result;
}

function errorMessage(id, error) {
  $(id).textContent = error ? error.message || String(error) : "";
  $(id).hidden = !error;
}

function notice(text) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function displaySettings(config) {
  savedSourceDir = config.source_dir;
  $("source-dir").value = config.source_dir;
  $("key-state").textContent = config.key_configured ? "密钥已配置" : "尚未配置密钥";
  $("output-dir").textContent = `自动保存：${config.output_dir}`;
}

async function refreshAgent() {
  const agent = await api("/api/agent");
  $("model-label").textContent = agent.settings.model;
  $("agent-preview").textContent = `settings.json\n${JSON.stringify(agent.settings, null, 2)}\n\nsystem.md\n${agent.system}\n\nuser.md\n${agent.user}`;
}

function visibleFiles() {
  const query = $("file-search").value.trim().toLocaleLowerCase();
  return files.filter((file) => file.name.toLocaleLowerCase().includes(query) && (!$("only-new").checked || !file.has_summary));
}

function updateSelection() {
  const existing = files.filter((file) => selected.has(file.name) && file.has_summary).length;
  $("selection-count").textContent = `已选 ${selected.size} 个文件${existing ? ` · ${existing} 个已有总结` : ""}`;
  $("selection-note").textContent = existing ? "已有总结将另存新版本。文字稿会发送给 DeepSeek。" : "文字稿会发送给 DeepSeek，完成后自动保存 Markdown。";
  $("picker-submit").disabled = !selected.size || submitting || loadingFiles || (pickerMode === "single" && (!queue || queue.current || queue.pending.length));
  $("picker-submit").textContent = submitting ? "正在提交…" : pickerMode === "single" ? "开始总结" : `加入队列（${selected.size}）`;
}

function renderFiles() {
  const list = $("file-list");
  list.replaceChildren();
  const visible = visibleFiles();
  if (!visible.length) list.append(element("p", "没有符合条件的 Markdown / TXT 文字稿。", "note"));
  for (const file of visible) {
    const label = element("label", undefined, "file-option");
    const input = document.createElement("input");
    input.type = pickerMode === "single" ? "radio" : "checkbox";
    input.name = "transcript-file";
    input.value = file.name;
    input.setAttribute("aria-label", file.name);
    input.checked = selected.has(file.name);
    input.disabled = !!file.queue_status || submitting;
    input.addEventListener("change", () => {
      if (pickerMode === "single") selected.clear();
      if (input.checked) selected.add(file.name); else selected.delete(file.name);
      updateSelection();
    });
    const info = element("span", undefined, "file-info");
    info.append(element("span", file.name, "file-name"));
    const meta = element("span", undefined, "file-meta");
    meta.append(element("span", `${(file.bytes / 1024).toFixed(1)} KB`));
    const badge = element("span", file.has_summary ? `已有总结 · ${file.summary_files.length} 份 Markdown` : file.partial_summary_files?.length ? "尚无完整总结" : "尚未总结", `summary-badge${file.has_summary ? " exists" : ""}`);
    if (file.has_summary) badge.title = file.summary_files.join("\n");
    meta.append(badge);
    if (file.partial_summary_files?.length) {
      const partial = element("span", `未完整生成 · ${file.partial_summary_files.length} 份 Markdown`, "summary-badge");
      partial.title = file.partial_summary_files.join("\n");
      meta.append(partial);
    }
    if (file.queue_status) meta.append(element("span", file.queue_status === "running" ? "正在处理" : "已在队列"));
    info.append(meta);
    label.append(input, info);
    list.append(label);
  }
  updateSelection();
}

async function refreshFiles() {
  loadingFiles = true;
  updateSelection();
  try {
    const data = await api("/api/files");
    files = data.files;
    selected = new Set([...selected].filter((name) => files.some((file) => file.name === name && !file.queue_status)));
    $("picker-output").textContent = `自动保存：${data.output_dir}${data.output_exists ? "" : "（首次完成时创建）"}`;
    renderFiles();
  } finally { loadingFiles = false; updateSelection(); }
}

async function openPicker(mode) {
  pickerMode = mode;
  selected.clear();
  files = [];
  $("file-search").value = "";
  $("only-new").checked = false;
  $("picker-title").textContent = mode === "single" ? "选择一个文件并总结" : "勾选文件加入队列";
  $("select-visible").hidden = mode === "single";
  $("clear-selection").hidden = mode === "single";
  $("picker-directory").textContent = `输入目录：${savedSourceDir}`;
  errorMessage("picker-error", null);
  $("file-list").replaceChildren(element("p", "正在读取文件与已有总结…", "note"));
  $("file-dialog").showModal();
  updateSelection();
  try { await refreshFiles(); } catch (error) { errorMessage("picker-error", error); }
}

async function showResult(taskId) {
  const requestId = ++resultRequest;
  const task = await api(`/api/tasks/${taskId}`);
  if (requestId !== resultRequest) return;
  displayedTask = taskId;
  resultTitle = task.title;
  resultIncomplete = task.result?.complete === false;
  $("result-title").textContent = task.source_name;
  $("result").value = task.result?.text || "";
  $("result-status").textContent = task.error || task.warning || statusText[task.status];
  $("result-save").textContent = task.saved_path ? `已保存：${task.saved_path}` : "";
  $("read-result").href = task.saved_path ? `/reader?name=${encodeURIComponent(task.saved_path.split(/[\\/]/).pop())}` : "/reader";
  const usage = task.result?.usage;
  $("result-meta").textContent = `${task.model}${usage?.total_tokens ? ` · ${usage.total_tokens.toLocaleString()} tokens` : ""}`;
  $("copy-result").disabled = !task.result?.text;
  $("download-result").disabled = !task.result?.text;
}

function taskRow(task, pending) {
  const row = element("li", undefined, "task-item");
  row.append(element("strong", task.source_name));
  const actions = element("div", undefined, "actions");
  actions.append(element("span", `${statusText[task.status]} · ${task.model}`, `status-label ${task.status}`));
  const button = element("button", pending ? "移除" : "查看");
  button.type = "button";
  button.setAttribute("aria-label", `${pending ? "移除" : "查看"} ${task.source_name}`);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      if (pending) renderQueue(await api(`/api/queue/${task.id}/remove`, {}));
      else { followLatest = false; await showResult(task.id); }
    } catch (error) { errorMessage("error", error); }
    finally { button.disabled = false; }
  });
  actions.append(button);
  row.append(actions);
  return row;
}

function renderQueue(state) {
  if (queue && state.revision < queue.revision) return;
  const changed = !queue || state.revision !== queue.revision;
  queue = state;
  $("queue-count").textContent = `${state.pending.length} 个等待`;
  $("queue-mode").textContent = state.paused ? "已暂停" : "执行中";
  $("open-single").disabled = !!state.current || !!state.pending.length;
  $("queue-start").disabled = !state.pending.length || !state.paused;
  $("queue-pause").disabled = state.paused || (!state.current && !state.pending.length);
  $("current-task").textContent = state.current
    ? `正在总结：${state.current.source_name} · ${Math.max(0, Math.floor(Date.now() / 1000 - state.current.started_at))} 秒${state.paused ? " · 完成后暂停" : ""}`
    : state.pending.length ? "等待开始，按列表顺序逐个处理。" : "当前没有运行任务。";
  if (changed) {
    $("pending-list").replaceChildren(...state.pending.map((task) => taskRow(task, true)));
    $("recent-list").replaceChildren(...state.recent.map((task) => taskRow(task, false)));
    $("queue-empty").hidden = !!state.pending.length;
    $("recent-empty").hidden = !!state.recent.length;
    if (followLatest && state.recent.length && state.recent[0].id !== displayedTask) {
      showResult(state.recent[0].id).catch((error) => errorMessage("error", error));
    }
    if ($("file-dialog").open && !submitting) refreshFiles().catch((error) => errorMessage("picker-error", error));
  }
  updateSelection();
}

async function pollQueue() {
  if (polling) return;
  polling = true;
  clearTimeout(timer);
  try { renderQueue(await api("/api/queue")); }
  catch (error) { errorMessage("error", error); }
  finally { polling = false; timer = setTimeout(pollQueue, 1500); }
}

$("open-single").addEventListener("click", () => openPicker("single"));
$("open-queue").addEventListener("click", () => openPicker("queue"));
$("close-picker").addEventListener("click", () => { if (!submitting) $("file-dialog").close(); });
$("file-dialog").addEventListener("cancel", (event) => { if (submitting) event.preventDefault(); });
$("file-search").addEventListener("input", renderFiles);
$("only-new").addEventListener("change", renderFiles);
$("refresh-files").addEventListener("click", () => refreshFiles().catch((error) => errorMessage("picker-error", error)));
$("select-visible").addEventListener("click", () => { for (const file of visibleFiles()) if (!file.queue_status) selected.add(file.name); renderFiles(); });
$("clear-selection").addEventListener("click", () => { selected.clear(); renderFiles(); });

$("picker-submit").addEventListener("click", async () => {
  submitting = true;
  renderFiles();
  errorMessage("picker-error", null);
  errorMessage("error", null);
  try {
    const names = [...selected];
    const response = await api(pickerMode === "single" ? "/api/summarize" : "/api/queue", pickerMode === "single" ? {name: names[0]} : {names});
    followLatest = true;
    renderQueue(response.queue);
    notice(`${pickerMode === "single" ? "已提交总结" : `已加入 ${response.added.length} 个任务`}${response.skipped.length ? `；${response.skipped.length} 个已在队列，未重复添加` : ""}。${pickerMode === "queue" && response.queue.paused ? "点击“开始 / 继续队列”执行。" : ""}`);
    $("file-dialog").close();
  } catch (error) {
    errorMessage("picker-error", error);
  } finally {
    submitting = false;
    renderFiles();
    await pollQueue();
  }
});

for (const [id, action] of [["queue-start", "start"], ["queue-pause", "pause"]]) {
  $(id).addEventListener("click", async () => {
    $(id).disabled = true;
    try { renderQueue(await api(`/api/queue/${action}`, {})); }
    catch (error) { errorMessage("error", error); }
  });
}

$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  errorMessage("error", null);
  try {
    const config = await api("/api/settings", {source_dir: $("source-dir").value, api_key: $("api-key").value, clear_key: $("clear-key").checked});
    $("api-key").value = "";
    $("clear-key").checked = false;
    displaySettings(config);
    $("settings-status").textContent = "设置已保存，新任务生效";
  } catch (error) { errorMessage("error", error); }
  finally { button.disabled = false; }
});
$("reload-agent").addEventListener("click", () => refreshAgent().catch((error) => errorMessage("error", error)));
$("download-result").addEventListener("click", () => {
  const url = URL.createObjectURL(new Blob([$("result").value], {type: "text/markdown;charset=utf-8"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${resultTitle}.summary${resultIncomplete ? ".partial" : ""}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
$("copy-result").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("result").value); notice("总结已复制。"); }
  catch { errorMessage("error", "复制失败，请选中总结正文后手动复制。"); }
});

async function init() {
  try { displaySettings(await api("/api/settings")); } catch (error) { errorMessage("error", error); }
  await Promise.all([refreshAgent().catch((error) => errorMessage("error", error)), pollQueue()]);
}
init();
