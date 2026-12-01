import {call, errorText, feedback} from "../ops_admin/client.js";

const $ = id => document.getElementById(id);
const api = (url, options) => call("/engine-studio" + url, options);
const post = (url, body) => api(url, {method: "POST", body});
const providerForm = $("provider-form");
const profileForm = $("profile-form");
const evaluationForm = $("evaluation-form");
const ruleKind = $("rule-kind");
const candidate = evaluationForm.elements.profile;
const sections = [...document.querySelectorAll("[data-view]")];
const statuses = {queued: "等待执行", running: "执行中", succeeded: "执行完成", failed: "执行失败"};
const ruleNames = {skill: "预审 Skill", precheck_prompt: "预审 Prompt", expert_prompt: "专家核查 Prompt"};
const errorMessages = {
  evaluation_required: "请选择该候选版本的达标业务评测。",
  active_profile_changed: "线上版本已有更新，刷新后可重新确认发布。",
  credential_required: "请输入获准端点对应的 API Key。",
  credential_not_allowed: "此端点使用免鉴权配置。",
  provider_in_use: "此 Provider 仍被线上版本或可回滚版本引用。",
  provider_archived: "所选 Provider 已停用。",
  provider_name_exists: "Provider 名称已存在。",
  endpoint_not_allowed: "端点或模型已不在获准配置中。",
  secret_unavailable: "密文存储不可用，请检查服务端配置。",
  snapshot_forbidden: "所选参考快照不在账号授权范围。",
  reference_not_ready: "所选参考快照暂不可用。",
  invalid_skill: "Skill 缺少运行时要求的章节。",
  workbench_mode: "发布需要工作台启用 skill_openai 和 RQ。",
  studio_queue_required: "评测需要启用 RQ worker。",
  suite_changed: "验证集内容已更新，请重新评测。",
  suite_unavailable: "所选验证集已下线。",
  invalid_suite: "所选验证集未通过格式校验。",
  profile_not_ready: "Profile 版本所需的端点、凭据或参考快照不可用。",
};
let catalog;
let currentView = "providers";
let editingProvider;
let jobRows = [];
let jobsRequest = 0;
let pollTimer;

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function opts(control, rows, placeholder, selected = control.value) {
  const options = rows.map(([id, title]) => new Option(title, id));
  control.replaceChildren(new Option(placeholder, ""), ...options);
  control.value = options.some(option => option.value === selected) ? selected : "";
}

function notify(message, tone = "success") {
  feedback($("studio-feedback"), message, tone);
}

function showError(error) {
  const category = errorMessages[error?.code];
  notify(category ? category + (error.requestId ? "\n请求 ID：" + error.requestId : "") : errorText(error), "error");
}

async function action(button, work) {
  if (button.disabled) return;
  button.disabled = true;
  try {
    await work();
  } catch (error) {
    showError(error);
  } finally {
    button.disabled = false;
    syncButtons();
  }
}

function button(text, work, cls) {
  const el = node("button", text, cls);
  el.type = "button";
  el.addEventListener("click", () => action(el, work));
  return el;
}

const labelProfile = profile => profile?.name + " · v" + profile?.number;
const labelProvider = provider => provider?.name + " · v" + provider?.number + " · " + provider?.model;
const labelRule = rule => "v" + rule.number + " · " + new Date(rule.created_at).toLocaleDateString("zh-CN");
const busyJob = row => row.status === "queued" || row.status === "running";

function currentLabel(id) {
  const row = catalog.profiles.find(profile => profile.id === id);
  return row ? labelProfile(row) : "部署默认配置";
}

function syncButtons() {
  if (!catalog) return;
  const profileId = candidate.value;
  const evaluationSubmit = evaluationForm.querySelector('button[type="submit"]');
  evaluationSubmit.disabled = !catalog.queue_ready || !profileId || !evaluationForm.elements.suite_id.value;
  $("copy-profile").disabled = !profileId;
  $("export-profile").disabled = !profileId;
  $("publish-profile").disabled = !catalog.publish_ready || !profileId || !($("publish-evaluation").value)
    || profileId === catalog.state.active;
  $("rollback-profile").disabled = !catalog.publish_ready || !catalog.state.version;
  $("load-rule").disabled = !$("rule-version").value;
  $("restore-rule").disabled = !$("rule-version").value;
  $("compare-rules").disabled = !$("rule-version").value || !$("diff-version").value
    || $("rule-version").value === $("diff-version").value;
  providerForm.querySelector('button[type="submit"]').disabled = !providerForm.elements.model.value;
}

