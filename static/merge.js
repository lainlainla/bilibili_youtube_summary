let mergePolling = false;
let mergePollTimer;
let automaticState = null;
let automaticSaving = false;

// A running Flask service can retain its old template until restart.
if (!$("auto-merge-toggle") && $("open-merge")) {
  const controls = element("div", undefined, "auto-merge-controls");
  controls.append(element("h3", "自动合并"));
  controls.append(element("p", "DeepSeek 自动识别重复并合并，无需逐组确认。★ star 不参与。", "note"));
  const status = element("p", "正在连接…", "note");
  status.id = "auto-merge-status";
  status.setAttribute("role", "status");
  const notice = element("div", "", "error");
  notice.id = "auto-merge-error";
  notice.hidden = true;
  notice.setAttribute("role", "alert");
  const actions = element("div", undefined, "actions");
  for (const [id, label] of [["auto-merge-toggle", "读取状态…"], ["auto-merge-retry", "重新扫描 / 重试"]]) {
    const button = element("button", label);
    button.id = id;
    button.type = "button";
    button.disabled = true;
    actions.append(button);
  }
  controls.append(status, notice, actions);
  $("open-merge").replaceWith(controls);
  $("merge-dialog")?.remove();
}

function renderAutomatic(state) {
  automaticState = state;
  $("auto-merge-status").textContent = `${state.enabled ? "已开启" : "已关闭"}${state.busy ? " · 处理中" : ""} · ${state.message}`;
  $("auto-merge-error").textContent = state.error || "";
  $("auto-merge-error").hidden = !state.error;
  $("auto-merge-toggle").textContent = state.enabled ? "关闭自动合并" : "开启自动合并";
  $("auto-merge-toggle").disabled = automaticSaving;
  $("auto-merge-toggle").setAttribute("aria-pressed", String(state.enabled));
  $("auto-merge-retry").disabled = automaticSaving || !state.enabled || state.busy;
}

async function configureAutomatic(retry = false) {
  if (!automaticState || automaticSaving) return;
  automaticSaving = true;
  renderAutomatic(automaticState);
  try {
    const state = await api("/api/merge/automatic", {enabled: retry ? true : !automaticState.enabled, retry});
    renderAutomatic(state);
    $("merge-tasks").open = true;
  } catch (failure) { error(failure); }
  finally { automaticSaving = false; if (automaticState) renderAutomatic(automaticState); }
}

function mergeRenderQueue(state) {
  const groups = [...(state.current ? [state.current] : []), ...state.pending, ...state.recent].filter((task) => task.kind === "merge");
  $("merge-task-count").textContent = `${groups.length} 组`;
  $("merge-queue-note").textContent = state.paused && state.pending.length ? "整个队列已暂停，合并组等待继续。" : state.current ? "与生成总结共用串行队列，按提交顺序执行。" : groups.length ? "已保存的合并结果可直接打开阅读。" : "还没有合并任务。";
  $("merge-queue-start").hidden = !(state.paused && state.pending.length);
  $("merge-task-list").replaceChildren(...groups.map((task) => {
    const row = element("li", undefined, "task-item");
    row.append(element("strong", task.source_name));
    const labels = {queued: "等待中", running: "正在合并", completed: "已保存", attention: "需要查看", failed: "失败"};
    row.append(element("p", task.error || task.warning || labels[task.status], "note"));
    if (task.saved_path) {
      const link = element("a", "阅读合并结果 ↗", "merge-result-link");
      link.href = `/reader?name=${encodeURIComponent(task.saved_path.split(/[\\/]/).pop())}`;
      row.append(link);
    } else if (task.result?.text || task.status === "attention") {
      row.append(element("a", "在生成总结页面查看结果 ↗"));
      row.lastChild.href = "/";
    }
    if (task.status === "queued") {
      const remove = element("button", "移除等待组");
      remove.type = "button";
      remove.addEventListener("click", async () => {
        remove.disabled = true;
        try { mergeRenderQueue(await api(`/api/queue/${task.id}/remove`, {})); }
        catch (failure) { error(failure); }
      });
      row.append(remove);
    }
    return row;
  }));
}

async function mergePollQueue() {
  if (mergePolling) return;
  mergePolling = true;
  clearTimeout(mergePollTimer);
  try {
    const [queue, automatic] = await Promise.all([api("/api/queue"), (async () => {
      const response = await fetch("/api/merge/automatic", {headers: {"X-Summary-Token": token}, cache: "no-store"});
      if (response.status === 404) return null;
      const state = await response.json();
      if (!response.ok) throw new Error(state.error || "自动合并状态读取失败。");
      return state;
    })()]);
    mergeRenderQueue(queue);
    if (automatic) renderAutomatic(automatic);
    else {
      $("auto-merge-status").textContent = `新版本需重启 summary 服务。当前 ${queue.pending.length} 个等待任务，请处理完队列后重启，避免丢失。`;
      $("auto-merge-toggle").textContent = "重启服务后生效";
      $("auto-merge-toggle").disabled = true;
      $("auto-merge-retry").disabled = true;
    }
  }
  catch (failure) { $("merge-queue-note").textContent = failure.message; }
  finally { mergePolling = false; mergePollTimer = setTimeout(mergePollQueue, 2500); }
}

$("auto-merge-toggle").addEventListener("click", () => configureAutomatic());
$("auto-merge-retry").addEventListener("click", () => configureAutomatic(true));
$("merge-queue-start").addEventListener("click", async () => {
  $("merge-queue-start").disabled = true;
  try { mergeRenderQueue(await api("/api/queue/start", {})); }
  catch (failure) { error(failure); }
  finally { $("merge-queue-start").disabled = false; }
});
mergePollQueue();
