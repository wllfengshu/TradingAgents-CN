const BASE = ''
// 配置了 WEB_ADMIN_PASSWORD 时，登录成功后的会话放在 HttpOnly Cookie 里，
// 请求必须 credentials: 'include'。VITE_API_TOKEN 仅留给脚本式构建，浏览器登录不依赖它。
const API_TOKEN = (import.meta.env.VITE_API_TOKEN as string | undefined) || ''

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...(API_TOKEN ? { 'X-API-Token': API_TOKEN } : {}),
      ...(init?.headers || {}),
    },
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail || JSON.stringify(body)
    } catch {
      /* ignore */
    }
    const message = typeof detail === 'string' ? detail : JSON.stringify(detail)
    if (res.status === 401 && !path.startsWith('/api/auth/login')) {
      window.dispatchEvent(new Event('zstock-auth-required'))
    }
    throw new ApiError(res.status, message)
  }
  return res.json() as Promise<T>
}

export type AuthStatus = {
  login_required: boolean
  authenticated: boolean
}

export const api = {
  health: () => request<{ ok: boolean; database?: boolean; detail?: string }>('/api/health'),
  authStatus: () => request<AuthStatus>('/api/auth/status'),
  login: (password: string) =>
    request<{ ok: boolean; authenticated: boolean }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  logout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  workbenchSummary: () => request<WorkbenchSummary>('/api/workbench/summary'),
  productionParams: () => request<ProductionParams>('/api/ops/params'),
  setLiveSwitch: (paused: boolean, reason = '') =>
    request<LiveSwitch>('/api/ops/live-switch', {
      method: 'POST',
      body: JSON.stringify({ paused, reason }),
    }),
  factorCatalog: (catalogOnly = false) =>
    request<{ items: FactorMeta[]; by_layer: Record<string, FactorMeta[]> }>(
      `/api/factors/catalog?catalog_only=${catalogOnly ? 'true' : 'false'}`,
    ),
  defaultTemplate: () => request<StrategyTemplate>('/api/strategies/default-template'),
  listStrategies: () => request<{ items: StrategySummary[] }>('/api/strategies'),
  getStrategy: (id: string) => request<StrategyDetail>(`/api/strategies/${id}`),
  createStrategy: (body: StrategyCreateBody) =>
    request<StrategyDetail>('/api/strategies', { method: 'POST', body: JSON.stringify(body) }),
  updateStrategy: (id: string, body: Partial<StrategyCreateBody> & { params?: unknown }) =>
    request<StrategyDetail>(`/api/strategies/${id}`, { method: 'PUT', body: JSON.stringify(body) }),
  deleteStrategy: (id: string) =>
    request<{ ok: boolean }>(`/api/strategies/${id}`, { method: 'DELETE' }),
  runBacktest: (id: string, body?: {
    start_date?: string
    end_date?: string
    use_precomputed?: boolean
    universe_mode?: 'full' | 'prefilter' | 'funnel'
  }) =>
    request<{ job_id: string; backtest_id: string; status: string }>(`/api/strategies/${id}/backtest`, {
      method: 'POST',
      body: JSON.stringify(body || {}),
    }),
  getBacktest: (id: string) => request<BacktestDetail>(`/api/backtests/${id}`),
  listBacktests: (strategyId?: string) =>
    request<{ items: BacktestSummary[] }>(
      strategyId ? `/api/backtests?strategy_id=${encodeURIComponent(strategyId)}` : '/api/backtests',
    ),
  dataStats: () => request<{ items: DataStat[] }>('/api/data/stats'),
  tradeCalendarStatus: () =>
    request<{ items: { year: number; day_count: number; source: string; synced_at: string }[] }>(
      '/api/data/trade-calendar',
    ),
  triggerData: (action: string, extra?: Record<string, string | number | boolean>) =>
    request<{ job_id: string }>('/api/data/trigger', {
      method: 'POST',
      body: JSON.stringify({ action, ...(extra || {}) }),
    }),
  latestLightRun: () => request<LightRunResult>('/api/data/light-runs/latest'),
  latestVolatilityRun: () => request<VolatilityRunResult>('/api/data/volatility-runs/latest'),
  getJob: (id: string) => request<JobInfo>(`/api/jobs/${id}`),
  abortJob: (id: string) =>
    request<JobInfo>(`/api/jobs/${encodeURIComponent(id)}/abort`, { method: 'POST' }),
  listJobs: () => request<{ items: JobInfo[] }>('/api/jobs'),
  listFactorEvals: () => request<{ items: FactorEvalSummary[] }>('/api/jobs/evals'),
  getFactorEval: (evalId: string) =>
    request<FactorEvalDoc>(`/api/jobs/evals/${encodeURIComponent(evalId)}`),
  nightlyStatus: () => request<NightlyStatus>('/api/jobs/scheduler/nightly'),
  nightlyAction: (action: string) =>
    request<{
      ok?: boolean
      message?: string
      accepted?: boolean
      status?: string
      job_id?: string
    }>('/api/jobs/scheduler/nightly', {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  premarketStatus: () => request<NightlyStatus>('/api/jobs/scheduler/premarket'),
  premarketAction: (action: string) =>
    request<{
      ok?: boolean
      message?: string
      accepted?: boolean
      status?: string
      job_id?: string
    }>('/api/jobs/scheduler/premarket', {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  // 交易时段定时任务：盘中（含 9:15 集合竞价报单、午盘撤挂与盘尾避险）/盘后复盘，共用同一套路由。
  tradingStatus: (key: TradingTaskKey) =>
    request<NightlyStatus & { key?: string; cn_name?: string }>(
      `/api/jobs/scheduler/trading/${encodeURIComponent(key)}`,
    ),
  tradingAction: (key: TradingTaskKey, action: string, time?: string) =>
    request<{
      ok?: boolean
      message?: string
      accepted?: boolean
      status?: string
      job_id?: string
    }>(`/api/jobs/scheduler/trading/${encodeURIComponent(key)}`, {
      method: 'POST',
      body: JSON.stringify({ action, ...(time ? { time } : {}) }),
    }),
  listOrders: (q?: { code?: string; status?: string; env?: string; trade_date?: string; limit?: number }) => {
    const params = new URLSearchParams()
    if (q?.code) params.set('code', q.code)
    if (q?.status) params.set('status', q.status)
    if (q?.env) params.set('env', q.env)
    if (q?.trade_date) params.set('trade_date', q.trade_date)
    // 订单页按「影子账记录」在内存里归并同组订单，需要把当天订单尽量一次取全；
    // 后端上限 500。
    if (q?.limit) params.set('limit', String(q.limit))
    const qs = params.toString()
    return request<{ items: OrderRow[]; count: number }>(`/api/orders${qs ? `?${qs}` : ''}`)
  },
  executeOrders: (body?: { trade_date?: string; prefer_precomputed?: boolean }) =>
    request<{ job_id: string; status: string; trade_date: string }>('/api/orders/execute', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    }),
  manualQuote: (body: { code: string; direction: 'buy' | 'sell'; price: number; volume: number }) =>
    request<{
      ok?: boolean
      status?: string
      message?: string
      order_id?: string
      xt_order_id?: number
      order_status?: string
      code?: string
      direction?: string
      price?: number
      volume?: number
      job_id?: string
    }>('/api/orders/manual-quote', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  monitorOverview: () => request<MonitorOverview>('/api/monitor/overview'),
  monitorEvents: (kind?: 'ai' | 'wecom') =>
    request<{ items: MonitorEvent[]; source_labels: Record<string, string> }>(
      kind ? `/api/monitor/events?kind=${kind}` : '/api/monitor/events',
    ),
  monitorRun: (script: 'premarket_review' | 'premarket_scheduler', action: string) =>
    request<{ accepted?: boolean; job_id?: string; status?: string; message?: string }>(
      '/api/monitor/run',
      { method: 'POST', body: JSON.stringify({ script, action }) },
    ),
  sourcesStatus: () => request<{ items: SourceStatus[] }>('/api/sources/status'),
  sourcesTest: (source: 'akshare' | 'qmt_bridge' | 'stockdb' | 'all') =>
    request<{ items: SourceStatus[] }>('/api/sources/test', {
      method: 'POST',
      body: JSON.stringify({ source }),
    }),
  dbStatus: () => request<DbStatus>('/api/db/status'),
  dbTables: () => request<{ items: DbTable[] }>('/api/db/tables'),
  dbTableMeta: (name: string) =>
    request<DbTable>(`/api/db/tables/${encodeURIComponent(name)}/meta`),
  dbQuery: (q: {
    table: string
    code?: string
    start?: string
    end?: string
    filter?: string
    page?: number
    page_size?: number
  }) => {
    const params = new URLSearchParams()
    params.set('table', q.table)
    if (q.code) params.set('code', q.code)
    if (q.start) params.set('start', q.start)
    if (q.end) params.set('end', q.end)
    if (q.filter) params.set('filter', q.filter)
    params.set('page', String(q.page || 1))
    params.set('page_size', String(q.page_size || 10))
    return request<DbQueryResult>(`/api/db/query?${params.toString()}`)
  },
  shadowSnapshots: () => request<ShadowSnapshotResult>('/api/trade/shadow'),
  // 18:00 盘后复盘落库的组合级对账结论：按交易日历史可查。
  listReconciliations: (limit = 30) =>
    request<{ items: ReconciliationDoc[]; count: number }>(`/api/reconciliation?limit=${limit}`),
  getReconciliation: (tradeDate: string) =>
    request<ReconciliationDoc>(`/api/reconciliation/${encodeURIComponent(tradeDate)}`),
  // 订单页：实际成交订单成本法净值 / 回撤 / 实盘资产对照。
  getPerformance: (range: string) =>
    request<PerformanceResult>(`/api/performance?range=${encodeURIComponent(range)}`),
  // 影子账页：影子账目标持仓口径净值 / 回撤 / 实盘资产对照。
  getShadowPerformance: (range: string) =>
    request<PerformanceResult>(`/api/performance/shadow?range=${encodeURIComponent(range)}`),
}

export type ReconciliationAnalysis = {
  risk_level?: string | null
  summary?: string | null
  issues?: string[]
  recommendation?: string | null
}

/** daily_reconciliation 集合一天一条；订单级结论在 zstock_orders.reconcile_status。
 *  逐笔委托明细不在本表，日结页按 trade_date 实时查 /api/orders。 */
export type ReconciliationDoc = {
  id?: string
  trade_date: string
  generated_at?: string | null
  status?: string | null
  message?: string | null
  pushed?: boolean
  push_skip_reason?: string | null
  analysis?: ReconciliationAnalysis
  tasks?: Record<string, unknown>
  orders?: Record<string, unknown>
  shadow?: Record<string, unknown>
  shadow_tracking?: Record<string, unknown>
  limit_blocks?: { count?: number; by_reason?: Record<string, number> }
  orders_unfilled_or_failed?: Record<string, unknown>[]
  order_reconciliation?: Record<string, unknown>
  daily_summary_path?: string | null
  intraday_profit_note?: string | null
}

/** 影子账净值曲线的一个交易日点；所有 *_pct 字段单位都是百分数（0.92 = 0.92%）。 */
export type PerformancePoint = {
  date: string
  nav: number
  daily_return?: number
  return_pct: number
  drawdown: number
  actual_nav?: number
}

/** 图表行：自然日连续轴；休市日/行情未就绪日净值沿用前一交易日。
 *  day_type: trading=交易日且有行情；pending=交易日但当日行情未就绪；closed=周末/节假日休市。
 */
export type PerformanceChartPoint = {
  date: string
  nav?: number | null
  daily_return?: number | null
  return_pct?: number | null
  drawdown?: number | null
  actual_nav?: number | null
  is_trading?: boolean
  day_type?: 'trading' | 'pending' | 'closed'
  data_ready?: boolean
  // 休市日沿用前一交易日净值（后端标 carried=True）；pending 交易日不沿用、值为 null
  carried?: boolean
  // 休市日沿用前一交易日实盘资产记录（actual_nav 为补出来的点，不是真实对账记录）
  actual_carried?: boolean
}

export type PerformanceMetrics = {
  start?: string
  end?: string
  trading_days?: number
  total_return_pct?: number | null
  annualized_return_pct?: number | null
  best_day_pct?: number | null
  worst_day_pct?: number | null
  max_drawdown_pct?: number | null
  max_drawdown_date?: string
  max_drawdown_duration?: number
  actual_points?: number
  actual_total_return_pct?: number | null
  actual_latest_value?: number | null
  /** 实盘资产归一化基准日（区间内首个 18:00 对账记录日；与红线基准日可能不同）。 */
  actual_base_date?: string | null
}

export type PerformanceResult = {
  available: boolean
  range: string
  start?: string | null
  end?: string | null
  shadow_start?: string
  /** 快捷区间的回溯起点早于最早影子账快照日，被截断到快照起点。 */
  range_clipped?: boolean
  snapshot_count?: number
  source?: string
  actual_note?: string
  /** 实盘资产归一化基准日（区间内首个 18:00 对账记录日）。 */
  actual_base_date?: string | null
  series: PerformancePoint[]
  /** 与 series 同日期轴，但补上了非交易日实盘点；图上橙点以它为准。 */
  chart_series?: PerformanceChartPoint[]
  actual_points: { date: string; total_value: number; nav: number; generated_at?: string | null }[]
  metrics: PerformanceMetrics
  error?: string | null
}

export type QuoteItem = {
  code?: string
  name: string
  price: number | null
  change_pct: number | null
  currency?: string
  asof?: string | null
  source?: string
  message?: string
  cny_per_gram?: number | null
  session?: string
}

export type NewsItem = {
  title: string
  summary?: string
  url?: string
  published_at?: string
}

export type WorkbenchSummary = {
  headline: string
  ohlcv_latest?: string | null
  nightly: {
    exists: boolean
    status?: string | null
    next_run?: string | null
    last_run?: string | null
  }
  data_health: DataStat[]
  recent_strategies: StrategySummary[]
  recent_backtests: BacktestSummary[]
  order_count: number
  running_jobs: number
  recent_jobs: {
    id: string
    kind: string
    status: string
    message: string
    created_at: string
  }[]
  market?: {
    index: QuoteItem
    gold: QuoteItem
    gold_sge?: QuoteItem
    quotes?: QuoteItem[]
    fetched_at?: string
  }
  news?: NewsItem[]
  trust?: { level: 'ok' | 'warn' | 'bad'; summary: string }
  session?: {
    today: string
    trading: boolean | null
    label: string
    calendar_through?: number | null
    next_year_ready?: boolean
    next_trading_day?: string | null
    previous_trading_day?: string | null
    expected_shadow_date?: string | null
    expected_market_day?: string | null
  } | null
  shadow?: {
    expected_trade_date?: string | null
    read_error?: string | null
    exists: boolean
    trade_date?: string | null
    signal_trade_date?: string | null
    market_grade?: string | null
    book_state?: string | null
    volatility_regime?: string | null
    holding_count: number
  } | null
  execution?: {
    trade_date?: string | null
    read_error?: string | null
    order_count: number
    failed_count: number
    open_count: number
    level: string
    note?: string
    failures: { order_id?: string; code?: string; status?: string; reason?: string }[]
  } | null
  runtime?: {
    database: { ok: boolean; error?: string | null }
    bridge: { ok?: boolean | null; status?: string; message?: string; level?: string }
    disks: { label: string; path: string; free_gb?: number | null; level: string; error?: string | null }[]
    schedulers: {
      key: string
      name: string
      enabled: boolean
      status?: string | null
      last_status?: string | null
      last_run?: string | null
      next_run?: string | null
      last_message?: string
    }[]
    backup: {
      configured: boolean
      latest_path?: string | null
      latest_at?: string | null
      level: string
      detail: string
    }
    live_switch?: { paused: boolean; reason?: string; updated_at?: string | null }
  } | null
  freshness?: {
    collection: string
    count?: number
    latest_trade_date?: string | null
    expected_trade_date?: string | null
    lagging: boolean
  }[]
  actions?: { level: string; title: string; detail: string; href: string }[]
}

export type FactorMeta = {
  layer: string
  field: string
  name_cn: string
  name_en?: string
  definition?: string
  inputs?: string[]
  outputs?: string[]
  default_polarity: string
  catalog?: boolean
  eval?: boolean
}

export type FactorEntry = { field: string; weight: number; polarity: string }

/** ETF 轮动 / 低波策略的序列算子层条目：不是截面打分因子，没有 weight；role 说明实际用途 */
export type OperatorFactorEntry = { field: string; polarity?: string; role: string }

export type ActiveFactors = {
  sector?: FactorEntry[]
  dragon?: FactorEntry[]
  force?: FactorEntry[]
  etf?: OperatorFactorEntry[]
  low?: OperatorFactorEntry[]
}

export type StrategyTemplate = {
  strategy_name?: string
  description?: string
  version?: string
  active_factors: ActiveFactors
  backtest: Record<string, unknown>
  params: Record<string, unknown>
}

export type StrategyCreateBody = {
  name: string
  description?: string
  active_factors?: ActiveFactors
  backtest?: Record<string, unknown>
}

export type StrategySummary = {
  id: string
  name: string
  description?: string
  strategy_name?: string
  version?: string
  factor_summary?: Record<string, Record<string, number>>
  updated_at?: string
}

export type StrategyDetail = StrategySummary & {
  params: Record<string, unknown> & { active_factors?: ActiveFactors; backtest?: Record<string, unknown> }
}

export type BacktestSummary = {
  id: string
  strategy_id: string
  status: string
  start_date?: string
  end_date?: string
  metrics?: Record<string, number>
  error?: string | null
  created_at?: string
}

export type BacktestDetail = BacktestSummary & {
  equity: { date: string; equity: number }[]
  job_id?: string
}

export type DataStat = { collection: string; count: number; latest_trade_date?: string | null }

export type JobInfo = {
  id: string
  kind: string
  status: string
  message: string
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  logs: string[]
  result?: unknown
  params?: Record<string, unknown> | null
  abort_requested?: boolean
}

export type VolatilityRunResult = {
  ok?: boolean
  kind?: string
  run_id: string
  start?: string
  end?: string
  csv_name?: string
  plot_name?: string | null
  total_days?: number
  regime_counts?: Record<string, number>
  latest?: Record<string, unknown>
  preview?: Record<string, unknown>[]
}

export type LightRunResult = {
  ok?: boolean
  kind?: string
  run_id: string
  start?: string
  end?: string
  csv_name?: string
  plot_name?: string | null
  total_days?: number
  grade_counts?: Record<string, number>
  latest?: Record<string, unknown>
  preview?: Record<string, unknown>[]
}

export type FactorEvalSummary = {
  id: string
  job_id?: string
  start?: string
  end?: string
  universe_mode?: string
  period?: number
  layer?: string | null
  field?: string | null
  status?: string
  progress?: string
  done?: number
  total?: number
  row_count?: number
  created_at?: string
  updated_at?: string
  preview?: Record<string, unknown>[]
}

export type FactorEvalDoc = FactorEvalSummary & {
  rows?: Record<string, unknown>[]
}

export type NightlyStatus = {
  task_name: string
  exists: boolean
  backend?: string
  enabled?: boolean
  status?: string | null
  next_run?: string | null
  last_run?: string | null
  last_status?: string | null
  last_message?: string | null
  schedule?: string | null
  logs?: string[]
  log_file?: string | null
  latest_report?: string
  raw?: string
}

export type TradingTaskKey = 'intraday' | 'postmarket'

export type OrderRow = Record<string, unknown> & { id: string }

export type MonitorEvent = {
  id: string
  kind: 'ai' | 'wecom' | string
  status: string
  source: string
  summary: string
  created_at: string
  detail?: {
    model?: string
    elapsed_ms?: number
    prompt_chars?: number
    prompt_preview?: string
    error?: string
    content?: string
    chunks?: number
    analysis?: {
      risk_level?: string
      summary?: string
      issues?: string[]
      recommendation?: string
    } | null
  }
}

export type MonitorOverview = {
  llm_configured: boolean
  wecom_configured: boolean
  llm_model?: string
  scheduler?: {
    enabled?: boolean
    schedule?: string | null
    next_run?: string | null
    last_run?: string | null
    last_status?: string | null
    last_message?: string | null
    status?: string | null
    error?: string
  }
  counts: {
    ai_ok: number
    ai_error: number
    ai_skipped: number
    wecom_ok: number
    wecom_error: number
    wecom_skipped: number
  }
  daily: { date: string; ai: number; wecom: number }[]
  latest_ai?: MonitorEvent | null
  latest_wecom?: MonitorEvent | null
  source_labels: Record<string, string>
}

export type SourceStatus = {
  id: string
  name: string
  endpoint?: string
  configured?: boolean
  ok?: boolean | null
  status: string
  latency_ms?: number | null
  message?: string
  checked_at?: string | null
}

export type DbStatus = {
  ok: boolean
  host: string
  port: number
  database: string
  message: string
  version?: string | null
  server_time?: string | null
}

export type DbTable = {
  name: string
  count?: number
  latest_trade_date?: string | null
}

export type DbQueryResult = {
  items: Record<string, unknown>[]
  page: number
  page_size: number
  total_estimate: number
  fields: string[]
}

/** 单只标的的调仓最终结论（18:00 盘后按订单终态收敛；详情去订单页看）。 */
export type RebalanceStatus = 'completed' | 'partial' | 'failed' | 'unfilled' | 'pending' | 'unchanged'

export type ShadowHolding = {
  code: string
  name: string
  weight: number
  rebalance_status: RebalanceStatus
  rebalance_result_label: string
  /** 早盘报单状态 / 盘后终态，仅排查用，不在主表展示。 */
  rebalance_detail?: { early: string; postmarket: string | null }
}

export type ShadowRebalance = {
  executed: boolean
  status: string | null
  executed_at: string | null
  execution_date: string | null
}

export type ShadowSnapshot = {
  trade_date: string
  market_grade: string | null
  market_grade_label: string
  book_state: string | null
  book_state_label: string
  volatility_regime: 'low' | 'normal' | 'high' | 'uncomputed'
  volatility_regime_label: string
  vol_percentile?: number | null
  rebalance: ShadowRebalance
  holdings: ShadowHolding[]
}

export type LiveSwitch = {
  paused: boolean
  reason?: string
  updated_at?: string | null
}

export type ProductionParams = {
  version?: string
  strategy_name?: string
  description?: string
  note?: string
  book_regime?: {
    yellow_risk_scale?: number
    bond_code?: string
    bond30_code?: string
    gold_code?: string
    industry_etfs?: string[]
    low_vol_bond30_weight?: number
    low_vol_bond10_weight?: number
    low_vol_sleeve_weight?: number
    volatility_brake?: {
      enabled?: boolean
      regime_low_max?: number
      regime_high_min?: number
      low_regime_scale?: number
      normal_regime_scale?: number
      high_regime_scale?: number
      confirm_days?: number
    }
  }
}

export type ShadowSnapshotResult = {
  available: boolean
  latest: ShadowSnapshot | null
  history: ShadowSnapshot[]
  error: string | null
}