function providerEndpoint(preferredModel = providerForm.elements.model.value) {
  const fields = providerForm.elements;
  const ep = catalog.endpoints.find(row => row.id === fields.endpoint_id.value);
  fields.endpoint_url.value = ep?.url || "";
  opts(fields.model, (ep?.models || []).map(model => [model, model]), "选择模型", preferredModel || ep?.models[0]);
  const bearer = ep?.auth_mode === "bearer";
  $("provider-key-field").hidden = !bearer;
  fields.api_key.disabled = !bearer;
  const reuse = bearer && editingProvider?.endpoint_id === ep.id && editingProvider.has_key;
  fields.api_key.required = bearer && !reuse;
  $("key-hint").textContent = reuse ? "留空沿用上一版本的 API Key。" : "";
  syncButtons();
}

function editProvider(row) {
  editingProvider = row;
  const fields = providerForm.elements;
  providerForm.reset();
  $("provider-form-title").textContent = row ? "编辑 " + row.name : "新增 Provider";
  $("provider-reset").hidden = !row;
  if (row) {
    for (const name of ["name", "protocol", "endpoint_id", "temperature", "timeout"]) fields[name].value = row[name];
  }
  providerEndpoint(row?.model || "");
  if (row) fields.name.focus();
}

function renderProviders() {
  const entries = [];
  const seen = new Set();
  for (const row of catalog.providers) {
    if (seen.has(row.provider_id)) continue;
    seen.add(row.provider_id);
    const entry = node("article", undefined, "studio-entry");
    const info = node("div");
    info.append(node("h3", row.name), node("p", "v" + row.number + " · " + row.model + (row.archived ? " · 已停用" : ""), "small muted"));
    const probe = jobRows.find(job => job.kind === "probe" && job.provider_revision === row.id);
    if (probe) info.append(node("p", "连通性 · " + (probe.error_code || statuses[probe.status])
      + (probe.result.http_status ? " · HTTP " + probe.result.http_status : ""), "small"));
    entry.append(info);
    if (!row.archived) {
      const actions = node("div", undefined, "studio-actions");
      const test = button("测试连通", async () => {
        await post("/providers/" + row.id + "/probe");
        await refreshJobs();
        notify("连通性探针已提交。");
      });
      test.disabled = !catalog.queue_ready;
      actions.append(button("编辑", () => editProvider(row)), test, button("停用", async () => {
        if (!confirm("确定停用「" + row.name + "」？已绑定版本仍会保留。")) return;
        await api("/providers/" + row.provider_id, {method: "DELETE"});
        if (editingProvider?.provider_id === row.provider_id) editProvider();
        await refreshCatalog();
        notify("Provider 已停用。");
      }));
      entry.append(actions);
    }
    entries.push(entry);
  }
  $("provider-list").replaceChildren(...entries.length ? entries : [node("p", "暂无 Provider。", "muted")]);
}

function renderRuleChoices() {
  const rows = catalog.rules.filter(row => row.kind === ruleKind.value).map(row => [row.id, labelRule(row)]);
  opts($("rule-version"), rows, "选择历史版本");
  opts($("diff-version"), rows, "选择对比版本");
  syncButtons();
}

