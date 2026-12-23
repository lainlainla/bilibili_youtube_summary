const $ = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="summary-token"]').content;
let documents = [];
let current = null;
let opening = 0;
let saving = false;
let refreshing = false;
let loading = false;

async function api(path, data) {
  const response = await fetch(path, {method: data === undefined ? "GET" : "POST",
    headers: {"Content-Type": "application/json", "X-Summary-Token": token},
    body: data === undefined ? undefined : JSON.stringify(data), cache: "no-store"});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
  return result;
}

function error(message) {
  $("reader-error").textContent = message?.message || message || "";
  $("reader-error").hidden = !message;
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

const readerLayout = document.querySelector(".reader-layout");
const libraryPanel = readerLayout.querySelector(".library-panel");
const readingPanel = readerLayout.querySelector(".reading-panel");
document.body.classList.add("reader-page");
libraryPanel.id = "library-panel";
for (const region of [libraryPanel, readingPanel, $("library-list")]) region.tabIndex = 0;
const sidebarToolbar = element("div", undefined, "reader-toolbar");
const sidebarToggle = element("button", undefined);
sidebarToggle.type = "button";
sidebarToggle.setAttribute("aria-controls", libraryPanel.id);
sidebarToolbar.append(sidebarToggle);
readerLayout.before(sidebarToolbar);

function setSidebarCollapsed(collapsed) {
  libraryPanel.hidden = collapsed;
  readerLayout.classList.toggle("sidebar-collapsed", collapsed);
  sidebarToggle.setAttribute("aria-expanded", String(!collapsed));
  sidebarToggle.textContent = collapsed ? "展开侧边栏" : "收起侧边栏";
  $("reading-empty").querySelector("h1").textContent = collapsed
    ? "展开侧边栏后选择一份总结。"
    : "从侧边栏选一份总结。";
}

const sidebarPreference = "summary.reader.sidebarCollapsed";
let sidebarCollapsed = false;
try { sidebarCollapsed = localStorage.getItem(sidebarPreference) === "true"; }
catch { /* The switch still works without storage access. */ }
setSidebarCollapsed(sidebarCollapsed);
sidebarToggle.addEventListener("click", () => {
  const collapsed = !libraryPanel.hidden;
  setSidebarCollapsed(collapsed);
  try { localStorage.setItem(sidebarPreference, String(collapsed)); }
  catch { /* Keep the current page state. */ }
});

document.addEventListener("wheel", (event) => {
  if (event.ctrlKey || event.defaultPrevented || libraryPanel.hidden
      || readingPanel.contains(event.target) || libraryPanel.contains(event.target)
      || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
  // Only the sidebar receives vertical scrolling from the space outside both panels.
  event.preventDefault();
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? libraryPanel.clientHeight : 1;
  libraryPanel.scrollTop += event.deltaY * unit;
}, {passive: false});

function tagParts(doc) {
  return {...doc, tagSchema: Array.isArray(doc.manual_tags),
    manual_tags: doc.manual_tags ?? doc.tags ?? [], video_tags: doc.video_tags ?? []};
}

// Group spelling variants and close concepts without rewriting the underlying tags.
const tagKey = tag => tag.normalize("NFKC").toLowerCase().replace(/\s+/gu, "");
const tagAliases = new Map();
for (const [label, ...aliases] of [
  ["人工智能", "AI", "Artificial Intelligence"],
  ["大语言模型", "LLM", "LLMs", "大模型", "通用大模型", "Large Language Model"],
  ["智能体", "Agent", "AI Agent", "AI智能体", "智能体系统"],
  ["个人智能体", "个人Agent", "Personal Agent", "C端Agent"],
  ["多智能体协作", "多Agent并行", "并行agent", "agent协作", "multi-agent", "multi-agent collaboration"],
  ["自进化智能体", "Agent自进化", "Self-Evolving Agents"],
  ["智能体工程", "Agent工程", "Harness", "Harness Engineering", "Agent Harness", "脚手架工程"],
  ["智能体经济", "Agent经济"],
  ["强化学习", "RL", "Reinforcement Learning", "真机强化学习"],
  ["人类反馈强化学习", "RLHF", "基于人类反馈的强化学习", "Reinforcement Learning from Human Feedback"],
  ["视觉—语言—动作模型", "VLA", "视觉语言动作模型", "Vision Language Action", "Vision-Language-Action", "双系统VLA", "OpenVLA"],
  ["世界模型", "World Model", "World Models", "世界模型架构对比"],
  ["具身智能", "Embodied AI", "Embodied Intelligence"],
  ["人形机器人", "Humanoid Robot", "Humanoid Robotics", "NASA人形机器人"],
  ["自动驾驶", "端到端自动驾驶", "Self-Driving", "Autonomous Driving", "Robotaxi"],
  ["开源模型", "开放权重模型", "开源模型降本", "Open-Weight Models"],
  ["模型量化", "Model Quantization", "权重量化"],
  ["知识蒸馏", "模型蒸馏", "蒸馏", "自蒸馏", "Knowledge Distillation", "Self-Distillation"],
  ["上下文管理", "Context Management", "上下文工程", "Context Engineering"],
  ["数据标注", "数据注释", "Data Labeling", "Data Annotation", "pairwise标注"],
  ["Token经济", "Token成本", "Token定价", "Token经济学", "Token计价", "Token Economics", "Token Pricing"],
  ["英伟达", "NVIDIA"],
  ["美联储", "Federal Reserve", "Fed", "美联储加息", "美联储资产负债表"],
  ["通胀", "通货膨胀", "Inflation", "核心通胀", "通胀归因", "通胀超发"]
]) {
  for (const tag of [label, ...aliases]) tagAliases.set(tagKey(tag), label);
}

function groupTags(tags) {
  const groups = new Map();
  for (const tag of tags) {
    const label = tagAliases.get(tagKey(tag)) || tag;
    const key = tagKey(label);
    if (!groups.has(key)) groups.set(key, {label, key, members: []});
    groups.get(key).members.push(tag);
  }
  return [...groups.values()];
}

function selectedTags(doc) {
  const source = $("tag-source-filter").value;
  return source === "manual" ? doc.manual_tags : source === "video" ? doc.video_tags : doc.tags;
}

// The running server may still have a cached template from before this update.
if (!$("tag-source-filter")) {
  const field = element("div");
  const label = element("label", "Tag 来源");
  label.htmlFor = "tag-source-filter";
  const select = element("select");
  select.id = "tag-source-filter";
  select.append(new Option("全部", "all"), new Option("我的 tag", "manual"), new Option("视频 tag · API", "video"));
  field.append(label, select);
  $("tag-filter").parentElement.parentElement.append(field);
}
if (!$("video-tags")) {
  $("reading-tags").before(element("p", "我的 tag", "tag-heading"));
  const tags = element("div", undefined, "tag-list video-tags");
  tags.id = "video-tags";
  $("tag-form").after(element("p", "视频 tag · API 生成", "tag-heading"), tags);
}
if (!$("reading-originals")) {
  const details = element("details", undefined, "reading-outline source-links");
  details.id = "reading-originals";
  details.hidden = true;
  // Static markup also supports a template cached by a still-running Flask service.
  details.innerHTML = '<summary>原始内容 <span id="original-count"></span></summary><p id="original-folder" class="note"></p><ul id="original-links"></ul><details id="reading-versions" hidden><summary>历史版本 <span id="version-count"></span></summary><ul id="version-links"></ul></details>';
  $("reading-outline").after(details);
}
if (!$("reading-parents")) {
  const parents = element("p", "", "note");
  parents.id = "reading-parents";
  parents.hidden = true;
  $("reading-filename").after(parents);
}

function sourceLink(source, newTab = true) {
  const link = element(source.available ? "a" : "span", `${source.title}${source.available ? " ↗" : "（文件不存在）"}`);
  if (source.available) {
    link.href = `/reader?name=${encodeURIComponent(source.name)}`;
    if (newTab) { link.target = "_blank"; link.rel = "noopener noreferrer"; }
    link.title = source.path || source.name;
  }
  return link;
}

function renderSources(doc) {
  const originals = doc.originals || [], versions = doc.versions || [], parents = doc.parents || [];
  $("reading-originals").hidden = !originals.length && !versions.length;
  $("reading-originals").open = false;
  $("original-count").textContent = `（${originals.length}）`;
  $("original-folder").textContent = doc.archive_folder ? `保存文件夹：${doc.archive_folder}` : "";
  for (const [id, sources] of [["original-links", originals], ["version-links", versions]]) {
    $(id).replaceChildren(...sources.map(source => {
      const row = element("li"); row.append(sourceLink(source)); return row;
    }));
  }
  $("reading-versions").hidden = !versions.length;
  $("version-count").textContent = `（${versions.length}）`;
  $("reading-parents").hidden = !parents.length;
  $("reading-parents").replaceChildren();
  if (parents.length) {
    $("reading-parents").append(document.createTextNode("已归档 · 返回最终总结： "));
    for (const parent of parents) $("reading-parents").append(sourceLink(parent, false), document.createTextNode(" "));
  }
}

function updateFilters() {
  const chosen = $("tag-filter").value;
  const groups = groupTags(documents.flatMap(selectedTags)).sort((a, b) => a.label.localeCompare(b.label));
  $("tag-filter").replaceChildren(new Option("全部 tag", ""), ...groups.map(group => new Option(group.label, group.key)));
  if (groups.some(group => group.key === chosen)) $("tag-filter").value = chosen;
}

function renderLibrary() {
  const query = $("library-search").value.trim().toLocaleLowerCase();
  const status = $("read-filter").value;
  const tag = $("tag-filter").value;
  const visible = documents.filter(doc => {
    const tags = selectedTags(doc);
    const groups = groupTags(tags);
    return (!query || [doc.title, doc.name, ...tags, ...groups.map(group => group.label)]
      .some(value => value.toLocaleLowerCase().includes(query))) &&
      (status === "all" || doc.read === (status === "read")) &&
      (!$("star-filter").checked || doc.star) && (!tag || groups.some(group => group.key === tag));
  });
  $("library-count").textContent = `${visible.length} / ${documents.length} 份 · ${documents.filter((doc) => !doc.read).length} not read · ${documents.filter((doc) => doc.star).length} star`;
  $("library-list").replaceChildren();
  for (const doc of visible) {
    const item = element("li");
    const button = element("button", undefined, "library-item");
    button.type = "button";
    button.title = doc.name;
    button.disabled = saving;
    if (current?.name === doc.name) button.setAttribute("aria-current", "true");
    button.append(element("strong", doc.title.replace(/^transcript_/, "")));
    const meta = element("span", undefined, "library-item-meta");
    meta.append(element("span", doc.read ? "✓ read" : "○ not read", doc.read ? "is-read" : "is-unread"));
    if (doc.star) meta.append(element("span", "★ star", "is-star"));
    if (doc.incomplete) meta.append(element("span", "未完整生成", "is-partial"));
    meta.append(element("span", new Date(doc.modified * 1000).toLocaleDateString()));
    button.append(meta);
    for (const [label, tags] of [["我的", doc.manual_tags], ["视频", doc.video_tags]]) {
      if (!tags.length) continue;
      const grouped = groupTags(tags);
      const line = element("span", `${label}：${grouped.slice(0, 4).map(group => `#${group.label}`).join(" · ")}${grouped.length > 4 ? ` · +${grouped.length - 4}` : ""}`, "library-item-tags");
      line.title = grouped.map(group => `${group.label}：${group.members.join("、")}`).join("\n");
      button.append(line);
    }
    button.addEventListener("click", () => openDocument(doc.name).catch(error));
    item.append(button);
    $("library-list").append(item);
  }
  $("library-empty").hidden = !!visible.length;
}

function renderTagChip(tag, manual) {
  const chip = element(manual ? "button" : "span", `#${tag}${manual ? " ×" : ""}`,
    manual ? "tag-chip" : "tag-chip video-tag");
  if (manual) {
    chip.type = "button";
    chip.disabled = saving || loading || refreshing;
    chip.setAttribute("aria-label", `删除 tag ${tag}`);
    chip.addEventListener("click", () => saveMarks({manual_tags: current.manual_tags.filter(value => value !== tag)}));
  }
  return chip;
}

function renderTagGroup(group, manual) {
  const {label, members} = group;
  if (members.length === 1 && members[0] === label) return renderTagChip(label, manual);
  const details = element("details", undefined, "tag-group");
  const heading = element("summary", `#${label} · ${members.length}`, manual ? "tag-chip" : "tag-chip video-tag");
  heading.title = members.join("、");
  const children = element("div", undefined, "tag-group-members");
  children.append(...members.map(tag => renderTagChip(tag, manual)));
  details.append(heading, children);
  return details;
}

function renderMarks() {
  for (const id of ["mark-unread", "mark-read", "mark-star", "new-tag", "edit-document"])
    $(id).disabled = saving || loading || refreshing || !current;
  $("tag-form").querySelector("button").disabled = saving || loading || refreshing || !current;
  if (!current) return;
  $("mark-unread").setAttribute("aria-pressed", String(!current.read));
  $("mark-read").setAttribute("aria-pressed", String(current.read));
  $("mark-star").setAttribute("aria-pressed", String(current.star));
  $("mark-star").textContent = current.star ? "★ star" : "☆ star";
  $("reading-tags").replaceChildren(...groupTags(current.manual_tags).map(group => renderTagGroup(group, true)));
  if (!current.manual_tags.length) $("reading-tags").append(element("span", "暂无我的 tag", "note"));
  $("video-tags").replaceChildren(...groupTags(current.video_tags).map(group => renderTagGroup(group, false)));
  if (!current.video_tags.length) $("video-tags").append(element("span", current.tagSchema ? "等待 API 生成关键词" : "重启 summary 服务后生成", "note"));
}

const markdownBody = $("markdown-content");
const readingBody = element("div", undefined, "reading-body");
const commentRail = element("aside", undefined, "comment-rail");
commentRail.setAttribute("aria-label", "正文批注");
commentRail.hidden = true;
markdownBody.before(readingBody);
readingBody.append(markdownBody, commentRail);

function annotationSection(label, className, open) {
  const panel = element("details", undefined, className);
  const heading = element("summary", label);
  const list = element("ul", undefined, "highlight-list");
  panel.open = open;
  panel.append(heading, list);
  return {panel, heading, list, label};
}

const sections = {
  highlight: annotationSection("高亮摘录", "reading-outline reading-highlights", true),
  note: annotationSection("批注", "reading-outline reading-comments", true),
  bookmark: annotationSection("收藏夹", "reading-bookmarks", true)
};
$("reading-incomplete").after(sections.highlight.panel, sections.note.panel);
sections.highlight.heading.after(element("p", "选中正文，可以高亮、划线、收藏或添加批注。标注保存在当前浏览器。", "note"));
$("reading-outline").append(sections.bookmark.panel);

const annotationMenu = element("div", undefined, "highlight-action");
annotationMenu.hidden = true;
annotationMenu.setAttribute("role", "group");
annotationMenu.setAttribute("aria-label", "文字标注");
readingBody.after(annotationMenu);
const highlightKey = () => `summary.reader.highlights:${current.name}`;
const annotationNames = {highlight: "高亮", underline: "划线", bookmark: "收藏", note: "批注"};
let selectedRange = null;
let visibleNotes = [];
const expandedNotes = new Set();
const entryKey = entry => JSON.stringify([entry.start, entry.text, entry.kind]);

function readAnnotations() {
  try {
    const entries = JSON.parse(localStorage.getItem(highlightKey()) || "[]");
    return Array.isArray(entries) ? entries.filter(entry => entry && Number.isSafeInteger(entry.start)
      && entry.start >= 0 && typeof entry.text === "string" && entry.text.trim()
      && (entry.kind === undefined || Object.hasOwn(annotationNames, entry.kind))
      && (entry.kind !== "note" || typeof entry.note === "string"))
      .map(entry => ({kind: "highlight", ...entry})) : [];
  } catch { return []; }
}

function writeAnnotation(entry, remove = false) {
  const key = entryKey(entry);
  const entries = readAnnotations().filter(item => entryKey(item) !== key);
  if (!remove) entries.push(entry);
  try {
    localStorage.setItem(highlightKey(), JSON.stringify(entries.sort((a, b) => a.start - b.start)));
  } catch {
    error("无法保存标注，请检查浏览器本地存储设置或可用空间。");
    return false;
  }
  renderAnnotations();
  return true;
}

function annotationButton(label, action, className) {
  const button = element("button", label, className);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function jumpToAnnotation(range) {
  const target = range.getClientRects()[0];
  if (target) readingPanel.scrollTop += target.top - readingPanel.getBoundingClientRect().top - 20;
}

let commentLayoutFrame = 0;
function positionComments() {
  cancelAnimationFrame(commentLayoutFrame);
  commentLayoutFrame = requestAnimationFrame(() => {
    const panel = commentRail.getBoundingClientRect();
    let bottom = 0;
    for (const {range, box} of visibleNotes) {
      const anchor = range.getClientRects()[0];
      if (!anchor) continue;
      const top = Math.max(bottom, anchor.top - panel.top);
      box.style.top = `${top}px`;
      bottom = top + box.offsetHeight + 6;
    }
    commentRail.style.minHeight = visibleNotes.length ? `${Math.max(0, bottom - 6)}px` : "";
  });
}
const commentObserver = new ResizeObserver(positionComments);

function renderAnnotations() {
  const text = markdownBody.textContent;
  const nodes = [];
  const walker = document.createTreeWalker(markdownBody, NodeFilter.SHOW_TEXT);
  let total = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.length) nodes.push({node, start: total, end: total + node.length});
    total += node.length;
  }
  const ranges = {highlight: [], underline: [], note: []};
  const entries = readAnnotations();
  for (const [kind, section] of Object.entries(sections)) {
    const count = entries.filter(entry => entry.kind === kind).length;
    section.heading.textContent = `${section.label}（${count}）`;
    section.list.replaceChildren();
    if (!count && kind === "bookmark") section.list.append(element("li", "暂无收藏", "note"));
    if (kind === "bookmark") $("reading-outline").firstElementChild.textContent =
      count ? `目录 · 收藏 ${count}` : "目录";
    if (kind === "note") section.panel.hidden = !count;
  }
  commentObserver.disconnect();
  visibleNotes = [];
  commentRail.replaceChildren();
  for (const entry of entries) {
    let start = entry.start;
    if (text.slice(start, start + entry.text.length) !== entry.text) {
      start = text.indexOf(entry.text);
      if (start !== text.lastIndexOf(entry.text)) start = -1;
    }
    const end = start + entry.text.length;
    const first = start >= 0 && nodes.find(node => node.end > start);
    const last = first && nodes.find(node => node.end >= end);
    let range = null;
    if (last) {
      range = document.createRange();
      range.setStart(first.node, start - first.start);
      range.setEnd(last.node, end - last.start);
      ranges[entry.kind]?.push(range);
    }
    if (entry.kind === "underline") continue;
    let box = null;
    if (range && entry.kind === "note") {
      const key = entryKey(entry);
      box = element("details", undefined, "comment-box");
      box.open = expandedNotes.has(key);
      const marker = element("summary", "💬");
      marker.title = "展开或收起批注";
      marker.setAttribute("aria-label", "展开或收起正文批注");
      const card = element("div", undefined, "comment-card");
      card.append(element("p", entry.note), annotationButton("编辑批注", () => editAnnotation(entry)));
      box.append(marker, card);
      box.addEventListener("toggle", () => {
        if (!box.isConnected) return;
        if (box.open) expandedNotes.add(key);
        else expandedNotes.delete(key);
        positionComments();
      });
      commentRail.append(box);
      visibleNotes.push({range, box});
      commentObserver.observe(box);
    }
    const row = element("li", undefined, "highlight-row");
    const excerpt = element("div", undefined, "annotation-excerpt");
    if (range) {
      const jump = annotationButton(entry.text.trim(), () => {
        if (box) box.open = true;
        requestAnimationFrame(() => jumpToAnnotation(range));
      }, "highlight-quote");
      jump.title = "跳到正文";
      excerpt.append(jump);
    } else {
      excerpt.append(element("span", entry.text.trim(), "highlight-quote"), element("p", "原位置已变化", "note"));
    }
    if (entry.kind === "note") {
      excerpt.append(element("p", entry.note, "annotation-note"), annotationButton("编辑批注", () => editAnnotation(entry)));
    }
    const remove = annotationButton("移除", () => writeAnnotation(entry, true), "highlight-remove");
    remove.setAttribute("aria-label", `移除${annotationNames[entry.kind]}`);
    row.append(excerpt, remove);
    sections[entry.kind].list.append(row);
  }
  commentRail.hidden = !visibleNotes.length;
  if (visibleNotes.length) commentObserver.observe(markdownBody);
  positionComments();
  if (window.CSS?.highlights && window.Highlight) {
    for (const [kind, spans] of Object.entries(ranges)) {
      const annotation = new Highlight(...spans);
      annotation.priority = kind === "underline" ? 2 : kind === "highlight" ? 1 : 0;
      CSS.highlights.set(`reader-${kind}`, annotation);
    }
  }
}

function showAnnotationMenu() {
  selectedRange = null;
  annotationMenu.hidden = true;
  const selection = window.getSelection();
  if (!current || loading || selection?.rangeCount !== 1 || selection.isCollapsed
      || annotationEditor.dialog.open || contentEditor.dialog.open) return;
  const range = selection.getRangeAt(0);
  if (!markdownBody.contains(range.startContainer) || !markdownBody.contains(range.endContainer)
      || !range.toString().trim()) return;
  const panel = readingPanel.getBoundingClientRect();
  const rect = Array.from(range.getClientRects()).reverse().find(
    box => box.width && box.bottom > panel.top && box.top < panel.bottom);
  if (!rect) return;
  selectedRange = range.cloneRange();
  annotationMenu.hidden = false;
  annotationMenu.style.left = `${Math.max(panel.left + 8, Math.min(rect.left, panel.right - annotationMenu.offsetWidth - 8))}px`;
  annotationMenu.style.top = `${rect.bottom + annotationMenu.offsetHeight + 8 < panel.bottom
    ? rect.bottom + 6 : Math.max(panel.top + 6, rect.top - annotationMenu.offsetHeight - 6)}px`;
}

function markSelection(kind) {
  if (!selectedRange || !current || loading || !markdownBody.contains(selectedRange.startContainer)) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(markdownBody);
  prefix.setEnd(selectedRange.startContainer, selectedRange.startOffset);
  const entry = {kind, start: prefix.toString().length, text: selectedRange.toString()};
  const existing = readAnnotations().find(item => entryKey(item) === entryKey(entry));
  if (kind === "note") editAnnotation(existing || entry);
  else if (!writeAnnotation(entry, Boolean(existing))) return;
  window.getSelection().removeAllRanges();
  showAnnotationMenu();
}
for (const [kind, label] of Object.entries(annotationNames)) {
  annotationMenu.append(annotationButton(kind === "highlight" ? "添加高亮" : label, () => markSelection(kind)));
}
annotationMenu.addEventListener("pointerdown", event => event.preventDefault());
document.addEventListener("selectionchange", showAnnotationMenu);
readingPanel.addEventListener("scroll", showAnnotationMenu, {passive: true});
window.addEventListener("resize", showAnnotationMenu);
window.addEventListener("storage", event => {
  if (current && (event.key === highlightKey() || event.key === null)) renderAnnotations();
});

function makeReadingEditor(title, label, submit) {
  const dialog = element("dialog", undefined, "reading-editor");
  dialog.setAttribute("aria-label", title);
  const form = element("form");
  const input = element("textarea");
  input.setAttribute("aria-label", label);
  input.required = true;
  const status = element("p", "", "note");
  status.setAttribute("role", "status");
  const actions = element("div", undefined, "dialog-footer");
  const cancel = annotationButton("取消", () => dialog.close());
  const save = element("button", "保存", "primary");
  save.type = "submit";
  actions.append(cancel, save);
  form.append(element("h2", title), input, status, actions);
  dialog.append(form);
  document.body.append(dialog);
  dialog.addEventListener("cancel", event => {
    if (cancel.disabled) event.preventDefault();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = cancel.disabled = input.readOnly = true;
    status.textContent = "正在保存…";
    try {
      await submit(input.value);
      dialog.close();
    } catch (failure) { status.textContent = failure.message; }
    finally { save.disabled = cancel.disabled = input.readOnly = false; }
  });
  return {dialog, open(value, unavailable = "") {
    input.value = value;
    status.textContent = unavailable;
    save.disabled = Boolean(unavailable);
    dialog.showModal();
    input.focus();
  }};
}

let editingAnnotation = null;
const annotationEditor = makeReadingEditor("编辑批注", "批注内容", value => {
  if (!value.trim()) throw new Error("请输入批注内容。");
  if (!writeAnnotation({...editingAnnotation, note: value.trim()})) throw new Error("无法保存批注。");
});

function editAnnotation(entry) {
  editingAnnotation = entry;
  annotationEditor.open(entry.note || "");
}

const contentEditor = makeReadingEditor("编辑正文", "Markdown 正文", async text => {
  const doc = await api("/api/library/document", {name: current.name, revision: current.revision, text});
  documents = documents.map(item => item.name === doc.name ? {...item, ...tagParts(doc)} : item);
  updateFilters();
  displayDocument(doc);
  $("mark-status").textContent = "正文已保存";
});
const editContent = annotationButton("编辑正文", () => {
  if (current && !saving && !loading && !refreshing) {
    contentEditor.open(current.editable_text ?? current.text,
      current.revision ? "" : "当前服务还未加载编辑功能。请在现有队列处理完后重启服务。");
  }
});
editContent.id = "edit-document";
$("mark-star").after(editContent);

async function openDocument(name) {
  if (saving) return;
  const request = ++opening;
  loading = true;
  renderMarks();
  error(null);
  $("mark-status").textContent = "正在打开…";
  let doc;
  try {
    doc = await api(`/api/library/document?name=${encodeURIComponent(name)}`);
  } catch (failure) {
    if (request === opening) { $("mark-status").textContent = "打开失败"; throw failure; }
    return;
  } finally {
    if (request === opening) { loading = false; renderMarks(); }
  }
  if (request === opening) displayDocument(doc);
}

function displayDocument(doc) {
  if (current?.name !== doc.name) {
    readingPanel.scrollTop = 0;
    expandedNotes.clear();
    for (const section of Object.values(sections)) section.panel.open = true;
    $("reading-outline").open = false;
  }
  current = tagParts(doc);
  $("reading-empty").hidden = true;
  $("reading-document").hidden = false;
  $("reading-title").textContent = doc.title.replace(/^transcript_/, "");
  $("reading-filename").textContent = doc.path || doc.name;
  renderSources(doc);
  $("reading-incomplete").hidden = !doc.incomplete;
  // HTML comes only from the backend Markdown parser with raw HTML disabled.
  markdownBody.innerHTML = doc.html;
  renderAnnotations();
  showAnnotationMenu();
  for (const link of markdownBody.querySelectorAll("a[href]")) {
    if (!link.getAttribute("href").startsWith("#")) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
  }
  $("outline-links").replaceChildren(...doc.outline.map((heading) => {
    const link = element("a", heading.text);
    link.href = `#${heading.id}`;
    link.style.paddingLeft = `${Math.max(0, heading.level - 2) * 12}px`;
    return link;
  }));
  $("outline-links").hidden = !doc.outline.length;
  $("new-tag").value = "";
  $("mark-status").textContent = "";
  history.replaceState(null, "", `/reader?name=${encodeURIComponent(doc.name)}`);
  renderMarks();
  renderLibrary();
}

async function saveMarks(changes) {
  if (!current || saving || loading || refreshing) return;
  saving = true;
  ++opening; // Ignore an older document response while saving this file's marks.
  error(null);
  $("mark-status").textContent = "正在保存…";
  renderMarks();
  renderLibrary();
  try {
    if ("manual_tags" in changes && !current.tagSchema) {
      changes = {...changes, tags: changes.manual_tags};
      delete changes.manual_tags;
    }
    const saved = tagParts(await api("/api/library/metadata", {name: current.name, ...changes}));
    current = {...current, ...saved};
    documents = documents.map((doc) => doc.name === saved.name ? saved : doc);
    updateFilters();
    $("mark-status").textContent = "已保存";
    if ("tags" in changes || "manual_tags" in changes) $("new-tag").value = "";
  } catch (failure) {
    $("mark-status").textContent = "保存失败";
    error(failure);
  } finally {
    saving = false;
    renderMarks();
    renderLibrary();
  }
}

async function refreshLibrary() {
  if (refreshing || saving) return;
  refreshing = true;
  renderMarks();
  $("refresh-library").disabled = true;
  error(null);
  try {
    const data = await api("/api/library");
    documents = data.documents.map(tagParts);
    $("library-directory").textContent = `${data.output_dir}${data.archived ? ` · 已收纳 ${data.archived} 份来源及历史版本，可从最终总结的“原始内容”打开。` : ""}`;
    updateFilters();
    renderLibrary();
    const requested = current?.name || new URLSearchParams(location.search).get("name");
    if (requested) await openDocument(requested);
  } finally {
    refreshing = false;
    renderMarks();
    $("refresh-library").disabled = false;
  }
}

$("refresh-library").addEventListener("click", () => refreshLibrary().catch(error));
$("library-search").addEventListener("input", renderLibrary);
for (const id of ["read-filter", "tag-filter", "star-filter"])
  $(id).addEventListener("change", renderLibrary);
$("tag-source-filter").addEventListener("change", () => { updateFilters(); renderLibrary(); });
$("mark-unread").addEventListener("click", () => saveMarks({read: false}));
$("mark-read").addEventListener("click", () => saveMarks({read: true}));
$("mark-star").addEventListener("click", () => saveMarks({star: !current.star}));
$("tag-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const tag = $("new-tag").value.trim().replace(/^#+/, "").trim();
  if (tag && current) saveMarks({manual_tags: [...current.manual_tags, tag]});
});
$("copy-markdown").addEventListener("click", async () => {
  if (!current) return;
  try { await navigator.clipboard.writeText(current.text); $("mark-status").textContent = "Markdown 已复制"; }
  catch { error("复制失败，请使用下载 Markdown。"); }
});
$("download-markdown").addEventListener("click", () => {
  if (!current) return;
  const url = URL.createObjectURL(new Blob([current.text], {type: "text/markdown;charset=utf-8"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = current.name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
refreshLibrary().catch(error);
