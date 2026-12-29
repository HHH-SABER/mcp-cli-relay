import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

type TabId = "overview" | "stats" | "routing" | "health";

interface PoolInfo {
  remaining: number;
  calibrated_remaining?: number;
  low_threshold?: number;
  critical_threshold?: number;
  spent_since_calibration?: number;
  calls_count_since_calibration?: number;
  sessions_count_since_calibration?: number;
  calibrated_at?: string;
  last_deduct_source?: string;
  note?: string;
  status: string;
  status_label?: string;
  temporarily_exhausted?: boolean;
  exhausted_until?: string | null;
  exhausted_reason?: string;
  learned_rates?: {
    credits_per_minute?: number;
    credits_per_1k_tokens?: number;
    sample_count?: number;
  };
  calibration_history?: Array<{
    at: string;
    expected_remaining?: number | null;
    actual_remaining: number;
    drift?: number | null;
    spent_recorded?: number;
    note?: string;
  }>;
}

interface DashboardRecord {
  event_id?: string;
  session_id?: string;
  timestamp?: string;
  tool?: string;
  engine?: string;
  pool?: string;
  tier?: string;
  ok?: boolean;
  duration_ms?: number;
  fallback_count?: number;
  reason?: string;
  model?: string;
  workspace?: string;
  task_summary?: string;
  changed_files?: string[];
  deducted_credits?: number;
  deduct_source?: string;
  is_relay_attempt?: boolean;
  usage?: {
    input_tokens?: number | null;
    output_tokens?: number | null;
    reported_credits?: number | null;
    estimated_credits?: number | null;
    tool_calls_count?: number | null;
  };
}

interface DiscoveredCli {
  id: string;
  label: string;
  kind: "builtin" | "preset" | "custom";
  executables: string[];
  args: string[];
  model: string;
  timeout_sec: number;
  available: boolean;
  path?: string | null;
  in_relay_chain: boolean;
  is_scan_engine: boolean;
  configured: boolean;
}

interface LocalLlmModelDetail {
  id: string;
  context_length?: number | null;
  description?: string;
  loaded?: boolean | null;
}

interface LocalLlmProbeResult {
  available: boolean;
  base_url?: string;
  endpoint?: string;
  configured_model?: string;
  configured_scan_model?: string;
  models?: string[];
  model_details?: LocalLlmModelDetail[];
  available_models_count?: number;
  configured_model_available?: boolean | null;
  error?: string;
}

interface DashboardState {
  version: string;
  initial_tab?: string;
  paused?: boolean;
  active_jobs?: Array<{
    job_id?: string;
    status?: string;
    tool?: string;
    engine_hint?: string;
    task_summary?: string;
  }>;
  reconcile_info?: { reconciled_events?: number; by_pool?: Record<string, number> };
  quota: {
    quota_path: string;
    pools: Record<string, PoolInfo>;
  };
  cross_session: {
    sessions_count: number;
    total_calls: number;
    total_deducted_credits: number;
    pools: Record<string, { calls: number; failed_calls: number; deducted_credits: number; sessions_count: number }>;
  };
  stats: {
    total_calls: number;
    success_calls: number;
    total_tokens: number;
    total_deducted_credits: number;
    total_changed_files: number;
    sessions_count: number;
    by_session?: Record<string, { calls: number; ok_calls: number; deducted_credits: number }>;
  };
  records: DashboardRecord[];
  discovered_clis?: DiscoveredCli[];
  config: {
    config_source: string;
    user_config_path: string;
    scan_engine: string;
    relay_chain: string[];
    doubao_model: string;
    doubao_scan_effort: string;
    doubao_code_model: string;
    doubao_code_effort: string;
    workbuddy_model: string;
    workbuddy_permission_mode: string;
    qoder_model: string;
    gemini_fallback_model: string;
    local_llm_base_url?: string;
    local_llm_model?: string;
    local_llm_scan_model?: string;
    local_llm_timeout_sec?: number;
    local_llm_api_key_configured?: boolean;
    custom_engines: string[];
    paused?: boolean;
    relay_enabled: boolean;
    auto_hook_enabled: boolean;
  };
}

const POOL_TITLES: Record<string, string> = {
  doubao: "豆包 Doubao",
  doubao_code: "豆包编码 Doubao Code",
  workbuddy: "WorkBuddy (CodeBuddy)",
  qoder: "Qoder",
  local_llm: "本地模型 Local LLM",
  gemini_api: "Gemini API 兜底",
};

const app = new App({ name: "mcp-cli-relay", version: "0.8.0" }, {});

let state: DashboardState | null = null;
let healthData: Record<string, unknown> | null = null;
let activeTab: TabId = "overview";
let busy = false;
let toastMsg: { text: string; isError: boolean } | null = null;
let expandedForm: { pool: string; mode: "calibrate" | "deduct" } | null = null;
let statsFilterPool = "all";
let statsSearch = "";
let statsRange: "calibration" | "60m" | "all" = "calibration";
let draftConfig: DashboardState["config"] | null = null;
let showAddCliForm = false;
let showAddPoolForm = false;
let localLlmProbe: LocalLlmProbeResult | null = null;
let localLlmKeyDraft = "";