function renderProfileInputs() {
  const f = profileForm.elements;
  opts(f.provider_revision, catalog.providers.filter(row => !row.archived).map(row => [row.id, labelProvider(row)]), "选择 Provider 版本");
  opts(f.release_id, catalog.references.releases.map(id => [id, id]), "选择发布版");
  opts(f.history_generation, catalog.references.history_generations.map(id => [id, id]), "选择历史快照");
  for (const field of Object.keys(ruleNames)) {
    opts(f[field], catalog.rules.filter(row => row.kind === field).map(row => [row.id, labelRule(row)]), "选择规则版本");
  }
  const previous = new Set([...profileForm.querySelectorAll('input[name="tools"]:checked')].map(input => input.value));
  const existed = $("profile-tools").childElementCount > 0;
  $("profile-tools").replaceChildren(...catalog.tools.map(tool => {
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.name = "tools";
    input.value = tool.id;
    input.checked = !existed || previous.has(tool.id);
    label.append(input, document.createTextNode(tool.label));
    return label;
  }));
}

function selectedProfile() {
  return catalog.profiles.find(row => row.id === candidate.value);
}

function profileSummary() {
  const profile = selectedProfile();
  const provider = catalog.providers.find(row => row.id === profile?.provider_revision);
  $("profile-summary").textContent = profile
    ? (provider ? labelProvider(provider) + " · " : "") + "P23 " + profile.release_id + " · P15 " + profile.history_generation
    : "";
}

async function refreshCatalog() {
  catalog = await api("/state");
  const notices = [...catalog.unavailable];
  if (!catalog.queue_ready) notices.push("当前未启用 RQ，连通性探针和评测暂不可运行");
  $("config-notice").textContent = notices.join("。");
  $("config-notice").hidden = !notices.length;
  $("current-profile").textContent = currentLabel(catalog.state.active);
  $("previous-profile").textContent = catalog.state.version ? currentLabel(catalog.state.previous) : "—";
  opts(providerForm.elements.endpoint_id, catalog.endpoints.map(ep => [ep.id, ep.label]), "选择端点");
  providerEndpoint();
  renderProviders();
  renderRuleChoices();
  renderProfileInputs();
  opts(candidate, catalog.profiles.map(row => [row.id, labelProfile(row)]), "选择候选版本");
  opts(evaluationForm.elements.suite_id, catalog.suites.filter(row => row.available).map(row => [
    row.id, row.label + (row.synthetic ? " · 合成" : " · 业务"),
  ]), "选择验证集");
  profileSummary();
  syncButtons();
}

