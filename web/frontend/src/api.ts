const BASE = ''

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail || JSON.stringify(body)
    } catch {
      /* ignore */
    }
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail))
  }
  return res.json() as Promise<T>
}

export const api = {
  health: () => request<{ ok: boolean }>('/api/health'),
  workbenchSummary: () => request<WorkbenchSummary>('/api/workbench/summary'),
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
  triggerData: (action: string, extra?: Record<string, string | number | boolean>) =>
    request<{ job_id: string }>('/api/data/trigger', {
      method: 'POST',
      body: JSON.stringify({ action, ...(extra || {}) }),
    }),
  latestStyleRun: () => request<StyleRunResult>('/api/data/style-runs/latest'),
  latestLightRun: () => request<LightRunResult>('/api/data/light-runs/latest'),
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
  // 交易时段定时任务：早盘/盘中/午盘/盘尾/盘后复盘，共用同一套路由。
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
  listOrders: (q?: { code?: string; status?: string; env?: string; trade_date?: string }) => {
    const params = new URLSearchParams()
    if (q?.code) params.set('code', q.code)
    if (q?.status) params.set('status', q.status)
    if (q?.env) params.set('env', q.env)
    if (q?.trade_date) params.set('trade_date', q.trade_date)
    const qs = params.toString()
    return request<{ items: OrderRow[]; count: number }>(`/api/orders${qs ? `?${qs}` : ''}`)
  },
  executeOrders: (body?: { trade_date?: string; prefer_precomputed?: boolean }) =>
    request<{ job_id: string; status: string; trade_date: string }>('/api/orders/execute', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    }),
  runOrderSession: (body?: { trade_date?: string; prefer_precomputed?: boolean }) =>
    request<{ job_id: string; status: string; trade_date: string }>('/api/orders/run_session', {
      method: 'POST',
      body: JSON.stringify(body || {}),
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
  mongoStatus: () => request<MongoStatus>('/api/mongo/status'),
  mongoCollections: () => request<{ items: MongoCollection[] }>('/api/mongo/collections'),
  mongoCollectionMeta: (name: string) =>
    request<MongoCollection>(`/api/mongo/collections/${encodeURIComponent(name)}/meta`),
  mongoQuery: (q: {
    collection: string
    code?: string
    start?: string
    end?: string
    filter?: string
    page?: number
    page_size?: number
  }) => {
    const params = new URLSearchParams()
    params.set('collection', q.collection)
    if (q.code) params.set('code', q.code)
    if (q.start) params.set('start', q.start)
    if (q.end) params.set('end', q.end)
    if (q.filter) params.set('filter', q.filter)
    params.set('page', String(q.page || 1))
    params.set('page_size', String(q.page_size || 10))
    return request<MongoQueryResult>(`/api/mongo/query?${params.toString()}`)
  },
  shadowSnapshots: () => request<ShadowSnapshotResult>('/api/trade/shadow'),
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
  /** 后端仍可能返回；因子库 UI 不再按此分类 */
  regimes?: string[]
}

export type FactorEntry = { field: string; weight: number; polarity: string }

export type ActiveFactors = {
  sector?: Record<string, FactorEntry[]>
  dragon?: Record<string, FactorEntry[]>
  force?: Record<string, FactorEntry[]>
  profiles?: unknown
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
  finished_at?: string | null
  logs: string[]
  result?: unknown
  params?: Record<string, unknown> | null
  abort_requested?: boolean
}

export type StyleRunResult = {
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

export type TradingTaskKey = 'morning' | 'intraday' | 'noon' | 'tail' | 'postmarket'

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

export type MongoStatus = {
  ok: boolean
  host: string
  port: number
  database: string
  message: string
}

export type MongoCollection = {
  name: string
  count?: number
  latest_trade_date?: string | null
}

export type MongoQueryResult = {
  items: Record<string, unknown>[]
  page: number
  page_size: number
  total_estimate: number
  fields: string[]
}

/** 单只标的的调仓状态：pending 未执行 / submitted 已提交 / failed 失败 / unchanged 目标已对齐无需动。 */
export type RebalanceStatus = 'pending' | 'submitted' | 'failed' | 'unchanged'

export type ShadowHolding = {
  code: string
  name: string
  weight: number
  rebalance_status: RebalanceStatus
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
  regime: string | null
  regime_label: string
  rebalance: ShadowRebalance
  holdings: ShadowHolding[]
}

export type ShadowSnapshotResult = {
  available: boolean
  latest: ShadowSnapshot | null
  history: ShadowSnapshot[]
  error: string | null
}