function esc(raw: unknown): string {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtNum(val: unknown, digits = 2): string {
  const n = Number(val);
  if (!Number.isFinite(n)) return "—";
  return Number.isInteger(n) ? String(n) : n.toFixed(digits).replace(/\.?0+$/, "");
}

function fmtTime(iso: string | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function showToast(text: string, isError = false): void {
  toastMsg = { text, isError };
  render();
}

function extractPayload(result: unknown): Record<string, unknown> | null {
  if (!result || typeof result !== "object") return null;
  const r = result as { structuredContent?: Record<string, unknown>; content?: Array<{ text?: string }> };
  if (r.structuredContent && typeof r.structuredContent === "object") {
    return r.structuredContent;
  }
  const txt = r.content?.[0]?.text;
  if (typeof txt === "string" && txt.trim().startsWith("{")) {
    try {
      return JSON.parse(txt) as Record<string, unknown>;
    } catch {
      return null;
    }
  }
  return null;
}

function applyState(next: DashboardState): void {
  state = next;
  draftConfig = {
    ...next.config,
    relay_chain: [...next.config.relay_chain],
    custom_engines: [...next.config.custom_engines],
  };
  if (next.initial_tab && ["overview", "stats", "routing", "health"].includes(next.initial_tab)) {
    activeTab = next.initial_tab as TabId;
  }
}

function applyRelayModeState(next: DashboardState): void {
  state = next;
  if (draftConfig) {
    // 仅同步接力开关字段，避免覆写用户尚未保存的其他草稿编辑
    draftConfig.relay_enabled = next.config.relay_enabled;
    draftConfig.auto_hook_enabled = next.config.auto_hook_enabled;
  } else {
    applyState(next);
  }
}

async function refreshState(): Promise<void> {
  if (busy) return;
  busy = true;
  render();
  try {
    const args: Record<string, unknown> = { limit: 100 };
    if (statsRange === "calibration") {
      args.since_calibration = true;
      args.since_minutes = 0;
    } else if (statsRange === "60m") {
      args.since_calibration = false;
      args.since_minutes = 60;
    } else {
      args.since_calibration = false;
      args.since_minutes = 0;
    }
    const res = await app.callServerTool({ name: "app_get_dashboard_state", arguments: args });
    const payload = extractPayload(res) as unknown as DashboardState | null;
    if (payload?.quota) {
      applyState(payload);
    }
  } catch (err) {
    showToast(`刷新失败: ${err instanceof Error ? err.message : String(err)}`, true);
  } finally {
    busy = false;
    render();
  }
}

async function runHealthCheck(deep: boolean): Promise<void> {
  if (busy) return;
  busy = true;
  render();
  try {
    const res = await app.callServerTool({ name: "app_run_health_check", arguments: { deep } });
    const payload = extractPayload(res);
    if (payload?.health && typeof payload.health === "object") {
      healthData = payload.health as Record<string, unknown>;
      showToast(deep ? "深度 CLI 体检完成" : "快速 CLI 探测完成");
    }
  } catch (err) {
    showToast(`体检失败: ${err instanceof Error ? err.message : String(err)}`, true);
  } finally {
    busy = false;
    render();
  }
}

function statusPillClass(status: string): string {
  if (status === "healthy") return "ok";
  if (status === "low") return "low";
  if (status === "critical" || status === "exhausted") return "critical";
  return "";
}

function renderOverview(): string {
  if (!state) return "";
  const pools = Object.entries(state.quota.pools || {});
  const cross = state.cross_session;
  const st = state.stats || { sessions_count: 0, total_calls: 0, total_deducted_credits: 0 };

  const crossBanner = pools.length
    ? `
    <div class="banner">
      <strong>跨会话累计（自上次校准以来）</strong>：覆盖
      <span class="num"><strong>${cross.sessions_count}</strong></span> 个会话 ·
      共 <span class="num"><strong>${cross.total_calls}</strong></span> 次调用 ·
      累计入账记扣 <span class="num"><strong>${fmtNum(cross.total_deducted_credits)}</strong></span>
    </div>
  `
    : `
    <div class="banner">
      <strong>尚未校准账户池</strong>：当前已记录
      <span class="num"><strong>${st.sessions_count || 0}</strong></span> 个会话 ·
      共 <span class="num"><strong>${st.total_calls || 0}</strong></span> 次外部调用 ·
      累计记扣 <span class="num"><strong>${fmtNum(st.total_deducted_credits || 0)}</strong></span>
      <span class="muted">（可点上方「跨会话战报」查看明细，或在下方直接登记余额）</span>
    </div>
  `;

  const knownPools = ["doubao", "workbuddy", "qoder", "gemini_api", ...(state.config?.custom_engines || [])].filter(
    (v, idx, arr) => arr.indexOf(v) === idx
  );
  const addPoolBar = `
    <div style="display:flex;justify-content:flex-end;margin-bottom:10px;">
      <button class="btn sm ${showAddPoolForm ? "" : "primary"}" type="button" data-action="toggle-add-pool">${showAddPoolForm ? "收起添加表单" : "+ 添加 / 校准账户池"}</button>
    </div>
    ${
      showAddPoolForm
        ? `
      <div class="card" style="margin-bottom:12px;">
        <div class="card-head" style="margin-bottom:6px;">
          <span class="pool-name">手动登记 / 校准账户池</span>
        </div>
        <form class="inline-form" data-form="add-pool" style="margin-top:0;padding-top:8px;">
          <div class="form-row">
            <div class="field">
              <label>账户池 ID（可选或手填）</label>
              <input name="engine" list="known-pools-list" placeholder="如 doubao / workbuddy / qoder / gemini_api" required />
              <datalist id="known-pools-list">
                ${knownPools.map((k) => `<option value="${esc(k)}">${esc(POOL_TITLES[k] || k)}</option>`).join("")}
              </datalist>
            </div>
            <div class="field">
              <label>当前真实余量</label>
              <input name="remaining" type="number" step="0.01" min="0" placeholder="例如 500" required />
            </div>
          </div>
          <div class="form-row">
            <div class="field">
              <label>偏低阈值（可选）</label>
              <input name="low_threshold" type="number" step="1" min="0" placeholder="留空使用默认" />
            </div>
            <div class="field">
              <label>告急阈值（可选）</label>
              <input name="critical_threshold" type="number" step="1" min="0" placeholder="留空使用默认" />
            </div>
          </div>
          <div class="field">
            <label>备注（可选）</label>
            <input name="note" type="text" placeholder="如：官网手动核对" />
          </div>
          <div class="card-actions">
            <button class="btn primary sm" type="submit" ${busy ? "disabled" : ""}>确认登记 / 校准</button>
            <button class="btn sm" type="button" data-action="toggle-add-pool">取消</button>
          </div>
        </form>
      </div>`
        : ""
    }
  `;

  const cardsHtml = pools.length
    ? pools
        .map(([poolKey, info]) => {
          const base = Number(info.calibrated_remaining || 0) || Math.max(Number(info.remaining) + Number(info.spent_since_calibration || 0), 1);
          const pct = Math.max(0, Math.min(100, Math.round((Number(info.remaining) / base) * 100)));
          const stClass = statusPillClass(info.status);
          const isCalOpen = expandedForm?.pool === poolKey && expandedForm.mode === "calibrate";
          const isDedOpen = expandedForm?.pool === poolKey && expandedForm.mode === "deduct";
          const rate = info.learned_rates;
          const rateText =
            rate && (rate.credits_per_minute || rate.credits_per_1k_tokens)
              ? `学习费率: ${rate.credits_per_minute ? `${fmtNum(rate.credits_per_minute, 2)}/分` : ""}${rate.credits_per_minute && rate.credits_per_1k_tokens ? " · " : ""}${rate.credits_per_1k_tokens ? `${fmtNum(rate.credits_per_1k_tokens, 3)}/1K tok` : ""}`
              : "";

          return `
            <div class="card" data-pool="${esc(poolKey)}">
              <div class="card-head">
                <span class="pool-name">${esc(POOL_TITLES[poolKey] || poolKey)}</span>
                <span class="pill ${stClass}">${esc(info.status_label || info.status)}</span>
              </div>
              <div class="balance-row">
                <span class="balance-val num">${fmtNum(info.remaining)}</span>
                <span class="muted num">基准 ${fmtNum(base)} · ${pct}%</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill ${stClass}" style="width: ${pct}%"></div>
              </div>
              <div class="meta-line num">
                本轮已扣: <strong>${fmtNum(info.spent_since_calibration || 0)}</strong> ·
                ${info.calls_count_since_calibration || 0} 次 / ${info.sessions_count_since_calibration || 0} 会话
              </div>
              <div class="meta-line">警戒阈值: 偏低 ≤ ${fmtNum(info.low_threshold)} / 告急 ≤ ${fmtNum(info.critical_threshold)}</div>
              ${rateText ? `<div class="meta-line">${esc(rateText)}</div>` : ""}
              ${info.note ? `<div class="meta-line">${esc(info.note)}</div>` : ""}
              ${
                info.status === "exhausted" && info.remaining > 0
                  ? `<div class="meta-line" style="color:var(--bad);">临时熔断${info.exhausted_until ? `（自动恢复：${esc(fmtTime(info.exhausted_until))}）` : ""}</div>`
                  : ""
              }
              <div class="card-actions">
                ${
                  info.status === "exhausted" && info.remaining > 0
                    ? `<button class="btn primary sm" data-action="unlock-pool" data-pool="${esc(poolKey)}" ${busy ? "disabled" : ""}>解除熔断</button>`
                    : ""
                }
                <button class="btn sm" data-action="toggle-form" data-pool="${esc(poolKey)}" data-mode="calibrate">校准余量</button>
                <button class="btn sm" data-action="toggle-form" data-pool="${esc(poolKey)}" data-mode="deduct">补记外部消耗</button>
              </div>
              ${
                isCalOpen
                  ? `
                <form class="inline-form" data-form="calibrate" data-pool="${esc(poolKey)}">
                  <div class="form-row">
                    <input name="remaining" type="number" step="0.01" min="0" value="${esc(info.remaining)}" placeholder="当前真实余量" required />
                    <input name="note" type="text" placeholder="校准备注（可选）" />
                  </div>
                  <div class="form-row">
                    <input name="low_threshold" type="number" step="1" min="0" value="${esc(info.low_threshold ?? "")}" placeholder="偏低阈值" />
                    <input name="critical_threshold" type="number" step="1" min="0" value="${esc(info.critical_threshold ?? "")}" placeholder="告急阈值" />
                  </div>
                  <div class="card-actions">
                    <button class="btn primary sm" type="submit" ${busy ? "disabled" : ""}>确认校准</button>
                    <button class="btn sm" type="button" data-action="close-form">取消</button>
                  </div>
                </form>`
                  : ""
              }
              ${
                isDedOpen
                  ? `
                <form class="inline-form" data-form="deduct" data-pool="${esc(poolKey)}">
                  <div class="form-row">
                    <input name="amount" type="number" step="0.01" min="0.01" placeholder="扣减积分数" required />
                    <input name="note" type="text" placeholder="如：桌面端会话" />
                  </div>
                  <div class="card-actions">
                    <button class="btn primary sm" type="submit" ${busy ? "disabled" : ""}>确认补记</button>
                    <button class="btn sm" type="button" data-action="close-form">取消</button>
                  </div>
                </form>`
                  : ""
              }
            </div>
          `;
        })
        .join("")
    : ["doubao", "workbuddy", "qoder", "gemini_api"]
        .map(
          (pk) => `
            <div class="card">
              <div class="card-head">
                <span class="pool-name">${esc(POOL_TITLES[pk] || pk)}</span>
                <span class="pill">待登记</span>
              </div>
              <div class="meta-line">填入当前真实剩余积分后即可开启余量预警与智能调度</div>
              <form class="inline-form" data-form="calibrate" data-pool="${esc(pk)}" style="margin-top:8px;padding-top:8px;">
                <div class="form-row">
                  <input name="remaining" type="number" step="0.01" min="0" placeholder="当前真实余额" required />
                  <input name="note" type="text" placeholder="备注（可选）" />
                </div>
                <div class="card-actions">
                  <button class="btn primary sm" type="submit" ${busy ? "disabled" : ""}>登记并校准</button>
                </div>
              </form>
            </div>`
        )
        .join("");

  const historyRows: Array<{ pool: string; at: string; expected?: number | null; actual: number; drift?: number | null; note?: string }> = [];
  for (const [poolKey, info] of pools) {
    for (const h of info.calibration_history || []) {
      historyRows.push({
        pool: poolKey,
        at: h.at,
        expected: h.expected_remaining,
        actual: h.actual_remaining,
        drift: h.drift,
        note: h.note,
      });
    }
  }
  historyRows.sort((a, b) => String(b.at).localeCompare(String(a.at)));

  const historyHtml = historyRows.length
    ? `
      <div class="section-title">最近校准与偏差记录</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>校准时间</th><th>账户池</th><th>账本预期</th><th>实盘校准</th><th>偏差</th><th>备注</th></tr></thead>
          <tbody>
            ${historyRows
              .slice(0, 8)
              .map(
                (r) => `
              <tr>
                <td class="num muted">${esc(fmtTime(r.at))}</td>
                <td><strong>${esc(r.pool)}</strong></td>
                <td class="num">${r.expected == null ? "—" : fmtNum(r.expected)}</td>
                <td class="num"><strong>${fmtNum(r.actual)}</strong></td>
                <td class="num">${r.drift == null ? "—" : (r.drift > 0 ? `+${fmtNum(r.drift)}` : fmtNum(r.drift))}</td>
                <td class="muted">${esc(r.note || "—")}</td>
              </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>`
    : "";

  return `${crossBanner}${addPoolBar}<div class="pool-grid">${cardsHtml}</div>${historyHtml}`;
}

function formatRecordCreditBadge(rec: DashboardRecord): string {
  const src = rec.deduct_source || "";
  const deducted = Number(rec.deducted_credits || 0);
  const rep = rec.usage?.reported_credits;
  const est = rec.usage?.estimated_credits;

  const tags: string[] = [];
  if (rep != null) tags.push(`<span class="pill ok num">官方 ${fmtNum(rep)}</span>`);
  else if (src === "timeout_estimated" && deducted > 0) tags.push(`<span class="pill warn num">超时估扣 ${fmtNum(deducted)}</span>`);
  else if (src === "token_estimated" && deducted > 0) tags.push(`<span class="pill warn num">Token估扣 ${fmtNum(deducted)}</span>`);
  else if (src === "manual" && deducted > 0) tags.push(`<span class="pill accent num">手动补记 ${fmtNum(deducted)}</span>`);
  else if (deducted > 0) tags.push(`<span class="pill num">记扣 ${fmtNum(deducted)}</span>`);

  if (rep == null && est != null && deducted === 0) {
    tags.push(`<span class="pill num">参考 ${fmtNum(est)}x</span>`);
  }
  const inTok = rec.usage?.input_tokens;
  const outTok = rec.usage?.output_tokens;
  if (inTok != null || outTok != null) {
    tags.push(`<span class="muted mono">${inTok || 0}/${outTok || 0} tok</span>`);
  }
  return tags.join(" ") || `<span class="muted">—</span>`;
}

function renderStats(): string {
  if (!state) return "";
  const s = state.stats;
  const allRecords = state.records || [];
  const q = statsSearch.trim().toLowerCase();
  const filtered = allRecords.filter((rec) => {
    const pool = rec.pool || (rec.engine === "doubao_code" ? "doubao" : rec.engine || "");
    if (statsFilterPool !== "all" && pool !== statsFilterPool) return false;
    if (!q) return true;
    const hay = `${rec.task_summary || ""} ${rec.engine || ""} ${rec.model || ""} ${rec.workspace || ""} ${rec.session_id || ""}`.toLowerCase();
    return hay.includes(q);
  });

  const kpis = `
    <div class="kpi-grid">
      <div class="kpi-card"><div class="kpi-label">覆盖会话</div><div class="kpi-value num">${s.sessions_count || 0}</div></div>
      <div class="kpi-card"><div class="kpi-label">总调用次数</div><div class="kpi-value num">${s.total_calls || 0}</div></div>
      <div class="kpi-card"><div class="kpi-label">入账记扣</div><div class="kpi-value num">${fmtNum(s.total_deducted_credits || 0)}</div></div>
      <div class="kpi-card"><div class="kpi-label">总 Tokens</div><div class="kpi-value num">${(s.total_tokens || 0).toLocaleString()}</div></div>
      <div class="kpi-card"><div class="kpi-label">改动文件次</div><div class="kpi-value num">${s.total_changed_files || 0}</div></div>
    </div>
  `;

  const sessions = Object.entries(s.by_session || {});
  const sessionChips = sessions.length
    ? `<div class="banner" style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
        <strong>按会话汇总：</strong>
        ${sessions
          .map(
            ([sid, info]) =>
              `<span class="pill mono">${esc(sid.slice(0, 12))} · ${info.calls}次 / 扣${fmtNum(info.deducted_credits)}</span>`
          )
          .join("")}
      </div>`
    : "";

  const rowsHtml = filtered.length
    ? filtered
        .map((rec) => {
          const okMark = rec.ok ? `<span class="pill ok">✓</span>` : `<span class="pill bad">✗</span>`;
          const dur = rec.duration_ms ? `${(rec.duration_ms / 1000).toFixed(1)}s` : "0s";
          const changed = rec.changed_files?.length ? ` · 改${rec.changed_files.length}文件` : "";
          const fb = rec.fallback_count ? ` (降级${rec.fallback_count})` : "";
          return `
            <tr>
              <td class="num muted" style="white-space:nowrap">${esc(fmtTime(rec.timestamp))}</td>
              <td class="mono">${esc((rec.session_id || "legacy").slice(0, 10))}</td>
              <td>${okMark} <strong>${esc(rec.engine)}</strong>${rec.model ? `<div class="mono muted">${esc(rec.model)}</div>` : ""}${fb ? `<div class="muted">${esc(fb)}</div>` : ""}</td>
              <td>${esc(rec.task_summary || "—")}${changed ? `<span class="muted">${esc(changed)}</span>` : ""}${rec.workspace ? `<div class="mono muted">${esc(rec.workspace)}</div>` : ""}</td>
              <td class="num" style="white-space:nowrap">${dur}</td>
              <td>${formatRecordCreditBadge(rec)}</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="6" class="muted" style="text-align:center;padding:20px;">当前筛选条件下暂无调用记录。</td></tr>`;

  return `
    ${kpis}
    <div class="toolbar">
      <select data-filter="range">
        <option value="calibration" ${statsRange === "calibration" ? "selected" : ""}>自上次校准以来</option>
        <option value="60m" ${statsRange === "60m" ? "selected" : ""}>最近 60 分钟</option>
        <option value="all" ${statsRange === "all" ? "selected" : ""}>最近 100 条全部</option>
      </select>
      <select data-filter="pool">
        <option value="all" ${statsFilterPool === "all" ? "selected" : ""}>全部引擎池</option>
        <option value="doubao" ${statsFilterPool === "doubao" ? "selected" : ""}>doubao</option>
        <option value="workbuddy" ${statsFilterPool === "workbuddy" ? "selected" : ""}>workbuddy</option>
        <option value="qoder" ${statsFilterPool === "qoder" ? "selected" : ""}>qoder</option>
        <option value="local_llm" ${statsFilterPool === "local_llm" ? "selected" : ""}>local_llm</option>
        <option value="gemini_api" ${statsFilterPool === "gemini_api" ? "selected" : ""}>gemini_api</option>
      </select>
      <input type="search" data-filter="search" value="${esc(statsSearch)}" placeholder="搜索任务关键词 / 工作区 / 模型…" />
      <button class="btn" data-action="reconcile" ${busy ? "disabled" : ""}>立即跨会话对账</button>
    </div>
    ${sessionChips}
    <div class="table-wrap">
      <table>
        <thead><tr><th>时间</th><th>会话</th><th>引擎 / 模型</th><th>任务与工作区</th><th>耗时</th><th>用量与记扣</th></tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
  `;
}

function renderRouting(): string {
  if (!state || !draftConfig) return "";
  const cfg = draftConfig;
  const scanOptions = ["doubao", "local_llm", ...cfg.custom_engines.filter((e) => e !== "doubao" && e !== "local_llm")];
  if (!scanOptions.includes(cfg.scan_engine)) scanOptions.push(cfg.scan_engine);

  const allAddableEngines = ["doubao_code", "workbuddy", "qoder", "local_llm", "gemini_api", ...cfg.custom_engines];
  const notInChain = allAddableEngines.filter((e, idx, arr) => arr.indexOf(e) === idx && !cfg.relay_chain.includes(e));
  const discovered = state.discovered_clis || [];

  const kindLabel = (kind: DiscoveredCli["kind"]): string => {
    if (kind === "builtin") return `<span class="pill accent">内置</span>`;
    if (kind === "custom") return `<span class="pill ok">自定义</span>`;
    return `<span class="pill">预设</span>`;
  };

  return `
    <div class="banner">
      <div><strong>当前生效配置来源</strong>：<span class="mono">${esc(cfg.config_source)}</span></div>
      <div class="muted" style="margin-top:4px;">全局用户配置文件：<span class="mono">${esc(cfg.user_config_path)}</span>（环境变量仍拥有最高优先级）</div>
    </div>

    <div class="card" style="margin-bottom:12px;">
      <div class="section-title" style="margin-top:0;">功能开关（点击即刻保存生效）</div>
      <div class="switch-row">
        <div class="switch-info">
          <div class="switch-title">多模型接力总开关 (relay_enabled)</div>
          <div class="switch-desc">关闭后彻底暂停多模型自动路由与外部 CLI 调度（仅保留控制台、查余额与开关本身）</div>
        </div>
        <button type="button" role="switch" aria-checked="${state.config.relay_enabled ? "true" : "false"}" class="toggle-switch ${state.config.relay_enabled ? "on" : ""}" data-action="switch-relay" ${busy ? "disabled" : ""}><span class="toggle-knob"></span></button>
      </div>
      <div class="switch-row">
        <div class="switch-info">
          <div class="switch-title">首轮自动协作提醒 (auto_hook_enabled)</div>
          <div class="switch-desc">控制 PreInvocation Hook 是否在新对话首轮自动注入余量与路由规则提醒；可单独关闭，保留手动点名调用外部 CLI</div>
          ${
            !state.config.relay_enabled
              ? `<div class="muted" style="font-size:11px;margin-top:2px;">提示：总开关关闭期间，自动提醒同样不会触发。</div>`
              : ""
          }
        </div>
        <button type="button" role="switch" aria-checked="${state.config.auto_hook_enabled ? "true" : "false"}" class="toggle-switch ${state.config.auto_hook_enabled ? "on" : ""}" data-action="switch-auto-hook" ${busy ? "disabled" : ""}><span class="toggle-knob"></span></button>
      </div>
    </div>

    <div class="card" style="margin-bottom:12px;">
      <div class="field" style="max-width:320px;margin-bottom:12px;">
        <label>只读扫描引擎 (scan_engine)</label>
        <select data-cfg="scan_engine">
          ${scanOptions.map((opt) => `<option value="${esc(opt)}" ${cfg.scan_engine === opt ? "selected" : ""}>${esc(opt)}</option>`).join("")}
        </select>
      </div>

      <div class="section-title" style="margin-top:4px;">默认接力链顺位 (relay_chain)</div>
      <div class="chain-list">
        ${cfg.relay_chain
          .map(
            (eng, idx) => `
          <div class="chain-item">
            <div><span class="pill accent">Tier ${idx + 1}</span> <strong style="margin-left:6px;">${esc(POOL_TITLES[eng] || eng)}</strong> <span class="mono muted">(${esc(eng)})</span></div>
            <div style="display:flex;gap:4px;">
              <button class="btn sm" data-action="move-chain" data-idx="${idx}" data-dir="-1" ${idx === 0 ? "disabled" : ""}>↑ 上移</button>
              <button class="btn sm" data-action="move-chain" data-idx="${idx}" data-dir="1" ${idx === cfg.relay_chain.length - 1 ? "disabled" : ""}>↓ 下移</button>
              <button class="btn sm" data-action="remove-chain" data-idx="${idx}" ${cfg.relay_chain.length <= 1 ? "disabled" : ""}>× 移出</button>
            </div>
          </div>`
          )
          .join("")}
      </div>

      ${
        notInChain.length
          ? `<div class="toolbar" style="margin-bottom:14px;">
              <select id="add-chain-select">
                ${notInChain.map((e) => `<option value="${esc(e)}">${esc(POOL_TITLES[e] || e)} (${esc(e)})</option>`).join("")}
              </select>
              <button class="btn sm" type="button" data-action="add-to-chain">+ 加入接力链</button>
            </div>`
          : ""
      }

      <div class="config-grid">
        <div class="field">
          <label>豆包扫描模型 (doubao_model)</label>
          <input data-cfg="doubao_model" value="${esc(cfg.doubao_model)}" />
        </div>
        <div class="field">
          <label>豆包编码思考强度 (doubao_code_effort)</label>
          <select data-cfg="doubao_code_effort">
            ${["low", "medium", "high", "max"].map((v) => `<option value="${v}" ${cfg.doubao_code_effort === v ? "selected" : ""}>${v}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label>WorkBuddy 模型 (workbuddy_model)</label>
          <input data-cfg="workbuddy_model" value="${esc(cfg.workbuddy_model)}" />
        </div>
        <div class="field">
          <label>Qoder 模型 (qoder_model)</label>
          <input data-cfg="qoder_model" value="${esc(cfg.qoder_model)}" />
        </div>
        <div class="field">
          <label>Gemini API 兜底模型 (gemini_fallback_model)</label>
          <input data-cfg="gemini_fallback_model" value="${esc(cfg.gemini_fallback_model)}" />
        </div>
      </div>

      <div class="card-actions">
        <button class="btn primary" data-action="save-config" ${busy ? "disabled" : ""}>保存到全局配置</button>
      </div>
    </div>

    <div class="card" style="margin-bottom:12px;">
      <div class="card-head" style="margin-bottom:10px;">
        <div>
          <span class="pool-name">本地模型接入 (OpenAI 兼容接口)</span>
          <div class="muted">支持 Ollama、LM Studio、llama.cpp、vLLM 或本地网关（零 API 积分消耗，可作扫描引擎或接力节点）</div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          ${!cfg.relay_chain.includes("local_llm") ? `<button class="btn sm" type="button" data-action="quick-add-chain" data-id="local_llm">+ 加入接力链</button>` : ""}
          <button class="btn sm primary" type="button" data-action="probe-local-llm" ${busy ? "disabled" : ""}>探测本地模型</button>
        </div>
      </div>

      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;align-items:center;">
        <span class="muted">一键预设地址：</span>
        <button class="btn sm" type="button" data-action="local-preset" data-url="http://127.0.0.1:11434/v1">Ollama (11434)</button>
        <button class="btn sm" type="button" data-action="local-preset" data-url="http://127.0.0.1:1234/v1">LM Studio (1234)</button>
        <button class="btn sm" type="button" data-action="local-preset" data-url="http://127.0.0.1:8080/v1">llama.cpp (8080)</button>
        <button class="btn sm" type="button" data-action="local-preset" data-url="http://127.0.0.1:8000/v1">vLLM (8000)</button>
        <button class="btn sm" type="button" data-action="local-preset" data-url="http://127.0.0.1:8081/v1">本地网关 (8081)</button>
      </div>

      <div class="config-grid">
        <div class="field">
          <label>本地接口地址 (local_llm_base_url)</label>
          <input data-cfg="local_llm_base_url" value="${esc(cfg.local_llm_base_url || "http://127.0.0.1:11434/v1")}" placeholder="http://127.0.0.1:11434/v1" />
        </div>
        <div class="field">
          <label>代码/推理模型 (local_llm_model)</label>
          <input data-cfg="local_llm_model" list="local-llm-models-list" value="${esc(cfg.local_llm_model || "")}" placeholder="留空则自动探测首个在线模型" />
          <datalist id="local-llm-models-list">
            ${(localLlmProbe?.models || []).map((m) => `<option value="${esc(m)}"></option>`).join("")}
          </datalist>
        </div>
        <div class="field">
          <label>只读快扫模型 (local_llm_scan_model)</label>
          <input data-cfg="local_llm_scan_model" list="local-llm-models-list" value="${esc(cfg.local_llm_scan_model || "")}" placeholder="留空则回退上面模型" />
        </div>
        <div class="field">
          <label>API Key（可选，${cfg.local_llm_api_key_configured ? "已配置，留空保持不变" : "本地免鉴权可留空"}）</label>
          <input id="local-llm-api-key-input" type="password" value="${esc(localLlmKeyDraft)}" placeholder="${cfg.local_llm_api_key_configured ? "留空保持已存 Key 不变" : "可选 Bearer Token"}" />
        </div>
        <div class="field">
          <label>请求超时秒数 (local_llm_timeout_sec)</label>
          <input data-cfg="local_llm_timeout_sec" type="number" min="5" step="1" value="${esc(cfg.local_llm_timeout_sec ?? 180)}" />
        </div>
      </div>

      ${
        localLlmProbe
          ? `
        <div class="banner" style="margin-top:4px;margin-bottom:10px;">
          <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
            <span class="pill ${localLlmProbe.available ? "ok" : "bad"}">${localLlmProbe.available ? "服务在线" : "未连通"}</span>
            <span class="mono muted">${esc(localLlmProbe.endpoint || localLlmProbe.base_url || "")}</span>
            ${localLlmProbe.error ? `<span style="color:var(--bad);font-size:11px;">${esc(localLlmProbe.error)}</span>` : ""}
          </div>
          ${
            (localLlmProbe.models || []).length
              ? `
            <div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:8px;align-items:center;">
              <span class="muted">发现 ${localLlmProbe.models!.length} 个模型（点击填入）：</span>
              ${localLlmProbe
                .models!.map((m) => {
                  const meta = (localLlmProbe?.model_details || []).find((x) => x.id === m);
                  const tip = meta?.description
                    ? ` title="${esc(meta.description)}${meta.context_length ? ` (${meta.context_length} ctx)` : ""}"`
                    : "";
                  return `<button class="btn sm" type="button" data-action="pick-local-model" data-model="${esc(m)}"${tip}>${esc(m)}${meta?.loaded ? " ●" : ""}</button>`;
                })
                .join("")}
            </div>`
              : localLlmProbe.available
                ? `<div class="muted" style="margin-top:6px;">服务已连通但暂无已加载模型（Ollama 可先运行 ollama pull &lt;模型名&gt;）。</div>`
                : ""
          }
        </div>`
          : ""
      }

      <div class="card-actions">
        <button class="btn primary" data-action="save-config" ${busy ? "disabled" : ""}>保存到全局配置</button>
        ${cfg.local_llm_api_key_configured ? `<button class="btn sm" type="button" data-action="clear-local-key" ${busy ? "disabled" : ""}>清除已存 API Key</button>` : ""}
      </div>
    </div>

    <div class="card">
      <div class="card-head" style="margin-bottom:10px;">
        <div>
          <span class="pool-name">本机编码 CLI 自动扫描与自定义扩展</span>
          <div class="muted">一键发现已安装的 Claude Code / Codex / Gemini CLI / Aider / OpenCode / Kimi 等，支持直接增删</div>
        </div>
        <div style="display:flex;gap:6px;">
          <button class="btn sm" type="button" data-action="discover-clis" ${busy ? "disabled" : ""}>一键扫描本机 CLI</button>
          <button class="btn sm primary" type="button" data-action="toggle-add-cli">${showAddCliForm ? "收起表单" : "+ 手动添加 CLI"}</button>
        </div>
      </div>

      ${
        showAddCliForm
          ? `
        <form class="inline-form" data-form="add-cli" style="margin-bottom:12px;padding:10px;border:1px dashed var(--bd-1);border-radius:8px;">
          <div class="form-row">
            <div class="field">
              <label>引擎 ID（英文/数字/_/-）</label>
              <input name="name" placeholder="例如 claude_code" required />
            </div>
            <div class="field">
              <label>可执行命令（逗号分隔）</label>
              <input name="executables" placeholder="例如 claude" required />
            </div>
          </div>
          <div class="form-row">
            <div class="field">
              <label>非交互参数模板（空格分隔）</label>
              <input name="args" placeholder="例如 -p --model {model}" />
            </div>
            <div class="field">
              <label>默认模型（可选）</label>
              <input name="model" placeholder="留空使用 CLI 默认模型" />
            </div>
          </div>
          <label style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--fg-2);width:fit-content;">
            <input type="checkbox" name="add_to_relay" checked style="width:auto;" />
            添加后自动加入默认接力链
          </label>
          <div class="card-actions">
            <button class="btn primary sm" type="submit" ${busy ? "disabled" : ""}>确认添加</button>
            <button class="btn sm" type="button" data-action="toggle-add-cli">取消</button>
          </div>
        </form>`
          : ""
      }

      <div class="table-wrap">
        <table>
          <thead><tr><th>引擎</th><th>类型</th><th>本机状态</th><th>命令与参数</th><th>操作</th></tr></thead>
          <tbody>
            ${discovered
              .map((cli) => {
                const availPill = cli.available ? `<span class="pill ok">已安装</span>` : `<span class="pill">未检测到</span>`;
                const inChain = cfg.relay_chain.includes(cli.id);
                const actions: string[] = [];
                if (cli.kind === "preset" && cli.available) {
                  actions.push(
                    `<button class="btn sm primary" data-action="import-preset" data-id="${esc(cli.id)}" ${busy ? "disabled" : ""}>导入并加入接力链</button>`
                  );
                } else if (cli.kind === "preset" && !cli.available) {
                  actions.push(
                    `<button class="btn sm" data-action="import-preset" data-id="${esc(cli.id)}" ${busy ? "disabled" : ""}>预配置</button>`
                  );
                } else if (cli.configured && !inChain) {
                  actions.push(
                    `<button class="btn sm" data-action="quick-add-chain" data-id="${esc(cli.id)}">+ 加入接力链</button>`
                  );
                }
                if (cli.kind === "custom") {
                  actions.push(
                    `<button class="btn sm" data-action="delete-cli" data-id="${esc(cli.id)}" ${busy ? "disabled" : ""}>删除</button>`
                  );
                }
                return `
                  <tr>
                    <td><strong>${esc(cli.label)}</strong><div class="mono muted">${esc(cli.id)}${inChain ? " · 在接力链中" : ""}</div></td>
                    <td>${kindLabel(cli.kind)}</td>
                    <td>${availPill}${cli.path ? `<div class="mono muted" style="max-width:200px;word-break:break-all;">${esc(cli.path)}</div>` : ""}</td>
                    <td class="mono muted">${esc(cli.executables.join(", "))} ${esc(cli.args.join(" "))}</td>
                    <td><div style="display:flex;flex-wrap:wrap;gap:4px;">${actions.join("") || `<span class="muted">—</span>`}</div></td>
                  </tr>`;
              })
              .join("")}
          </tbody>
        </table>
      </div>
    </div>
  `;
}

function renderHealth(): string {
  const clis = (healthData?.clis as Record<string, Record<string, unknown>> | undefined) || null;
  const localLlm = (healthData?.local_llm as LocalLlmProbeResult | undefined) || null;
  const apiOk = Boolean(healthData?.gemini_api_key_configured);

  return `
    <div class="toolbar">
      <button class="btn primary" data-action="health" data-deep="false" ${busy ? "disabled" : ""}>快速探测 CLI</button>
      <button class="btn" data-action="health" data-deep="true" ${busy ? "disabled" : ""}>深度体检（含版本/登录/模型）</button>
    </div>
    ${
      !healthData
        ? `<div class="card muted">点击上方按钮立即检测本机豆包、WorkBuddy、Qoder 及 Gemini API 兜底状态（零主模型 Token 消耗）。</div>`
        : `
      <div class="banner">
        <strong>服务端版本</strong>：${esc(healthData.version)} ·
        <strong>Gemini API Key 兜底</strong>：${apiOk ? `<span class="pill ok">已配置</span>` : `<span class="pill warn">未配置/占位符</span>`}
      </div>
      <div class="pool-grid">
        ${Object.entries(clis || {})
          .map(([name, info]) => {
            const avail = Boolean(info.available);
            const ver = (info.version as { summary?: string } | undefined)?.summary;
            const auth = (info.auth_status as { summary?: string } | undefined)?.summary;
            const mp = info.models_probe as { available_models_count?: number } | undefined;
            return `
              <div class="card">
                <div class="card-head">
                  <span class="pool-name">${esc(POOL_TITLES[name] || name)}</span>
                  <span class="pill ${avail ? "ok" : "bad"}">${avail ? "可用" : "未检测到"}</span>
                </div>
                <div class="meta-line mono">${esc(info.path || "未找到可执行文件")}</div>
                ${ver ? `<div class="meta-line">版本: <span class="mono">${esc(ver)}</span></div>` : ""}
                ${auth ? `<div class="meta-line">认证: <span class="mono">${esc(auth)}</span></div>` : ""}
                ${mp?.available_models_count != null ? `<div class="meta-line">可用模型数: ${mp.available_models_count}</div>` : ""}
              </div>
            `;
          })
          .join("")}
        ${
          localLlm
            ? `
              <div class="card">
                <div class="card-head">
                  <span class="pool-name">本地模型 Local LLM</span>
                  <span class="pill ${localLlm.available ? "ok" : "bad"}">${localLlm.available ? "在线" : "离线/未启动"}</span>
                </div>
                <div class="meta-line mono">${esc(localLlm.base_url || "http://127.0.0.1:11434/v1")}</div>
                <div class="meta-line">推理模型: <span class="mono">${esc(localLlm.configured_model || "自动探测")}</span> · 快扫: <span class="mono">${esc(localLlm.configured_scan_model || "同推理")}</span></div>
                <div class="meta-line">可用模型数: ${localLlm.available_models_count ?? 0}</div>
                ${localLlm.error ? `<div class="meta-line" style="color:var(--bad);">${esc(localLlm.error)}</div>` : ""}
              </div>
            `
            : ""
        }
      </div>`
    }
  `;
}

function render(): void {
  const root = document.getElementById("app");
  if (!root) return;

  if (!state) {
    root.innerHTML = `<div class="loading-box">正在同步多模型控制台数据…</div>`;
    return;
  }

  const isPaused = Boolean(state.paused ?? state.config?.paused ?? (state.config?.relay_enabled === false));
  const runningJobs = (state.active_jobs || []).filter((j) => String(j.status || "") === "running");
  const runningCount = runningJobs.length;

  let bodyHtml = "";
  if (activeTab === "overview") bodyHtml = renderOverview();
  else if (activeTab === "stats") bodyHtml = renderStats();
  else if (activeTab === "routing") bodyHtml = renderRouting();
  else bodyHtml = renderHealth();

  root.innerHTML = `
    <div class="header">
      <div class="title-group">
        <h1>多模型控制台</h1>
        <span class="pill">v${esc(state.version)}</span>
        ${isPaused ? `<span class="pill warn">⏸ 已暂停</span>` : `<span class="pill ok">● 运行中</span>`}
      </div>
      <div class="header-actions">
        ${
          isPaused
            ? `<button class="btn sm primary" data-action="toggle-pause" title="恢复新的外部派单与自动提醒" ${busy ? "disabled" : ""}>▶ 启动</button>`
            : `<button class="btn sm pause-btn" data-action="toggle-pause" title="暂停新的外部派单与自动提醒（不会强刹运行中任务）" ${busy ? "disabled" : ""}>⏸ 暂停</button>`
        }
        ${
          runningCount > 0
            ? `<button class="btn sm danger-solid" data-action="stop-jobs" title="立即终止正在运行的后台 CLI 子进程树" ${busy ? "disabled" : ""}>■ 停止 (${runningCount})</button>`
            : `<button class="btn sm stop-btn-idle" data-action="stop-jobs" title="当前没有正在运行的后台任务" disabled>■ 停止</button>`
        }
        <button class="btn sm" data-action="refresh" ${busy ? "disabled" : ""}>${busy ? "同步中…" : "刷新"}</button>
      </div>
    </div>

    ${
      toastMsg
        ? `<div class="toast ${toastMsg.isError ? "error" : ""}">
            <span>${esc(toastMsg.text)}</span>
            <button class="btn sm" data-action="close-toast">关闭</button>
          </div>`
        : ""
    }

    ${
      isPaused
        ? `<div class="banner paused-banner">
            <div>
              <strong>⏸ 当前已暂停接收新的外部派单与自动协作提醒</strong>（正在运行中的任务不受影响；控制台、额度管理与体检仍可正常使用）。
            </div>
            <button class="btn sm primary" data-action="toggle-pause" ${busy ? "disabled" : ""}>▶ 立即恢复</button>
          </div>`
        : ""
    }

    <div class="tabs">
      <button class="tab-btn ${activeTab === "overview" ? "active" : ""}" data-tab="overview">额度总览与校准</button>
      <button class="tab-btn ${activeTab === "stats" ? "active" : ""}" data-tab="stats">跨会话战报</button>
      <button class="tab-btn ${activeTab === "routing" ? "active" : ""}" data-tab="routing">路由与配置</button>
      <button class="tab-btn ${activeTab === "health" ? "active" : ""}" data-tab="health">CLI 体检</button>
    </div>

    ${bodyHtml}
  `;
}

document.addEventListener("click", async (ev) => {
  const target = (ev.target as HTMLElement | null)?.closest("[data-tab], [data-action]") as HTMLElement | null;
  if (!target) return;

  const tab = target.getAttribute("data-tab") as TabId | null;
  if (tab) {
    activeTab = tab;
    render();
    if (tab === "health" && !healthData && !busy) {
      await runHealthCheck(false);
    }
    return;
  }

  const action = target.getAttribute("data-action");
  if (action === "close-toast") {
    toastMsg = null;
    render();
  } else if (action === "refresh") {
    await refreshState();
  } else if (action === "toggle-pause") {
    if (busy || !state) return;
    const nextPaused = !Boolean(state.paused ?? state.config?.paused);
    busy = true;
    render();
    try {
      const res = await app.callServerTool({ name: "app_set_paused", arguments: { paused: nextPaused } });
      const payload = extractPayload(res) as { state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      showToast(nextPaused ? "已暂停新的派单与自动提醒（运行中任务继续执行）" : "已恢复启动多模型协作");
    } catch (err) {
      showToast(`${nextPaused ? "暂停" : "启动"}失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "stop-jobs") {
    if (busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({ name: "app_cancel_jobs", arguments: {} });
      const payload = extractPayload(res) as { result?: { count?: number }; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      const count = Number(payload?.result?.count || 0);
      showToast(
        count > 0
          ? `已向 ${count} 个运行中任务发送停止指令（建议检查工作区 git status / git diff）`
          : "当前没有正在运行的后台任务"
      );
    } catch (err) {
      showToast(`停止任务失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "toggle-form") {
    const pool = target.getAttribute("data-pool") || "";
    const mode = target.getAttribute("data-mode") as "calibrate" | "deduct";
    if (expandedForm?.pool === pool && expandedForm.mode === mode) expandedForm = null;
    else expandedForm = { pool, mode };
    render();
  } else if (action === "close-form") {
    expandedForm = null;
    render();
  } else if (action === "unlock-pool") {
    const pool = target.getAttribute("data-pool") || "";
    if (!pool || busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({ name: "app_unlock_pool", arguments: { engine: pool } });
      const payload = extractPayload(res) as { ok?: boolean; error?: string; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      showToast(payload?.ok === false ? payload.error || "解除失败" : `已解除 ${pool} 的临时熔断状态`, payload?.ok === false);
    } catch (err) {
      showToast(`解除失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "reconcile") {
    if (busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({ name: "app_reconcile_stats", arguments: {} });
      const payload = extractPayload(res) as { reconciled?: { reconciled_events?: number }; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      const cnt = payload?.reconciled?.reconciled_events ?? 0;
      showToast(cnt > 0 ? `已跨会话补记 ${cnt} 条未入账调用` : "所有会话均已对账完成，无遗漏记录");
    } finally {
      busy = false;
      render();
    }
  } else if (action === "toggle-relay" || action === "switch-relay" || action === "switch-auto-hook") {
    if (!state || busy) return;
    const isHookToggle = action === "switch-auto-hook";
    const nextRelay = isHookToggle ? state.config.relay_enabled : !state.config.relay_enabled;
    const nextHook = isHookToggle ? !state.config.auto_hook_enabled : state.config.auto_hook_enabled;
    busy = true;
    render();
    try {
      const args: Record<string, unknown> = isHookToggle
        ? { auto_hook_enabled: nextHook }
        : { relay_enabled: nextRelay };
      const res = await app.callServerTool({ name: "app_set_relay_mode", arguments: args });
      const payload = extractPayload(res) as { ok?: boolean; error?: string; state?: DashboardState } | null;
      if (payload?.state) applyRelayModeState(payload.state);
      if (payload?.ok === false) {
        showToast(payload.error || "切换失败", true);
      } else if (isHookToggle) {
        showToast(nextHook ? "已开启首轮自动协作提醒" : "已关闭首轮自动协作提醒");
      } else {
        showToast(nextRelay ? "已重新开启多模型接力功能" : "已关闭多模型接力功能");
      }
    } catch (err) {
      showToast(`切换失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "move-chain" && draftConfig) {
    const idx = Number(target.getAttribute("data-idx"));
    const dir = Number(target.getAttribute("data-dir"));
    const nextIdx = idx + dir;
    if (nextIdx >= 0 && nextIdx < draftConfig.relay_chain.length) {
      const arr = [...draftConfig.relay_chain];
      [arr[idx], arr[nextIdx]] = [arr[nextIdx], arr[idx]];
      draftConfig.relay_chain = arr;
      render();
    }
  } else if (action === "remove-chain" && draftConfig) {
    const idx = Number(target.getAttribute("data-idx"));
    if (draftConfig.relay_chain.length > 1 && idx >= 0 && idx < draftConfig.relay_chain.length) {
      draftConfig.relay_chain = draftConfig.relay_chain.filter((_, i) => i !== idx);
      render();
    }
  } else if (action === "add-to-chain" && draftConfig) {
    const sel = document.getElementById("add-chain-select") as HTMLSelectElement | null;
    const eng = sel?.value?.trim();
    if (eng && !draftConfig.relay_chain.includes(eng)) {
      draftConfig.relay_chain = [...draftConfig.relay_chain, eng];
      render();
    }
  } else if (action === "quick-add-chain" && draftConfig) {
    const eng = target.getAttribute("data-id") || "";
    if (eng && !draftConfig.relay_chain.includes(eng)) {
      draftConfig.relay_chain = [...draftConfig.relay_chain, eng];
      showToast(`已将 ${eng} 加入接力链草稿，点击“保存到全局配置”即可生效`);
    }
  } else if (action === "toggle-add-pool") {
    showAddPoolForm = !showAddPoolForm;
    render();
  } else if (action === "toggle-add-cli") {
    showAddCliForm = !showAddCliForm;
    render();
  } else if (action === "discover-clis") {
    if (busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({ name: "app_discover_clis", arguments: {} });
      const payload = extractPayload(res) as { clis?: DiscoveredCli[]; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      const foundCount = (payload?.clis || []).filter((c) => c.available).length;
      showToast(`扫描完成：共检测到 ${foundCount} 个本机可用 CLI`);
    } catch (err) {
      showToast(`扫描失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "import-preset") {
    const id = target.getAttribute("data-id") || "";
    const preset = (state?.discovered_clis || []).find((c) => c.id === id);
    if (!preset || busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({
        name: "app_upsert_custom_engine",
        arguments: {
          name: preset.id,
          executables: preset.executables,
          args: preset.args,
          model: preset.model,
          timeout_sec: preset.timeout_sec,
          add_to_relay: true,
        },
      });
      const payload = extractPayload(res) as { state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      showToast(`已导入 ${preset.label} 并加入默认接力链`);
    } catch (err) {
      showToast(`导入失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "delete-cli") {
    const id = target.getAttribute("data-id") || "";
    if (!id || busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({
        name: "app_delete_custom_engine",
        arguments: { name: id },
      });
      const payload = extractPayload(res) as { state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      showToast(`已移除自定义 CLI：${id}`);
    } catch (err) {
      showToast(`删除失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "local-preset" && draftConfig) {
    const url = target.getAttribute("data-url") || "";
    if (url) {
      draftConfig.local_llm_base_url = url;
      render();
    }
  } else if (action === "pick-local-model" && draftConfig) {
    const model = target.getAttribute("data-model") || "";
    if (model) {
      draftConfig.local_llm_model = model;
      showToast(`已选择本地模型：${model}（点击“保存到全局配置”生效）`);
    }
  } else if (action === "probe-local-llm" && draftConfig) {
    if (busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({
        name: "app_probe_local_llm",
        arguments: { base_url: draftConfig.local_llm_base_url || "", api_key: localLlmKeyDraft || "" },
      });
      const payload = extractPayload(res) as { probe?: LocalLlmProbeResult } | null;
      if (payload?.probe) {
        localLlmProbe = payload.probe;
        showToast(
          payload.probe.available
            ? `本地模型服务在线，发现 ${payload.probe.available_models_count || 0} 个模型`
            : `本地模型未连通：${payload.probe.error || "请检查地址和服务状态"}`,
          !payload.probe.available
        );
      }
    } catch (err) {
      showToast(`探测失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "clear-local-key" && draftConfig) {
    if (busy) return;
    busy = true;
    render();
    try {
      const res = await app.callServerTool({
        name: "app_save_bridge_config",
        arguments: { clear_local_llm_api_key: true },
      });
      const payload = extractPayload(res) as { state?: DashboardState } | null;
      localLlmKeyDraft = "";
      if (payload?.state) applyState(payload.state);
      showToast("已清除本地模型 API Key");
    } catch (err) {
      showToast(`清除失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "save-config" && draftConfig) {
    if (busy) return;
    busy = true;
    render();
    try {
      const args: Record<string, unknown> = {
        scan_engine: draftConfig.scan_engine,
        relay_chain: draftConfig.relay_chain,
        doubao_model: draftConfig.doubao_model,
        doubao_code_effort: draftConfig.doubao_code_effort,
        workbuddy_model: draftConfig.workbuddy_model,
        qoder_model: draftConfig.qoder_model,
        gemini_fallback_model: draftConfig.gemini_fallback_model,
        local_llm_base_url: draftConfig.local_llm_base_url || "http://127.0.0.1:11434/v1",
        local_llm_model: draftConfig.local_llm_model ?? "",
        local_llm_scan_model: draftConfig.local_llm_scan_model ?? "",
        local_llm_timeout_sec: Number(draftConfig.local_llm_timeout_sec) || 180,
      };
      if (localLlmKeyDraft.trim()) {
        args.local_llm_api_key = localLlmKeyDraft.trim();
      }
      const res = await app.callServerTool({
        name: "app_save_bridge_config",
        arguments: args,
      });
      const payload = extractPayload(res) as { state?: DashboardState; saved?: { config_path?: string } } | null;
      localLlmKeyDraft = "";
      if (payload?.state) applyState(payload.state);
      showToast(`已保存全局配置到 ${payload?.saved?.config_path || "bridge.config.json"}`);
    } catch (err) {
      showToast(`保存配置失败: ${err instanceof Error ? err.message : String(err)}`, true);
    } finally {
      busy = false;
      render();
    }
  } else if (action === "health") {
    const deep = target.getAttribute("data-deep") === "true";
    await runHealthCheck(deep);
  }
});

document.addEventListener("input", (ev) => {
  const el = ev.target as HTMLInputElement | HTMLSelectElement | null;
  if (!el) return;
  const filterKey = el.getAttribute("data-filter");
  if (filterKey === "search") {
    statsSearch = el.value;
    render();
    return;
  }
  if (el.id === "local-llm-api-key-input") {
    localLlmKeyDraft = el.value;
    return;
  }
  const cfgKey = el.getAttribute("data-cfg");
  if (cfgKey && draftConfig) {
    (draftConfig as Record<string, unknown>)[cfgKey] = el.value;
  }
});

document.addEventListener("change", async (ev) => {
  const el = ev.target as HTMLInputElement | HTMLSelectElement | null;
  if (!el) return;
  const filterKey = el.getAttribute("data-filter");
  if (filterKey === "pool") {
    statsFilterPool = el.value;
    render();
  } else if (filterKey === "range") {
    statsRange = el.value as "calibration" | "60m" | "all";
    await refreshState();
  }
});

document.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target as HTMLFormElement | null;
  if (!form || busy) return;

  const formType = form.getAttribute("data-form");
  const pool = form.getAttribute("data-pool") || "";
  const fd = new FormData(form);

  busy = true;
  render();
  try {
    if (formType === "add-pool" || formType === "calibrate") {
      const engine = formType === "add-pool" ? String(fd.get("engine") || "").trim() : pool;
      if (!engine) {
        showToast("请输入账户池 ID", true);
        return;
      }
      const remaining = Number(fd.get("remaining"));
      const lowRaw = String(fd.get("low_threshold") || "").trim();
      const critRaw = String(fd.get("critical_threshold") || "").trim();
      const note = String(fd.get("note") || "").trim();
      const args: Record<string, unknown> = { engine, remaining, note };
      if (lowRaw !== "") args.low_threshold = Number(lowRaw);
      if (critRaw !== "") args.critical_threshold = Number(critRaw);

      const res = await app.callServerTool({ name: "app_calibrate_pool", arguments: args });
      const payload = extractPayload(res) as { updated?: { drift?: number | null }; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      expandedForm = null;
      if (formType === "add-pool") showAddPoolForm = false;
      const drift = payload?.updated?.drift;
      const driftText = drift != null && drift !== 0 ? `（校准偏差 ${drift > 0 ? `+${fmtNum(drift)}` : fmtNum(drift)}）` : "";
      showToast(`${engine} 已校准为 ${fmtNum(remaining)}${driftText}`);
    } else if (formType === "deduct") {
      const amount = Number(fd.get("amount"));
      const note = String(fd.get("note") || "").trim();
      const res = await app.callServerTool({
        name: "app_deduct_external",
        arguments: { engine: pool, amount, note },
      });
      const payload = extractPayload(res) as { updated?: { remaining?: number }; state?: DashboardState } | null;
      if (payload?.state) applyState(payload.state);
      expandedForm = null;
      showToast(`已补记 ${pool} 外部消耗 ${fmtNum(amount)}，当前剩余 ${fmtNum(payload?.updated?.remaining)}`);
    } else if (formType === "add-cli") {
      const name = String(fd.get("name") || "").trim();
      const exesRaw = String(fd.get("executables") || "").trim();
      const argsRaw = String(fd.get("args") || "").trim();
      const model = String(fd.get("model") || "").trim();
      const addToRelay = fd.get("add_to_relay") !== null;
      const executables = exesRaw.split(",").map((s) => s.trim()).filter(Boolean);
      const args = argsRaw ? argsRaw.split(/\s+/).filter(Boolean) : [];
      const res = await app.callServerTool({
        name: "app_upsert_custom_engine",
        arguments: {
          name,
          executables,
          args,
          model,
          timeout_sec: 600,
          add_to_relay: addToRelay,
        },
      });
      const payload = extractPayload(res) as { ok?: boolean; error?: string; state?: DashboardState } | null;
      if (payload?.ok === false) {
        showToast(payload.error || "添加自定义 CLI 失败", true);
      } else {
        if (payload?.state) applyState(payload.state);
        showAddCliForm = false;
        showToast(`已添加自定义 CLI：${name}`);
      }
    }
  } catch (err) {
    showToast(`提交失败: ${err instanceof Error ? err.message : String(err)}`, true);
  } finally {
    busy = false;
    render();
  }
});

app.ontoolinput = () => {
  render();
};

app.ontoolresult = (result) => {
  const payload = extractPayload(result) as unknown as DashboardState | null;
  if (payload?.quota) {
    applyState(payload);
    render();
  } else {
    void refreshState();
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!state) {
    await refreshState();
  }
}

void init();