function showView() {
  const anchor = location.hash.slice(1);
  currentView = sections.find(section => section.dataset.view === anchor)?.dataset.view || "providers";
  for (const link of sections) {
    const active = link.dataset.view === currentView;
    $(link.dataset.view).hidden = !active;
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (catalog) void refreshJobs().catch(showError);
}

async function refreshJobs() {
  clearTimeout(pollTimer);
  const request = ++jobsRequest;
  if (currentView !== "providers" && currentView !== "release") return;
  const profile = currentView === "release" ? candidate.value : "";
  const result = await api("/jobs" + (profile ? "?profile=" + encodeURIComponent(profile) : ""));
  if (request !== jobsRequest) return;
  jobRows = result.jobs;
  if (currentView === "providers") renderProviders();
  else renderEvaluations();
  if (jobRows.some(busyJob)) {
    pollTimer = setTimeout(() => refreshJobs().catch(showError), 3000);
  }
}

function renderEvaluations() {
  const selected = candidate.value;
  const evaluations = jobRows.filter(row => row.kind === "evaluation" && (!selected || row.profile === selected));
  const qualified = evaluations.filter(row => selected && row.status === "succeeded" && row.result.qualified && row.result.gold_standard);
  opts($("publish-evaluation"), qualified.map(row => [row.id, row.suite_id + " · " + new Date(row.created_at).toLocaleString("zh-CN")]),
    "选择达标业务评测");
  $("publish-hint").textContent = !catalog.publish_ready ? "线上工作台需使用 skill_openai 和 RQ。"
    : selected && selected === catalog.state.active ? "该版本已在线上生效。"
    : "发布后，新任务使用此版本。在途任务沿用已绑定的版本。";
  $("evaluation-list").replaceChildren(...evaluations.length ? evaluations.map(row => {
    const profile = catalog.profiles.find(item => item.id === row.profile);
    const entry = node("article", undefined, "studio-entry");
    const content = node("div");
    content.append(node("h3", (profile ? labelProfile(profile) + " · " : "") + row.suite_id),
      node("p", statuses[row.status] + (row.error_code ? " · " + row.error_code : "")
        + (row.result.qualified ? " · 达标" : ""), "small muted"));
    entry.append(content, button("查看结果", async () => renderResult(await api("/jobs/" + row.id))));
    return entry;
  }) : [node("p", "暂无评测记录。", "muted")]);
  syncButtons();
}

const percent = value => value == null ? "—" : (value * 100).toFixed(1) + "%";
function renderResult(row) {
  const data = row.result;
  $("evaluation-detail").hidden = false;
  $("result-status").textContent = statuses[row.status] + (row.error_code ? " · " + row.error_code : "")
    + (row.status === "succeeded" ? " · " + (data.qualified ? "业务评测达标" : data.gold_standard ? "业务评测未达标" : "合成流程验证")
      + " · " + data.evaluated_rows + " 个案例 · " + data.error_count + " 个执行错误" : "");
  $("result-metrics").replaceChildren(...[
    ["预审准确率", percent(data.precheck_accuracy)], ["缺口命中率", percent(data.gap_hit_rate)],
    ["专家核查准确率", percent(data.expert_accuracy)], ["总耗时", data.elapsed_ms == null ? "—" : (data.elapsed_ms / 1000).toFixed(2) + " s"],
  ].map(([label, value]) => {
    const card = node("div", undefined, "studio-metric");
    card.append(node("dt", label), node("dd", value));
    return card;
  }));
  const bad = $("bad-cases");
  if (row.status !== "succeeded") {
    bad.replaceChildren();
    return;
  }
  const cases = node("ul", undefined, "studio-bad-list");
  const verdicts = values => Object.entries(values || {}).map(([field, value]) => field + " " + value).join(" / ");
  for (const item of data.bad_cases || []) {
    const entry = node("li");
    const facts = (item.missing_expected || []).join("、");
    const unexpected = (item.missing_unexpected || []).join("、");
    const evidence = item.stage === "expert"
      ? ["预期 " + verdicts(item.expected_verdicts), "实际 " + verdicts(item.actual_verdicts)]
      : item.reasons ? [] : ["HS 预期 " + (item.expected_hs ?? "拒判"), "实际 " + (item.actual_hs ?? "拒判")];
    entry.append(node("strong", (item.stage === "expert" ? "专家核查" : "预审") + " · " + item.id),
      node("p", [...(item.reasons || []), ...evidence, facts ? "未命中 " + facts : "",
        unexpected ? "多报 " + unexpected : "", item.elapsed_ms + " ms"].filter(Boolean).join(" · "), "small muted"));
    cases.append(entry);
  }
  bad.replaceChildren(node("h3", "Bad Case"), cases.children.length ? cases : node("p", "没有差异案例。", "small muted"));
}

function submit(form, work) {
  form.addEventListener("submit", event => {
    event.preventDefault();
    void action(form.querySelector('button[type="submit"]'), work);
  });
}

submit(providerForm, async () => {
  const body = Object.fromEntries(new FormData(providerForm));
  delete body.endpoint_url;
  body.temperature = Number(body.temperature);
  body.timeout = Number(body.timeout);
  if (!body.api_key) delete body.api_key;
  try {
    await api("/providers" + (editingProvider ? "/" + editingProvider.provider_id : ""), {
      method: editingProvider ? "PUT" : "POST", body,
    });
  } finally {
    providerForm.elements.api_key.value = "";
  }
  editProvider();
  await refreshCatalog();
  notify("Provider 版本已保存。");
});
providerForm.elements.endpoint_id.addEventListener("change", () => {
  providerForm.elements.api_key.value = "";
  providerEndpoint("");
});
providerForm.elements.model.addEventListener("change", syncButtons);
$("provider-reset").addEventListener("click", () => editProvider());

function putRule(content, source) {
  $("rule-content").value = content;
  $("rule-source").textContent = source;
}
ruleKind.addEventListener("change", () => {
  putRule("", "");
  $("diff-panel").hidden = true;
  renderRuleChoices();
});
for (const id of ["rule-version", "diff-version"]) $(id).addEventListener("change", syncButtons);

function wire(id, work) {
  $(id).addEventListener("click", () => action($(id), work));
}
wire("rule-default", async () => {
  const kind = ruleKind.value;
  const rules = await api("/rule-defaults");
  if (ruleKind.value === kind) putRule(rules[kind], "内置版本");
});
wire("load-rule", async () => {
  const row = await api("/rules/" + $("rule-version").value);
  if (ruleKind.value === row.kind) putRule(row.content, "基于 v" + row.number);
});
wire("restore-rule", async () => {
  const row = await post("/rules/" + $("rule-version").value + "/restore");
  await refreshCatalog();
  if (ruleKind.value === row.kind) $("rule-version").value = row.id;
  notify("历史规则已恢复为 v" + row.number + "。");
});
wire("compare-rules", async () => {
  const {diff} = await api("/rules/" + $("rule-version").value + "/diff/" + $("diff-version").value);
  const panel = $("diff-panel");
  $("rule-diff").replaceChildren(...diff ? diff.split("\n").map(line =>
    node("span", line || " ", line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : "")) : [node("span", "正文相同。")]);
  panel.hidden = false;
  panel.open = true;
});
submit($("rule-form"), async () => {
  const row = await post("/rules", {kind: ruleKind.value, content: $("rule-content").value});
  await refreshCatalog();
  if (ruleKind.value === row.kind) {
    $("rule-version").value = row.id;
    $("rule-source").textContent = "已保存 v" + row.number;
  }
  notify("规则版本 v" + row.number + " 已保存。");
});

submit(profileForm, async () => {
  const form = new FormData(profileForm);
  const payload = Object.fromEntries(form);
  payload.enabled_tools = form.getAll("tools");
  delete payload.tools;
  const row = await post("/profiles", payload);
  await refreshCatalog();
  candidate.value = row.id;
  profileSummary();
  location.hash = "release";
  notify("候选 " + labelProfile(row) + " 已保存。");
});
wire("copy-profile", () => {
  const row = selectedProfile();
  const fields = profileForm.elements;
  for (const key of ["name", "provider_revision", "release_id", "skill", "precheck_prompt", "expert_prompt"]) fields[key].value = row[key];
  fields.history_generation.value = row.history_generation;
  for (const input of profileForm.querySelectorAll('input[name="tools"]')) input.checked = row.enabled_tools.includes(input.value);
  location.hash = "profiles";
});
wire("export-profile", async () => {
  const id = candidate.value;
  const data = await post("/profiles/" + id + "/export");
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: "application/json"}));
  const link = node("a");
  link.href = url;
  link.download = "engine-profile-" + id + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
candidate.addEventListener("change", () => {
  $("evaluation-detail").hidden = true;
  opts($("publish-evaluation"), [], "选择达标业务评测");
  profileSummary();
  syncButtons();
  void refreshJobs().catch(showError);
});
$("publish-evaluation").addEventListener("change", syncButtons);
evaluationForm.elements.suite_id.addEventListener("change", syncButtons);
submit(evaluationForm, async () => {
  await post("/profiles/" + candidate.value + "/evaluations", {suite_id: evaluationForm.elements.suite_id.value});
  await refreshJobs();
  notify("评测已提交。");
});
wire("refresh-jobs", async () => {
  await refreshCatalog();
  await refreshJobs();
});
wire("publish-profile", async () => {
  const result = await post("/profiles/" + candidate.value + "/publish", {
    evaluation_id: $("publish-evaluation").value, expected_version: catalog.state.version,
  });
  await refreshCatalog();
  await refreshJobs();
  notify(currentLabel(result.active) + " 已生效。");
});
wire("rollback-profile", async () => {
  const result = await post("/rollback", {expected_version: catalog.state.version});
  await refreshCatalog();
  await refreshJobs();
  notify("已回滚到 " + currentLabel(result.active) + "。");
});

window.addEventListener("hashchange", showView);
try {
  await refreshCatalog();
  $("studio-views").hidden = false;
  showView();
} catch (error) {
  showError(error);
}
